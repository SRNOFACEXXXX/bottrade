"""Linha de comando: backtest | plan | approve | paper | live | status | reset-halt."""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from . import approval, backtest, data
from .config import load
from .universe import tradable


def _env_file(path: str = ".env") -> None:
    """Lê .env local sem sobrescrever o ambiente. Não registra valores."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _market(cfg, args):
    if args.synthetic:
        return data.synthetic(900, seed=args.seed)
    return data.load_market(tradable(cfg.symbols), cfg.data_source, with_macro=cfg.strategy.use_macro)


def cmd_backtest(cfg, args) -> int:
    md = _market(cfg, args)
    res = backtest.run(md, cfg, args.capital)
    out = {"fonte": "sintética (só testa o código)" if args.synthetic else cfg.data_source,
           "periodo": f"{res.equity.index[0].date()} a {res.equity.index[-1].date()}",
           "estrategia": res.metrics, "segurar_SOL": res.benchmarks.get("SOL"),
           "segurar_BTC": res.benchmarks.get("BTC"), **backtest.split_halves(res)}
    if args.sweep:
        out["sensibilidade"] = backtest.sensitivity(md, cfg, args.capital).to_dict("records")
    rep = Path(args.out)
    rep.mkdir(parents=True, exist_ok=True)
    res.equity.to_csv(rep / "equity.csv")
    res.trades.to_csv(rep / "trades.csv", index=False)
    (rep / "summary.json").write_text(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_plan(cfg, args) -> int:
    from .strategy import SectorMomentum
    md = _market(cfg, args)
    st = SectorMomentum(cfg.strategy, [s for s in md.symbols if s != "BTC"])
    st.prepare(md)
    snap = st.explain(len(md.index) - 1)
    bt = None
    if not args.synthetic:
        r = backtest.run(md, cfg, 1000.0)
        bt = {"estrategia": {k: r.metrics[k] for k in ("retorno_total", "max_drawdown", "sharpe")},
              "segurar_SOL": {k: r.benchmarks["SOL"][k] for k in ("retorno_total", "max_drawdown", "sharpe")}}
    text = approval.plan_text(cfg, snap, bt)
    approval.write_plan(cfg, text, snap, args.synthetic)
    print(text)
    return 0


def cmd_approve(cfg, args) -> int:
    p = approval.approve(cfg, args.code)
    print(f"estratégia aprovada ({args.code}). Gravado em {p}.")
    return 0


def cmd_paper(cfg, args) -> int:
    from .trader import make_paper
    t = make_paper(cfg, args.capital)
    if args.once:
        print(json.dumps(t.run_once(), indent=2, ensure_ascii=False))
    else:
        t.run(cfg.live.poll_seconds)
    return 0


def cmd_live(cfg, args) -> int:
    from .live import JupiterBroker, JupiterPrices, load_keypair
    from .trader import Trader
    problems = []
    if not cfg.live.enabled:
        problems.append("live.enabled = true no config.toml")
    if os.environ.get("BOTTRADE_LIVE") != "1":
        problems.append("BOTTRADE_LIVE=1 no ambiente")
    if not approval.is_approved(cfg):
        problems.append("aprovar a estratégia: `bottrade plan` e depois `bottrade approve <código>`")
    if problems:
        print("modo real bloqueado. Falta:\n- " + "\n- ".join(problems), file=sys.stderr)
        return 2
    rpc = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
    toks = {t.symbol: t for t in tradable(cfg.symbols)}
    broker = JupiterBroker(cfg.live, toks, load_keypair(), rpc)
    removed = broker.verify_tokens()
    if removed:
        logging.warning("tokens fora (não confirmados na Jupiter): %s", removed)
    print(f"carteira do bot: {broker.pubkey}")
    t = Trader(cfg, broker, JupiterPrices(cfg.live.jupiter_base, broker.tokens), "live")
    if args.once:
        print(json.dumps(t.run_once(), indent=2, ensure_ascii=False))
    else:
        t.run(cfg.live.poll_seconds)
    return 0


def cmd_status(cfg, args) -> int:
    d = Path(cfg.state_dir)
    for mode in ("paper", "live"):
        p = d / f"{mode}.json"
        if p.exists():
            print(mode, p.read_text())
    print("aprovado:", approval.is_approved(cfg), "| código atual:", cfg.fingerprint())
    return 0


def cmd_reset_halt(cfg, args) -> int:
    p = Path(cfg.state_dir) / f"{args.mode}.json"
    st = json.loads(p.read_text())
    st["risk"].update(halted=False, halt_reason="", peak_equity=0.0)
    p.write_text(json.dumps(st, indent=2))
    (Path(cfg.state_dir) / "STOP").unlink(missing_ok=True)
    print(f"{args.mode}: trava liberada; o pico de patrimônio recomeça do valor atual.")
    return 0


def main(argv: list[str] | None = None) -> int:
    _env_file()
    ap = argparse.ArgumentParser(prog="bottrade")
    ap.add_argument("-c", "--config", default="config.toml" if Path("config.toml").exists() else None)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("backtest", "plan"):
        sp = sub.add_parser(name)
        sp.add_argument("--synthetic", action="store_true", help="dados sintéticos (teste offline)")
        sp.add_argument("--seed", type=int, default=7)
        sp.add_argument("--capital", type=float, default=1000.0)
        if name == "backtest":
            sp.add_argument("--sweep", action="store_true", help="testa variações de parâmetros")
            sp.add_argument("--out", default="reports")
    sp = sub.add_parser("approve")
    sp.add_argument("code")
    sp = sub.add_parser("paper")
    sp.add_argument("--capital", type=float, default=1000.0)
    sp.add_argument("--once", action="store_true")
    sp = sub.add_parser("live")
    sp.add_argument("--once", action="store_true")
    sub.add_parser("status")
    sp = sub.add_parser("reset-halt")
    sp.add_argument("--mode", choices=["paper", "live"], default="live")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load(args.config)
    return {"backtest": cmd_backtest, "plan": cmd_plan, "approve": cmd_approve, "paper": cmd_paper,
            "live": cmd_live, "status": cmd_status, "reset-halt": cmd_reset_halt}[args.cmd](cfg, args)

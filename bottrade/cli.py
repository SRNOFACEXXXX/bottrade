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
           "ativos_com_dados": len(md.symbols),
           "estrategia": res.metrics, **{f"segurar_{b}": v for b, v in res.benchmarks.items()},
           **backtest.split_halves(res)}
    if args.sweep:
        out["sensibilidade"] = backtest.sensitivity(md, cfg, args.capital).to_dict("records")
    rep = Path(args.out)
    rep.mkdir(parents=True, exist_ok=True)
    res.equity.to_csv(rep / "equity.csv")
    res.trades.to_csv(rep / "trades.csv", index=False)
    (rep / "summary.json").write_text(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    return 0


def _snapshot(cfg, md) -> dict:
    from .strategy import SectorMomentum
    st = SectorMomentum(cfg.strategy, md.symbols)
    st.prepare(md)
    return st.explain(len(md.index) - 1)


def cmd_analise(cfg, args) -> int:
    print(json.dumps(_snapshot(cfg, _market(cfg, args)), indent=2, ensure_ascii=False))
    return 0


def cmd_plan(cfg, args) -> int:
    md = _market(cfg, args)
    snap = _snapshot(cfg, md)
    bt = None
    if not args.synthetic:
        r = backtest.run(md, cfg, 1000.0)
        keys = ("retorno_total", "max_drawdown", "sharpe")
        bt = {"estrategia": {k: r.metrics[k] for k in keys},
              **{f"segurar_{b}": {k: v[k] for k in keys} for b, v in r.benchmarks.items()}}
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


def _live_locks(cfg) -> list[str]:
    problems = []
    if not cfg.live.enabled:
        problems.append("live.enabled = true no config.toml")
    if os.environ.get("BOTTRADE_LIVE") != "1":
        problems.append("BOTTRADE_LIVE=1 no ambiente")
    if not approval.is_approved(cfg):
        problems.append("aprovar a estratégia: `bottrade plan` e depois `bottrade approve <código>`")
    return problems


def build_live(cfg):
    """Monta broker, feed de preços e cliente de dados conforme live.execution."""
    from .trader import Trader
    assets = {a.symbol: a for a in tradable(cfg.symbols)}
    if cfg.live.execution == "exchange":
        from .exchange import ExchangeBroker, make_client
        client = make_client(cfg.exchange, with_keys=True)
        broker = ExchangeBroker(cfg.live, cfg.exchange, client, assets)
        removed = broker.load()
        info = broker.check_permissions()
        prices, data_client = broker.prices, client
    else:
        from .live import JupiterBroker, JupiterPrices, load_keypair
        from .universe import onchain
        rpc = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
        broker = JupiterBroker(cfg.live, cfg.jupiter, {a.symbol: a for a in onchain(list(assets.values()))},
                               load_keypair(), rpc)
        removed = broker.verify_tokens()
        info = f"carteira do bot: {broker.pubkey}"
        prices, data_client = JupiterPrices(cfg.jupiter.base, broker.tokens), None
    if removed:
        logging.warning("fora do universo nesta execução (sem mercado/não verificado): %s", removed)
    return Trader(cfg, broker, prices, "live", data_client=data_client), info


def cmd_live(cfg, args) -> int:
    problems = _live_locks(cfg)
    if problems:
        print("modo real bloqueado. Falta:\n- " + "\n- ".join(problems), file=sys.stderr)
        return 2
    t, info = build_live(cfg)
    print(info)
    if args.once:
        print(json.dumps(t.run_once(), indent=2, ensure_ascii=False))
    else:
        t.run(cfg.live.poll_seconds)
    return 0


def cmd_check(cfg, args) -> int:
    """Verificação completa antes de ligar o modo real. Não envia nenhuma ordem."""
    ok = True

    def line(good: bool, msg: str):
        nonlocal ok
        ok &= good
        print(("OK   " if good else "FALTA ") + msg)

    line(True, f"config válido (código {cfg.fingerprint()}, execução: {cfg.live.execution})")
    for p in _live_locks(cfg):
        line(False, p)
    if Path(".env").exists():
        mode = Path(".env").stat().st_mode & 0o077
        line(mode == 0, ".env com permissão 600" if mode == 0 else "rode: chmod 600 .env")
    try:
        t, info = build_live(cfg)
        line(True, info)
        line(len(t.tokens) > 5, f"{len(t.tokens)} ativos negociáveis neste caminho")
        px = t.prices.get(list(t.tokens))
        line(len(px) > 0, f"preços ao vivo de {len(px)} ativos")
        if hasattr(t.broker, "sync"):
            t.broker.sync(t.pf, px, lambda s: t.risk.stop_distance(None))
            eq = t.pf.equity({s: px[s] for s in t.pf.positions})
            line(eq > 0, f"saldo visto pelo bot: US$ {eq:,.2f} (caixa {t.pf.cash:,.2f}, posições {list(t.pf.positions)})")
    except Exception as e:
        line(False, f"conexão/credenciais: {e}")
    print("\npronto para `bottrade live --once`" if ok else "\nresolva os itens acima antes do modo real")
    return 0 if ok else 1


def cmd_session(cfg, args) -> int:
    from datetime import datetime, timezone

    from . import session
    from .trader import make_paper
    t = make_paper(cfg, 0.0)
    if args.brl and not (Path(cfg.state_dir) / "paper-seed.json").exists():
        print(json.dumps(session.seed_with_brl(t, args.brl), indent=2))
    deadline = datetime.fromisoformat(args.until).astimezone(timezone.utc)
    n = session.run_until(t, deadline, args.period, panel=args.panel)
    print(f"{n} ciclos até {deadline.isoformat()}")
    return 0


def cmd_pesquisa(cfg, args) -> int:
    from . import ml
    md = _market(cfg, args)
    res = ml.research(md, cfg)
    rep = Path(args.out)
    rep.mkdir(parents=True, exist_ok=True)
    (rep / "pesquisa.json").write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str))
    print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_ml_session(cfg, args) -> int:
    """Roda as N melhores estratégias de máquina lado a lado, cada uma com R$ fictícios, preços reais."""
    import copy
    from datetime import datetime, timezone

    from . import ml, session
    from .exchange import ExchangePrices, make_client
    from .portfolio import SimBroker
    from .trader import Trader
    ev = json.loads(Path(args.pesquisa).read_text())
    names = [r["nome"] for r in ev["ranking"] if r["nome"] in {v.name for v in ml.variants(["BTC"])}][: args.top]
    client = make_client(cfg.exchange, with_keys=False)
    client.load_markets()
    prices = ExchangePrices(client, cfg.exchange.quote)
    traders = {}
    for name in names:
        c = copy.deepcopy(cfg)
        c.state_dir = str(Path(cfg.state_dir) / "ml" / name)
        tr = [a.symbol for a in tradable(c.symbols)]
        st = ml.build(name, tr)
        c.strategy.rebalance_days = st.rebalance_days
        t = Trader(c, SimBroker(c.costs), prices, "paper", 0.0, data_client=client, strategy=st)
        if args.brl and not (t.dir / "paper-seed.json").exists():
            session.seed_with_brl(t, args.brl)
        traders[name] = t
    out = Path(cfg.state_dir) / "ml" / "painel-ml.json"
    deadline = datetime.fromisoformat(args.until).astimezone(timezone.utc)
    n = session.run_many(list(traders.values()), deadline, args.period, panel=True,
                         after=lambda: session.combine_ml_panel(traders, ev, out))
    print(f"{n} ciclos ({', '.join(names)}) até {deadline.isoformat()}")
    return 0


def cmd_deriv_pesquisa(cfg, args) -> int:
    from . import deriv
    md = _market(cfg, args)
    res = deriv.research(md, extra_trials=args.extra_trials)
    rep = Path(args.out)
    rep.mkdir(parents=True, exist_ok=True)
    (rep / "deriv-pesquisa.json").write_text(json.dumps(res, ensure_ascii=False, default=str))
    res.pop("_curvas", None)
    print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_deriv_session(cfg, args) -> int:
    """As melhores estratégias de alavancagem/DeFi ao vivo, cada uma com R$ fictícios."""
    import time as _t
    from datetime import datetime, timezone

    from . import deriv, deriv_live, session
    ev = json.loads(Path(args.pesquisa).read_text())
    kws = dict(deriv.variants())
    fams, names = set(), []
    for r in ev["ranking"]:  # uma por família, na ordem da evidência
        f = r["nome"].rsplit("_", 1)[0]
        if r["nome"] in kws and f not in fams and not r.get("liquidada"):
            fams.add(f)
            names.append(r["nome"])
    names = names[: args.top]
    st_dir = Path(cfg.state_dir) / "deriv"
    st_dir.mkdir(parents=True, exist_ok=True)
    seed = st_dir / "seed.json"
    if not seed.exists():
        usd, brl = session.sol_brl_usd()
        seed.write_text(json.dumps({"usd_brl": brl / usd}))
    fx = json.loads(seed.read_text())["usd_brl"]
    bots = [deriv_live.DerivPaper(nm, kws[nm], st_dir, args.brl or 1000.0, fx) for nm in names]
    evmap = {r["nome"]: r for r in ev["ranking"]}
    deadline = datetime.fromisoformat(args.until).astimezone(timezone.utc)
    cache: dict = {}
    while datetime.now(timezone.utc) < deadline:
        t0 = _t.time()
        try:
            if cache.get("day") != datetime.now(timezone.utc).date():
                md = data.load_market(tradable(cfg.symbols), cfg.data_source, with_macro=False)
                sig = deriv.signals(md, md.index).iloc[-1]
                fund7 = {c: float(deriv.hl_funding(c, 10).iloc[-8:-1].mean() * 365) for c in deriv.COINS}
                try:
                    apy = float(deriv.aave_usdc_apy().iloc[-1])
                except Exception:
                    apy = cache.get("apy", 0.0)
                cache = {"day": datetime.now(timezone.utc).date(), "sig": {"bear": bool(sig["bear"]), "conv": float(sig["conv"])},
                         "fund7": fund7, "apy": apy}
            now = deriv_live.hl_now()
            for b in bots:
                b.cycle(now, cache["sig"], cache["fund7"], cache["apy"])
            out = {"atualizado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "periodo_teste": ev.get("fora_da_amostra"), "variantes_testadas": ev.get("variantes_testadas"),
                   "segurar_no_teste": {"BTC": ev.get("btc_fora_da_amostra")}, "juros_usdc_agora": cache["apy"],
                   "funding_7d": cache["fund7"], "ranking": ev["ranking"],
                   "estrategias": [b.panel(evmap.get(b.name, {})) for b in bots]}
            (st_dir / "painel-deriv.json").write_text(json.dumps(out, ensure_ascii=False, default=str))
        except Exception as e:
            logging.exception("ciclo falhou: %s", e)
        _t.sleep(max(5.0, args.period - (_t.time() - t0)))
    return 0


def cmd_report(cfg, args) -> int:
    from . import session
    txt = session.report(cfg.state_dir)
    (Path(cfg.state_dir) / "relatorio.md").write_text(txt)
    print(txt)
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
    for name in ("backtest", "plan", "analise"):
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
    sub.add_parser("check", help="verifica tudo antes do modo real (não envia ordens)")
    sp = sub.add_parser("session", help="simulação contínua com preços reais até um horário")
    sp.add_argument("--until", required=True, help="ISO 8601, ex.: 2026-12-30T20:00:00+00:00")
    sp.add_argument("--brl", type=float, default=0.0, help="começa com este valor em R$ convertido em SOL")
    sp.add_argument("--period", type=int, default=300)
    sp.add_argument("--panel", action="store_true", help="grava state/painel.json a cada ciclo")
    sub.add_parser("report", help="relatório da sessão de simulação")
    sp = sub.add_parser("pesquisa", help="testa as estratégias de máquina fora da amostra")
    sp.add_argument("--synthetic", action="store_true")
    sp.add_argument("--seed", type=int, default=7)
    sp.add_argument("--out", default="reports")
    sp = sub.add_parser("ml-session", help="simulação ao vivo das melhores estratégias de máquina")
    sp.add_argument("--until", required=True)
    sp.add_argument("--brl", type=float, default=0.0)
    sp.add_argument("--top", type=int, default=3)
    sp.add_argument("--pesquisa", default="reports/pesquisa.json")
    sp.add_argument("--period", type=int, default=300)
    sp = sub.add_parser("deriv-pesquisa", help="testa alavancagem/DeFi com dados reais de perpétuos e juros")
    sp.add_argument("--synthetic", action="store_true")
    sp.add_argument("--seed", type=int, default=7)
    sp.add_argument("--out", default="reports")
    sp.add_argument("--extra-trials", type=int, default=8, help="tentativas anteriores contadas no Sharpe deflacionado")
    sp = sub.add_parser("deriv-session", help="simulação ao vivo das melhores estratégias de alavancagem/DeFi")
    sp.add_argument("--until", required=True)
    sp.add_argument("--brl", type=float, default=1000.0)
    sp.add_argument("--top", type=int, default=3)
    sp.add_argument("--pesquisa", default="reports/deriv-pesquisa.json")
    sp.add_argument("--period", type=int, default=300)
    sp = sub.add_parser("reset-halt")
    sp.add_argument("--mode", choices=["paper", "live"], default="live")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load(args.config)
    return {"backtest": cmd_backtest, "plan": cmd_plan, "approve": cmd_approve, "paper": cmd_paper,
            "live": cmd_live, "status": cmd_status, "check": cmd_check, "analise": cmd_analise,
            "session": cmd_session, "report": cmd_report, "pesquisa": cmd_pesquisa, "ml-session": cmd_ml_session,
            "deriv-pesquisa": cmd_deriv_pesquisa, "deriv-session": cmd_deriv_session, "reset-halt": cmd_reset_halt}[args.cmd](cfg, args)

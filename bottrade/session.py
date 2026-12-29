"""Sessão de simulação contínua com preços reais (paper trading) e relatório final.

Pensada para rodar em partes (ex.: jobs encadeados do GitHub Actions): cada parte retoma o estado
salvo em state/ e roda ciclos até um horário-limite. Registra cada ciclo em paper-equity.csv
e cada ordem (com o motivo) em paper-trades.jsonl. Nenhuma chave, nenhuma ordem real.
"""
from __future__ import annotations

import csv
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from . import http
from .config import Config
from .portfolio import Position

log = logging.getLogger(__name__)
EQ_FIELDS = ["ts", "patrimonio_usd", "caixa_usd", "posicoes", "regime", "parado", "SOL", "BTC", "usd_brl"]


def sol_brl_usd() -> tuple[float, float]:
    """Preço do SOL em US$ e R$ agora. CoinGecko; se falhar, Kraken (SOL/USD) × FRED (R$/US$)."""
    try:
        js = http.get_json("https://api.coingecko.com/api/v3/simple/price",
                           {"ids": "solana", "vs_currencies": "usd,brl"})
        usd, brl = float(js["solana"]["usd"]), float(js["solana"]["brl"])
    except Exception as e:
        log.warning("CoinGecko falhou (%s); usando Kraken + FRED", e)
        js = http.get_json("https://api.kraken.com/0/public/Ticker", {"pair": "SOLUSD"})
        usd = float(next(iter(js["result"].values()))["c"][0])
        from .data import fred_series
        brl = usd * float(fred_series("DEXBZUS").iloc[-1])
    if not (usd > 0 and brl > 0):
        raise ValueError("preço do SOL inválido")
    return usd, brl


def seed_with_brl(trader, brl: float) -> dict:
    """Começa a carteira fictícia com R$ `brl` em SOL, ao preço real deste momento."""
    usd, sol_brl = sol_brl_usd()
    units = brl / sol_brl
    trader.pf.cash = 0.0
    trader.pf.positions = {"SOL": Position(units, usd, usd, usd * (1 - trader.cfg.risk.stop_max_pct))}
    trader.save()
    info = {"inicio": datetime.now(timezone.utc).isoformat(), "brl": brl, "sol_brl": sol_brl, "sol_usd": usd,
            "sol_unidades": units, "usd_brl": sol_brl / usd}
    (trader.dir / "paper-seed.json").write_text(json.dumps(info, indent=2))
    return info


def write_panel(trader, deadline: datetime) -> None:
    """Resumo compacto para o painel web (state/painel.json). Só números de mercado e da carteira fictícia."""
    d = trader.dir
    seed = json.loads((d / "paper-seed.json").read_text())
    rows = [r for r in csv.DictReader(open(d / "paper-equity.csv")) if r["SOL"] and r["BTC"]]
    if not rows:
        return
    fx, brl0, btc0 = float(seed["usd_brl"]), float(seed["brl"]), float(rows[0]["BTC"])
    serie = [[r["ts"], round(float(r["patrimonio_usd"]) * fx, 2), round(brl0 * float(r["SOL"]) / seed["sol_usd"], 2),
              round(brl0 * float(r["BTC"]) / btc0, 2)] for r in rows]
    trades = []
    if (d / "paper-trades.jsonl").exists():
        for line in open(d / "paper-trades.jsonl"):
            t = json.loads(line)
            trades.append({"ts": t["ts"][:19], "lado": t["lado"], "ativo": t["ativo"], "motivo": t["motivo"],
                           "brl": round(t["usd"] * fx, 2), "preco_usd": t["preco"]})
    last = rows[-1]
    try:
        ex = trader.strat.explain(len(trader.strat.md.index) - 1)
    except Exception:
        ex = {}
    out = {
        "atualizado": last["ts"], "inicio": seed["inicio"], "fim_previsto": deadline.isoformat(),
        "brl_inicial": brl0, "usd_brl": fx, "sol_entrada_brl": seed["sol_brl"], "sol_unidades": seed["sol_unidades"],
        "patrimonio_brl": serie[-1][1], "caixa_brl": round(float(last["caixa_usd"]) * fx, 2),
        "posicoes": {k: round(v * fx, 2) for k, v in json.loads(last["posicoes"]).items()},
        "retorno": serie[-1][1] / brl0 - 1, "sol_ret": serie[-1][2] / brl0 - 1, "btc_ret": serie[-1][3] / brl0 - 1,
        "regime": float(last["regime"]), "parado": last["parado"],
        "leitura": ex.get("leitura"), "btc_vs_media": ex.get("btc_vs_media"), "largura": ex.get("largura"),
        "macro": ex.get("macro"), "setores": list((ex.get("setores") or {}).items())[:4],
        "serie": serie, "operacoes": trades[-100:][::-1],
    }
    tmp = d / "painel.json.tmp"
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(d / "painel.json")


def record_cycle(trader, deadline: datetime, panel: bool = False) -> bool:
    """Um ciclo: decide/opera (simulado), grava a linha de patrimônio e, se pedido, o painel."""
    path = trader.dir / "paper-equity.csv"
    seed = json.loads((trader.dir / "paper-seed.json").read_text())
    try:
        out = trader.run_once()
        ref = trader.prices.get(["SOL", "BTC"])
        new = not path.exists()
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, EQ_FIELDS)
            if new:
                w.writeheader()
            w.writerow({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "patrimonio_usd": out["patrimonio_usd"], "caixa_usd": out["caixa_usdc"],
                        "posicoes": json.dumps(out["posicoes"]), "regime": out["regime"],
                        "parado": out["parado"], "SOL": ref.get("SOL"), "BTC": ref.get("BTC"),
                        "usd_brl": seed["usd_brl"]})
        if panel:
            write_panel(trader, deadline)
        return True
    except Exception as e:  # um ciclo ruim (API fora) não derruba a sessão
        log.exception("ciclo de %s falhou: %s", trader.dir, e)
        return False


def run_until(trader, deadline: datetime, period_s: int, panel: bool = False) -> int:
    return run_many([trader], deadline, period_s, panel)


def run_many(traders: list, deadline: datetime, period_s: int, panel: bool = False, after=None) -> int:
    n = 0
    while datetime.now(timezone.utc) < deadline:
        t0 = time.time()
        for t in traders:
            n += record_cycle(t, deadline, panel)
        if after:
            try:
                after()
            except Exception as e:
                log.exception("pós-ciclo falhou: %s", e)
        time.sleep(max(5.0, period_s - (time.time() - t0)))
    return n


def combine_ml_panel(traders: dict, evidence: dict, out_path: Path) -> None:
    """Junta os painéis de cada estratégia num arquivo só, com a evidência fora da amostra."""
    ev = {r["nome"]: r for r in evidence.get("ranking", [])}
    items = []
    for name, t in traders.items():
        p = t.dir / "painel.json"
        if not p.exists():
            continue
        d = json.loads(p.read_text())
        items.append({"nome": name, "modelo": t.strat.describe() if hasattr(t.strat, "describe") else "",
                      "evidencia": ev.get(name, {}), "patrimonio_brl": d["patrimonio_brl"], "retorno": d["retorno"],
                      "serie": [[r[0], r[1]] for r in d["serie"]], "posicoes": d["posicoes"],
                      "caixa_brl": d["caixa_brl"], "operacoes": d["operacoes"][:12], "leitura": d.get("leitura"),
                      "atualizado": d["atualizado"]})
    out = {"atualizado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "periodo_teste": evidence.get("periodo_fora_da_amostra"), "variantes_testadas": evidence.get("variantes_testadas"),
           "segurar_no_teste": evidence.get("segurar"), "ranking": evidence.get("ranking", []), "estrategias": items}
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str))
    tmp.replace(out_path)


def report(state_dir: str) -> str:
    d = Path(state_dir)
    seed = json.loads((d / "paper-seed.json").read_text())
    rows = list(csv.DictReader(open(d / "paper-equity.csv")))
    rows = [r for r in rows if r["SOL"] and r["BTC"]]
    if not rows:
        return "sem ciclos registrados"
    trades = [json.loads(x) for x in open(d / "paper-trades.jsonl")] if (d / "paper-trades.jsonl").exists() else []
    fx = float(seed["usd_brl"])
    start_usd = seed["sol_unidades"] * seed["sol_usd"]
    end_usd = float(rows[-1]["patrimonio_usd"])
    sol_ret = float(rows[-1]["SOL"]) / seed["sol_usd"] - 1
    btc_ret = float(rows[-1]["BTC"]) / float(rows[0]["BTC"]) - 1
    eq = [float(r["patrimonio_usd"]) for r in rows]
    peak, mdd = eq[0], 0.0
    for v in eq:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    bot_ret = end_usd / start_usd - 1
    lines = [
        f"# Simulação de 24h com preços reais ({rows[0]['ts'][:16]} a {rows[-1]['ts'][:16]} UTC)",
        "",
        f"**Resultado:** R$ {seed['brl']:.2f} viraram R$ {end_usd * fx:.2f} ({bot_ret:+.2%}).",
        f"Só segurar SOL: {sol_ret:+.2%} (R$ {seed['brl'] * (1 + sol_ret):.2f}). Só segurar BTC: {btc_ret:+.2%}.",
        f"Pior queda no período: {mdd:.2%}. Ciclos: {len(rows)}. Ordens: {len(trades)}. "
        f"Taxas simuladas: US$ {sum(t['taxa'] for t in trades):.2f}.",
        f"Entrada: {seed['sol_unidades']:.4f} SOL a R$ {seed['sol_brl']:.2f} (US$ {seed['sol_usd']:.2f}); "
        f"câmbio fixo de R$ {fx:.4f}/US$ para comparar.",
        "",
        "## Decisões",
    ]
    for t in trades:
        lines.append(f"- {t['ts'][:16]} {t['lado']} {t['ativo']} {t['unidades']:.6f} a {t['preco']:.6f} "
                     f"(US$ {t['usd']:.2f}) — motivo: {t['motivo']}")
    if not trades:
        lines.append("- nenhuma ordem")
    regimes = sorted({r["regime"] for r in rows})
    lines += ["", f"Regimes vistos (exposição): {', '.join(regimes)}. Parada por risco: {rows[-1]['parado']}."]
    return "\n".join(lines)

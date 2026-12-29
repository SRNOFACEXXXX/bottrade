"""Alavancagem e DeFi com dinheiro fictício: dados reais, simulação com liquidação e funding.

Famílias testadas:
- short_baixa:   vendido em perpétuos (BTC/ETH/SOL) só no regime de baixa, alavancagem 1x/2x/3x.
- short_baixa_juros: igual, e o caixa parado rende juros de empréstimo de USDC (Aave).
- carry:         neutro a mercado: comprado no spot e vendido no perpétuo, recebendo a taxa de
                 financiamento quando ela está positiva (entra só se a média recente passa de um limite).
- juros:         só empresta USDC na Aave v3 (risco: falha de contrato, perda da paridade do USDC).
- conviccao:     alavancagem dinâmica de −3x a +2x proporcional à convicção (tendência do BTC + largura);
                 abaixo de uma convicção mínima fica fora.

Modelo: decisão no fechamento do dia t com dados até t; o resultado vem do dia t+1. Custos por ordem
(taxa + slippage), funding diário real, liquidação quando a máxima (vendido) ou mínima (comprado) do dia
toca o preço de liquidação da margem isolada (perde a margem daquela perna + 1% de taxa).
"""
from __future__ import annotations

import logging
import math
import time

import numpy as np
import pandas as pd

from . import http

log = logging.getLogger(__name__)
HL = "https://api.hyperliquid.xyz/info"
COINS = ("BTC", "ETH", "SOL")
PERP_FEE = 0.00045 + 0.0005      # taxa taker + slippage
SPOT_FEE = 0.0010 + 0.0010
MM = 0.0125                      # margem de manutenção
LIQ_FEE = 0.01
AAVE_USDC_POOL = "aa70268e-4b52-42bf-a116-608b370f9501"  # Aave v3 USDC (Ethereum) na DefiLlama


# ----------------------------------------------------------------------------- dados reais
def hl_candles(coin: str, days: int = 900) -> pd.DataFrame:
    end = int(time.time() * 1000)
    rows = http.post_json(HL, {"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d",
                                                                    "startTime": end - days * 86_400_000, "endTime": end}})
    df = pd.DataFrame(rows)
    df.index = pd.to_datetime(df["t"].astype("int64"), unit="ms").dt.normalize()
    df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close"})[["open", "high", "low", "close"]].astype(float)
    return df.iloc[:-1]


def hl_funding(coin: str, days: int = 900) -> pd.Series:
    """Soma diária das taxas de financiamento horárias (positiva = comprado paga vendido)."""
    start = int(time.time() * 1000) - days * 86_400_000
    out = []
    for _ in range(80):
        rows = http.post_json(HL, {"type": "fundingHistory", "coin": coin, "startTime": start}, retries=6)
        if not rows:
            break
        out += rows
        last = int(rows[-1]["time"])
        if len(rows) < 400 or last <= start:
            break
        start = last + 1
        time.sleep(1.5)  # respeita o limite de requisições da Hyperliquid
    df = pd.DataFrame(out)
    s = pd.Series(df["fundingRate"].astype(float).values, index=pd.to_datetime(df["time"].astype("int64"), unit="ms"))
    return s.groupby(s.index.normalize()).sum()


def aave_usdc_apy() -> pd.Series:
    """APY diário (fração ao ano) de empréstimo de USDC na Aave v3, histórico da DefiLlama."""
    pool = AAVE_USDC_POOL
    try:
        js = http.get_json(f"https://yields.llama.fi/chart/{pool}", max_bytes=30_000_000)
        assert js.get("data")
    except Exception:
        pools = http.get_json("https://yields.llama.fi/pools", max_bytes=60_000_000)["data"]
        cand = [p for p in pools if p.get("project") == "aave-v3" and p.get("chain") == "Ethereum" and p.get("symbol") == "USDC"]
        pool = max(cand, key=lambda p: p.get("tvlUsd") or 0)["pool"]
        js = http.get_json(f"https://yields.llama.fi/chart/{pool}", max_bytes=30_000_000)
    df = pd.DataFrame(js["data"])
    s = pd.Series(df["apy"].astype(float).values / 100, index=pd.to_datetime(df["timestamp"]).dt.tz_localize(None).dt.normalize())
    return s.groupby(level=0).last().clip(0, 0.5)


def load(md_close: pd.DataFrame, days: int = 900) -> dict:
    perp = {c: hl_candles(c, days) for c in COINS}
    fund = {c: hl_funding(c, days) for c in COINS}
    try:
        apy = aave_usdc_apy()
    except Exception as e:
        log.warning("juros da Aave indisponíveis (%s); usando 0", e)
        apy = pd.Series(dtype=float)
    idx = md_close.index
    for c in COINS:
        idx = idx.intersection(perp[c].index)
    P = {f: pd.DataFrame({c: perp[c][f] for c in COINS}).reindex(idx) for f in ("open", "high", "low", "close")}
    F = pd.DataFrame({c: fund[c] for c in COINS}).reindex(idx).fillna(0.0)
    S = md_close[list(COINS)].reindex(idx)
    A = apy.reindex(idx.union(apy.index)).ffill().reindex(idx).fillna(0.0) if len(apy) else pd.Series(0.0, index=idx)
    return {"P": P, "F": F, "S": S, "A": A, "idx": idx}


# ----------------------------------------------------------------------------- sinais
def signals(md, idx) -> pd.DataFrame:
    c = md.close
    btc = c["BTC"]
    sma = btc.rolling(100).mean()
    above = (c > c.rolling(50).mean()).where(c.rolling(50).count() >= 50)
    breadth = above.mean(axis=1).rolling(5, min_periods=1).mean()
    bear = (btc < sma) & (breadth < 0.5)
    conv = ((btc / sma - 1) / 0.10) + (breadth - 0.5) / 0.2   # >0 alta, <0 baixa
    return pd.DataFrame({"bear": bear, "conv": conv}).reindex(idx)


# ----------------------------------------------------------------------------- simulador
def simulate(D: dict, sig: pd.DataFrame, kind: str, lev: float = 1.0, thr: float = 0.0, lend: bool = False,
             k: float = 1.0, capital: float = 1000.0) -> pd.Series:
    P, F, S, A, idx = D["P"], D["F"], D["S"], D["A"], D["idx"]
    n = len(COINS)
    eq = capital
    pos = np.zeros(n)          # alvo de alavancagem por moeda (−: vendido) como fração do patrimônio
    carry_on = False
    curve = [eq]
    fund7 = F.rolling(7).mean() * 365
    tv = 0.30  # vol anual alvo
    rvol = np.log(P["close"]).diff().mean(axis=1).rolling(20).std() * math.sqrt(365)
    for t in range(len(idx) - 1):
        # ---- decisão no fechamento de t
        if kind == "combo":
            bear = bool(sig["bear"].iloc[t])
            want_carry = (not bear) and bool((fund7.iloc[t] > thr).mean() >= 0.5)
            if want_carry != carry_on:
                eq -= eq / 1.5 * (SPOT_FEE + PERP_FEE)
                carry_on = want_carry
            new = np.full(n, (-lev if bear else 0.0) / n)
            eq -= np.abs(new - pos).sum() * eq * PERP_FEE
            pos = new
        if kind in ("short", "conv", "volalvo"):
            if kind == "volalvo":
                rv = rvol.iloc[t]
                tgt = -float(np.clip(tv / rv, 0, lev)) if bool(sig["bear"].iloc[t]) and np.isfinite(rv) and rv > 0 else 0.0
            elif kind == "short":
                tgt = -lev if bool(sig["bear"].iloc[t]) else 0.0
            else:
                cv = sig["conv"].iloc[t]
                tgt = 0.0 if not np.isfinite(cv) or abs(cv) < thr else float(np.clip(k * cv, -3, 2))
            new = np.full(n, tgt / n)
            eq -= np.abs(new - pos).sum() * eq * PERP_FEE
            pos = new
        elif kind == "carry":
            want = bool((fund7.iloc[t] > thr).mean() >= 0.5)
            if want != carry_on:
                eq -= eq / 1.5 * (SPOT_FEE + PERP_FEE)  # monta ou desmonta as duas pernas
                carry_on = want
        # ---- resultado do dia t+1
        c0, c1 = P["close"].iloc[t].values, P["close"].iloc[t + 1].values
        hi, lo = P["high"].iloc[t + 1].values, P["low"].iloc[t + 1].values
        fr = F.iloc[t + 1].values
        pnl = 0.0
        idle = 1.0
        if kind in ("short", "conv", "volalvo", "combo"):
            for j in range(n):
                if pos[j] == 0 or not np.isfinite(c0[j] * c1[j]):
                    continue
                L = abs(pos[j]) * n                     # alavancagem da perna (margem isolada = eq/n)
                margin = eq / n
                adverse = (hi[j] / c0[j] - 1) if pos[j] < 0 else (1 - lo[j] / c0[j])
                if adverse >= 1 / L - MM:
                    pnl -= margin + abs(pos[j]) * eq * LIQ_FEE   # liquidado
                    pos[j] = 0.0
                    continue
                notional = pos[j] * eq
                pnl += notional * (c1[j] / c0[j] - 1) - notional * fr[j]   # vendido recebe funding positivo
            idle = 1.0 if not pos.any() else 0.0
        if kind in ("carry", "combo") and carry_on:
            s0, s1 = S.iloc[t].values, S.iloc[t + 1].values
            N = eq / 1.5 / n
            for j in range(n):
                if np.isfinite(s0[j] * s1[j] * c0[j] * c1[j]):
                    pnl += N * ((s1[j] / s0[j] - 1) - (c1[j] / c0[j] - 1)) + N * fr[j]
            idle = 0.0
        if kind == "lend" or (lend and idle):
            pnl += eq * A.iloc[t + 1] / 365 * (1.0 if kind == "lend" else idle)
        eq = max(eq + pnl, 0.0)
        curve.append(eq)
        if eq <= 1:
            curve += [eq] * (len(idx) - len(curve))
            break
    return pd.Series(curve, index=idx[: len(curve)])


DESC = {
    "short_baixa": "vendido alavancado em BTC/ETH/SOL só no regime de baixa (perpétuos, margem isolada)",
    "short_baixa_juros": "vendido alavancado no regime de baixa; caixa parado rende juros de USDC na Aave",
    "carry": "neutro a mercado: comprado no spot e vendido no perpétuo, recebendo funding",
    "juros": "empresta USDC na Aave v3",
    "conviccao": "alavancagem de −3x a +2x proporcional à convicção (tendência + largura)",
    "short_volalvo": "vendido no regime de baixa com tamanho pela volatilidade (alvo 30% ao ano)",
    "combo": "baixa: vendido; fora da baixa: carry se o funding pagar >10% ao ano; senão juros",
}


def variants() -> list[tuple[str, dict]]:
    v = [(f"short_baixa_{L}x", dict(kind="short", lev=L)) for L in (1, 2, 3)]
    v += [(f"short_baixa_juros_{L}x", dict(kind="short", lev=L, lend=True)) for L in (1, 2, 3)]
    v += [(f"carry_{int(th * 100)}pct", dict(kind="carry", thr=th, lend=True)) for th in (0.0, 0.05, 0.10)]
    v += [("juros_usdc", dict(kind="lend"))]
    v += [(f"conviccao_k{k}", dict(kind="conv", k=k, thr=1.0, lend=True)) for k in (0.5, 1.0)]
    # rodada 2 (depois de ver a 1ª): controlar o tamanho pelo risco e combinar o que rendeu
    v += [(f"short_volalvo_{L}x", dict(kind="volalvo", lev=L, lend=True)) for L in (1, 2)]
    v += [(f"combo_{L}x", dict(kind="combo", lev=L, thr=0.10, lend=True)) for L in (1,)]
    return v


def _m(eq: pd.Series) -> dict:
    r = eq.pct_change().dropna()
    yrs = max(len(eq) / 365, 1e-9)
    tot = eq.iloc[-1] / eq.iloc[0] - 1
    sd = r.std()
    return {"retorno": round(float(tot), 4), "cagr": round(float((1 + tot) ** (1 / yrs) - 1), 4) if tot > -1 else -1.0,
            "sharpe": round(float(r.mean() / sd * math.sqrt(365)), 3) if sd > 0 else 0.0,
            "max_drawdown": round(float((eq / eq.cummax() - 1).min()), 4)}


def research(md, D: dict | None = None, extra_trials: int = 0) -> dict:
    """Testa todas as variantes; escolhe a melhor de cada família na 1ª metade e mede na 2ª (fora da amostra)."""
    from .ml import deflated_sharpe, sharpe_stats
    D = D or load(md.close)
    sig = signals(md, D["idx"])
    curves = {name: simulate(D, sig, **kw) for name, kw in variants()}
    half = len(D["idx"]) // 2
    stats = {k: sharpe_stats(c.pct_change().values[1:]) for k, c in curves.items()}
    trials = [s["sr"] for k, s in stats.items() if not k.startswith("juros")] + [0.0] * extra_trials
    fam = lambda n: n.rsplit("_", 1)[0] if not n.startswith("juros") else n
    best_is: dict[str, str] = {}
    for name, c in curves.items():
        f = fam(name)
        m1 = _m(c.iloc[: half + 1])
        sc = m1["cagr"] / max(abs(m1["max_drawdown"]), 0.02)  # retorno por unidade de queda (pune alavancagem)
        if f not in best_is or sc > best_is[f][1]:
            best_is[f] = (name, sc)
    rows = []
    for name, c in curves.items():
        oos = c.iloc[half:]
        st2 = sharpe_stats(oos.pct_change().values[1:])
        rows.append({"nome": name, **_m(c), "1a_metade": _m(c.iloc[: half + 1])["retorno"], "2a_metade": _m(oos)["retorno"],
                     "escolhida_na_1a_metade": best_is[fam(name)][0] == name,
                     "sharpe_deflacionado": round(deflated_sharpe(st2, trials), 3),
                     "liquidada": bool(c.iloc[-1] <= 1)})
    for r in rows:
        r["evidencia"] = "forte" if r["sharpe_deflacionado"] >= 0.95 and r["escolhida_na_1a_metade"] else \
                         "fraca" if r["sharpe_deflacionado"] >= 0.75 else "nenhuma"
    rows.sort(key=lambda r: (r["escolhida_na_1a_metade"], r["sharpe_deflacionado"]), reverse=True)
    idx = D["idx"]
    btc = D["P"]["close"]["BTC"]
    return {"periodo": f"{idx[0].date()} a {idx[-1].date()}", "fora_da_amostra": f"{idx[half].date()} a {idx[-1].date()}",
            "dias": len(idx), "variantes_testadas": len(curves) + extra_trials,
            "btc_no_periodo": round(float(btc.iloc[-1] / btc.iloc[0] - 1), 4),
            "btc_fora_da_amostra": round(float(btc.iloc[-1] / btc.iloc[half] - 1), 4),
            "funding_medio_anual": {c: round(float(D["F"][c].mean() * 365), 4) for c in COINS},
            "juros_usdc_medio": round(float(D["A"].mean()), 4), "ranking": rows,
            "_curvas": {k: [[str(i.date()), round(v, 2)] for i, v in c.items()] for k, c in curves.items()}}

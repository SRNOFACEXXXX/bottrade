"""Estratégia plugável. Padrão: rotação de setores por momentum ajustado ao risco,
com filtro de regime (cripto: BTC e SOL acima das médias; macro: dólar e juros dos EUA)
e controle de volatilidade da carteira.

Toda decisão no dia i usa só dados até o fechamento do dia i (sem olhar o futuro).
"""
from __future__ import annotations

from typing import Protocol

import numpy as np
import pandas as pd

from .config import StrategyParams
from .data import MarketData
from .universe import BY_SYMBOL


class Strategy(Protocol):
    def prepare(self, md: MarketData) -> None: ...
    def target_weights(self, i: int) -> dict[str, float]: ...
    def regime(self, i: int) -> float: ...
    def explain(self, i: int) -> dict: ...


class SectorMomentum:
    def __init__(self, p: StrategyParams, tradable: list[str]):
        self.p = p
        self.tradable = [s for s in tradable if s in BY_SYMBOL]

    def prepare(self, md: MarketData) -> None:
        p, c = self.p, md.close
        self.md = md
        cols = [s for s in self.tradable if s in c.columns]
        self.cols = cols
        logret = np.log(c[cols]).diff()
        self.logret = logret
        self.vol = (logret.rolling(p.vol_window, min_periods=p.vol_window).std() * np.sqrt(365))
        mom = sum(w * (c[cols] / c[cols].shift(k) - 1) for k, w in zip(p.lookbacks, p.lookback_weights))
        self.score = mom / self.vol.clip(lower=0.2)
        self.ret30 = c[cols] / c[cols].shift(30) - 1
        self.liq = md.volume_usd[cols].rolling(30, min_periods=20).median()
        tr = pd.concat({"hl": md.high - md.low, "hc": (md.high - c.shift()).abs(),
                        "lc": (md.low - c.shift()).abs()}).groupby(level=1).max()
        self.atr_pct = (tr / c).rolling(14, min_periods=10).mean()
        btc_up = (c["BTC"] > c["BTC"].rolling(p.btc_sma).mean()).astype(int)
        sol_up = (c["SOL"] > c["SOL"].rolling(p.sol_sma).mean()).astype(int)
        self._regime = (btc_up + sol_up).map({2: 1.0, 1: 0.5, 0: 0.0})
        self._macro = self._macro_mult(md.macro)

    def _macro_mult(self, m: pd.DataFrame | None) -> pd.Series:
        idx = self.md.index
        if not self.p.use_macro or m is None or m.empty:
            return pd.Series(1.0, index=idx)
        dollar_up = (m["dollar"] / m["dollar"].shift(60) - 1) > 0.02     # dólar forte = aperto global
        rates_up = (m["us10y"] - m["us10y"].shift(60)) > 0.5             # juros subindo rápido
        return (1.0 - 0.15 * (dollar_up.astype(int) + rates_up.astype(int))).reindex(idx).fillna(1.0)

    def regime(self, i: int) -> float:
        return float(self._regime.iloc[i] * self._macro.iloc[i])

    def target_weights(self, i: int) -> dict[str, float]:
        p = self.p
        exposure = self.regime(i)
        if exposure <= 0:
            return {}
        score, vol = self.score.iloc[i], self.vol.iloc[i]
        ok = score.notna() & (self.ret30.iloc[i] > 0) & (self.liq.iloc[i] >= p.min_liquidity_usd)
        cand = score[ok]
        if cand.empty:
            return {}
        sectors = pd.Series({s: BY_SYMBOL[s].sector for s in cand.index})
        sec_score = cand.groupby(sectors).mean()
        sec_score = sec_score[sec_score > p.min_sector_score].sort_values(ascending=False).head(p.top_sectors)
        picks: list[str] = []
        for sec in sec_score.index:
            picks += list(cand[sectors == sec].sort_values(ascending=False).head(p.tokens_per_sector).index)
        if not picks:
            return {}
        inv = 1 / vol[picks].clip(lower=0.1)
        w = inv / inv.sum()
        # controle de volatilidade com a covariância dos últimos 60 dias
        rets = self.logret[picks].iloc[max(0, i - 59): i + 1].dropna()
        if len(rets) >= 20:
            port_vol = float(np.sqrt(w.values @ (rets.cov().values * 365) @ w.values))
            if port_vol > 0:
                exposure *= min(1.0, p.target_vol / port_vol)
        return {s: float(x * exposure) for s, x in w.items()}

    def explain(self, i: int) -> dict:
        sc = self.score.iloc[i].dropna().sort_values(ascending=False)
        return {"data": str(self.md.index[i].date()), "regime": round(self.regime(i), 2),
                "ranking": {s: round(float(v), 3) for s, v in sc.head(8).items()},
                "alvo": {s: round(w, 3) for s, w in self.target_weights(i).items()}}

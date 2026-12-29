"""Estratégia plugável. Padrão: núcleo BTC/ETH em tendência + rotação de setores por momentum
ajustado ao risco, com filtro de regime (tendência do BTC, largura do mercado, dólar e juros dos EUA)
e controle de volatilidade da carteira.

Toda decisão no dia i usa só dados até o fechamento do dia i (sem olhar o futuro).
"""
from __future__ import annotations

from typing import Protocol

import numpy as np
import pandas as pd

from .config import StrategyParams
from .data import MarketData
from .universe import BY_SYMBOL, SECTORS


class Strategy(Protocol):
    def prepare(self, md: MarketData) -> None: ...
    def target_weights(self, i: int) -> dict[str, float]: ...
    def regime(self, i: int) -> float: ...
    def explain(self, i: int) -> dict: ...


def _inv_vol(vol: pd.Series, names: list[str]) -> pd.Series:
    inv = 1 / vol[names].clip(lower=0.1)
    return inv / inv.sum()


class SectorMomentum:
    def __init__(self, p: StrategyParams, tradable: list[str]):
        self.p = p
        self.tradable = [s for s in tradable if s in BY_SYMBOL]

    def prepare(self, md: MarketData) -> None:
        p, c = self.p, md.close
        self.md = md
        cols = [s for s in self.tradable if s in c.columns]
        self.cols = cols
        px = c[cols]
        self.logret = np.log(px).diff()
        self.vol = self.logret.rolling(p.vol_window, min_periods=p.vol_window).std() * np.sqrt(365)
        mom = sum(w * (px / px.shift(k) - 1) for k, w in zip(p.lookbacks, p.lookback_weights))
        self.score = mom / self.vol.clip(lower=0.2)
        self.ret30 = px / px.shift(30) - 1
        self.liq = md.volume_usd[cols].rolling(30, min_periods=20).median()
        tr = pd.concat({"hl": md.high - md.low, "hc": (md.high - c.shift()).abs(),
                        "lc": (md.low - c.shift()).abs()}).groupby(level=1).max()
        self.atr_pct = (tr / c).rolling(14, min_periods=10).mean()
        self.core_up = px > px.rolling(p.core_sma).mean()
        above = (px > px.rolling(p.breadth_sma).mean()).where(px.rolling(p.breadth_sma).count() >= p.breadth_sma)
        self.breadth = above.mean(axis=1).rolling(5, min_periods=1).mean()  # suavizado: evita vai-e-volta
        btc_up = (c["BTC"] > c["BTC"].rolling(p.btc_sma).mean()).astype(int)
        self._regime = (btc_up + (self.breadth >= 0.5).astype(int)).map({2: 1.0, 1: 0.5, 0: 0.0})
        self._macro, self._macro_flags = self._macro_mult(md.macro)

    def _macro_mult(self, m: pd.DataFrame | None):
        idx = self.md.index
        if not self.p.use_macro or m is None or m.empty:
            return pd.Series(1.0, index=idx), pd.DataFrame(index=idx, data={"dolar_forte": False, "juros_subindo": False})
        flags = pd.DataFrame({
            "dolar_forte": (m["dollar"] / m["dollar"].shift(60) - 1) > 0.02,    # aperto de liquidez global
            "juros_subindo": (m["us10y"] - m["us10y"].shift(60)) > 0.5,
        }).reindex(idx).fillna(False)
        return 1.0 - 0.15 * flags.sum(axis=1), flags

    def regime(self, i: int) -> float:
        return float(self._regime.iloc[i] * self._macro.iloc[i])

    def target_weights(self, i: int) -> dict[str, float]:
        p = self.p
        exposure = self.regime(i)
        if exposure <= 0:
            return {}
        score, vol = self.score.iloc[i], self.vol.iloc[i]
        core = [a for a in p.core_assets if a in self.cols and bool(self.core_up[a].iloc[i]) and vol.get(a) == vol.get(a)]
        ok = score.notna() & (self.ret30.iloc[i] > 0) & (self.liq.iloc[i] >= p.min_liquidity_usd)
        cand = score[ok].drop(labels=[a for a in p.core_assets if a in score.index], errors="ignore")
        sat: list[str] = []
        if not cand.empty:
            sectors = pd.Series({s: BY_SYMBOL[s].sector for s in cand.index})
            sec = cand.groupby(sectors).mean()
            sec = sec[sec > p.min_sector_score].sort_values(ascending=False).head(p.top_sectors)
            for name in sec.index:
                sat += list(cand[sectors == name].sort_values(ascending=False).head(p.tokens_per_sector).index)
        w = pd.Series(dtype=float)
        core_share = p.core_weight if core else 0.0
        if core:
            w = pd.concat([w, _inv_vol(vol, core) * (core_share if sat else 1.0)])
        if sat:
            w = pd.concat([w, _inv_vol(vol, sat) * (1 - core_share)])
        if w.empty:
            return {}
        rets = self.logret[list(w.index)].iloc[max(0, i - 59): i + 1].dropna()
        if len(rets) >= 20:  # controle de volatilidade com a covariância dos últimos 60 dias
            pv = float(np.sqrt(w.values @ (rets.cov().values * 365) @ w.values))
            if pv > 0:
                exposure *= min(1.0, p.target_vol / pv)
        return {s: float(x * exposure) for s, x in w.items()}

    def explain(self, i: int) -> dict:
        """Leitura do momento do mercado no dia i, em linguagem simples."""
        p, c = self.p, self.md.close
        sc = self.score.iloc[i].dropna()
        sectors = pd.Series({s: BY_SYMBOL[s].sector for s in sc.index})
        sec_rank = sc.groupby(sectors).mean().sort_values(ascending=False)
        btc = float(c["BTC"].iloc[i]); btc_sma = float(c["BTC"].rolling(p.btc_sma).mean().iloc[i])
        flags = self._macro_flags.iloc[i]
        reg = self.regime(i)
        leitura = ("tendência de alta: exposição cheia" if reg >= 0.85 else
                   "mercado misto: exposição reduzida" if reg > 0 else "tendência de baixa: tudo em caixa (stablecoin)")
        return {
            "data": str(self.md.index[i].date()),
            "leitura": leitura,
            "exposicao": round(reg, 2),
            "btc_vs_media": f"{btc / btc_sma - 1:+.1%} vs média de {p.btc_sma}d",
            "largura": f"{self.breadth.iloc[i]:.0%} dos ativos acima da média de {p.breadth_sma}d",
            "macro": {"dolar_forte": bool(flags["dolar_forte"]), "juros_subindo": bool(flags["juros_subindo"])},
            "setores": {SECTORS.get(k, k): round(float(v), 2) for k, v in sec_rank.items()},
            "melhores_ativos": {s: round(float(v), 2) for s, v in sc.sort_values(ascending=False).head(6).items()},
            "alvo": {s: round(w, 3) for s, w in self.target_weights(i).items()},
        }

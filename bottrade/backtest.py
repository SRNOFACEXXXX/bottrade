"""Backtest diário sem olhar o futuro.

Linha do tempo de cada dia i:
  1) abertura: executa as ordens decididas no fechamento de i-1 (preço de abertura + custos)
  2) durante o dia: se a mínima tocou o stop, sai no stop (ou na abertura, se abriu abaixo = gap)
  3) fechamento: marca a mercado, sobe stops móveis, checa perda diária e drawdown
  4) fechamento: se é dia de rebalancear (ou o regime mudou), calcula novos alvos p/ amanhã
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .config import Config
from .data import MarketData
from .portfolio import Order, Portfolio, SimBroker, plan_orders
from .risk import RiskManager
from .strategy import SectorMomentum


@dataclass
class Result:
    equity: pd.Series
    trades: pd.DataFrame
    metrics: dict
    benchmarks: dict


def _row(df: pd.DataFrame, i: int) -> dict[str, float]:
    r = df.iloc[i]
    return {k: float(v) for k, v in r.items() if v == v}


def run(md: MarketData, cfg: Config, capital: float = 1000.0, start: int | None = None, strategy=None) -> Result:
    tradable = [s for s in md.symbols if not cfg.symbols or s in cfg.symbols]
    strat = strategy or SectorMomentum(cfg.strategy, tradable)
    strat.prepare(md)
    risk = RiskManager(cfg.risk)
    broker = SimBroker(cfg.costs)
    pf = Portfolio(cash=capital)
    warm = start if start is not None else max(max(cfg.strategy.lookbacks), cfg.strategy.btc_sma,
                                               getattr(strat, "warmup", 0)) + 1
    idx = md.index
    pending: dict[str, float] | None = None
    last_px: dict[str, float] = {}
    last_regime = None
    eq_curve, trades = [], []

    def record(day, fill, why):
        trades.append({"data": day, "ativo": fill.order.symbol, "lado": fill.order.side, "motivo": why,
                       "preco": fill.price, "unidades": fill.units, "usd": fill.usd, "taxa": fill.fee_usd})

    for i in range(warm, len(idx)):
        day = idx[i].date()
        op, hi, lo, cl = _row(md.open, i), _row(md.high, i), _row(md.low, i), _row(md.close, i)
        last_px.update(cl)
        adv = _row(strat.liq, i - 1) if i > 0 else {}
        atr = _row(strat.atr_pct, i - 1)
        # 1) execução na abertura
        if pending is not None:
            px = {s: op.get(s, last_px.get(s)) for s in set(pf.positions) | set(pending)}
            px = {s: v for s, v in px.items() if v}
            targets = risk.apply(pending, pf.weights(px), day)
            for o in plan_orders(pf, targets, px, cfg.risk.min_trade_usd, cfg.strategy.min_trade_weight):
                stop = px[o.symbol] * (1 - risk.stop_distance(atr.get(o.symbol)))
                f = broker.execute(pf, o, px[o.symbol], adv.get(o.symbol), stop_price=stop)
                if f:
                    record(day, f, "rebalance")
            pending = None
        # 2) stops intradiários
        for s in risk.stop_hits(pf, lo):
            pos = pf.positions[s]
            exit_px = min(op.get(s, pos.stop_price), pos.stop_price)
            f = broker.execute(pf, Order(s, "sell", pos.units * exit_px, pos.units), exit_px, adv.get(s))
            if f:
                record(day, f, "stop")
                risk.register_stop(s, day)
        # 3) fechamento
        marks = {s: cl.get(s, last_px.get(s, 0.0)) for s in pf.positions}
        eq = pf.equity(marks)
        risk.update_trailing(pf, cl, _row(strat.atr_pct, i))
        risk.on_equity(eq, day)
        eq_curve.append((idx[i], eq))
        # 4) sinal
        reg = strat.regime(i)
        if risk.s.halted:
            pending = {} if pf.positions else None
        elif (i - warm) % cfg.strategy.rebalance_days == 0 or (last_regime is not None and reg < last_regime):
            # risco caindo: age na hora; risco subindo: espera o rebalanceamento normal
            pending = strat.target_weights(i)
        last_regime = reg

    equity = pd.Series(dict(eq_curve), name="equity")
    tdf = pd.DataFrame(trades)
    window = md.close.loc[equity.index]
    bench = {s: metrics((window[s] / window[s].iloc[0]) * capital) for s in ("BTC", "ETH", "SOL") if s in window}
    live = window.dropna(axis=1, subset=[window.index[0]])
    bench["CESTA"] = metrics((live / live.iloc[0]).mean(axis=1) * capital)  # cesta igual de tudo, sem gestão
    m = metrics(equity, tdf)
    m["parada_por_drawdown"] = risk.s.halt_reason or "não"
    return Result(equity, tdf, m, bench)


def metrics(eq: pd.Series, trades: pd.DataFrame | None = None) -> dict:
    eq = eq.dropna()
    r = eq.pct_change().dropna()
    days = max((eq.index[-1] - eq.index[0]).days, 1)
    total = eq.iloc[-1] / eq.iloc[0] - 1
    cagr = (1 + total) ** (365 / days) - 1 if total > -1 else -1.0
    vol = r.std() * np.sqrt(365)
    down = r[r < 0].std() * np.sqrt(365)
    dd = (eq / eq.cummax() - 1).min()
    out = {"retorno_total": total, "cagr": cagr, "vol_anual": vol,
           "sharpe": (r.mean() * 365 / vol) if vol > 0 else 0.0,
           "sortino": (r.mean() * 365 / down) if down and down > 0 else 0.0,
           "max_drawdown": dd, "dias": days}
    if trades is not None:
        out["operacoes"] = len(trades)
        out["taxas_usd"] = float(trades["taxa"].sum()) if len(trades) else 0.0
        out["stops"] = int((trades["motivo"] == "stop").sum()) if len(trades) else 0
    return {k: (round(float(v), 4) if isinstance(v, (float, np.floating)) else v) for k, v in out.items()}


def split_halves(res: Result) -> dict:
    """Métricas da 1ª e 2ª metade: estratégia boa não deve depender de um único período."""
    n = len(res.equity) // 2
    return {"1a_metade": metrics(res.equity.iloc[: n + 1]), "2a_metade": metrics(res.equity.iloc[n:])}


def sensitivity(md: MarketData, cfg: Config, capital: float = 1000.0) -> pd.DataFrame:
    """Roda variações dos parâmetros principais. Se só um ponto da grade é bom, é sorte, não edge."""
    import copy
    rows = []
    for lbs in [(7, 30, 90), (14, 30, 60), (7, 21, 60), (30, 60, 120)]:
        for reb in (3, 7, 14):
            c = copy.deepcopy(cfg)
            c.strategy.lookbacks, c.strategy.rebalance_days = lbs, reb
            warm = max(max(c.strategy.lookbacks), c.strategy.btc_sma, 120) + 1
            m = run(md, c, capital, start=warm).metrics
            rows.append({"lookbacks": str(lbs), "rebalance": reb, **{k: m[k] for k in
                         ("retorno_total", "sharpe", "max_drawdown", "operacoes")}})
    return pd.DataFrame(rows)

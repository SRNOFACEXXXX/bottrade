"""Carteira, ordens e execução simulada (a mesma usada no backtest e no modo simulação)."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .config import CostParams


@dataclass
class Position:
    units: float
    entry_price: float
    peak_close: float
    stop_price: float


@dataclass
class Portfolio:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)

    def equity(self, prices: dict[str, float]) -> float:
        return self.cash + sum(p.units * prices[s] for s, p in self.positions.items())

    def weights(self, prices: dict[str, float]) -> dict[str, float]:
        eq = self.equity(prices)
        return {s: p.units * prices[s] / eq for s, p in self.positions.items()} if eq > 0 else {}


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str        # "buy" | "sell"
    usd: float       # valor aproximado da ordem
    units: float = 0.0  # para vendas: unidades exatas


@dataclass(frozen=True)
class Fill:
    order: Order
    price: float
    units: float
    usd: float       # caixa gasto (compra) ou recebido (venda)
    fee_usd: float


def plan_orders(pf: Portfolio, targets: dict[str, float], prices: dict[str, float],
                min_trade_usd: float, min_trade_weight: float) -> list[Order]:
    """Diferença entre carteira atual e alvo. Vendas primeiro (liberam caixa)."""
    eq = pf.equity(prices)
    if eq <= 0:
        return []
    cur = pf.weights(prices)
    sells, buys = [], []
    for s in sorted(set(cur) | set(targets)):
        dw = targets.get(s, 0.0) - cur.get(s, 0.0)
        full_exit = s in pf.positions and targets.get(s, 0.0) <= 0
        if not full_exit and abs(dw) < min_trade_weight:
            continue
        usd = abs(dw) * eq
        if usd < min_trade_usd and not full_exit:
            continue
        if dw < 0:
            units = pf.positions[s].units if full_exit else min(pf.positions[s].units, usd / prices[s])
            sells.append(Order(s, "sell", units * prices[s], units))
        else:
            buys.append(Order(s, "buy", usd))
    return sells + buys


class SimBroker:
    """Execução simulada com taxa, slippage e impacto de mercado proporcional à liquidez."""

    def __init__(self, costs: CostParams):
        self.c = costs

    def slip(self, usd: float, adv_usd: float | None) -> float:
        bps = self.c.slippage_bps
        if adv_usd and adv_usd > 0:
            bps += 1e4 * self.c.impact_coef * math.sqrt(usd / adv_usd)
        return bps / 1e4

    def execute(self, pf: Portfolio, order: Order, price: float, adv_usd: float | None = None,
                stop_price: float | None = None) -> Fill | None:
        fee = self.c.fee_bps / 1e4
        if order.side == "buy":
            usd = min(order.usd, pf.cash)
            if usd <= 0:
                return None
            px = price * (1 + self.slip(usd, adv_usd))
            units = usd * (1 - fee) / px
            pf.cash -= usd
            pos = pf.positions.get(order.symbol)
            if pos:
                tot = pos.units + units
                pos.entry_price = (pos.entry_price * pos.units + px * units) / tot
                pos.units = tot
            else:
                pf.positions[order.symbol] = Position(units, px, price, stop_price or 0.0)
            return Fill(order, px, units, usd, usd * fee)
        pos = pf.positions.get(order.symbol)
        if not pos:
            return None
        units = min(order.units or pos.units, pos.units)
        px = price * (1 - self.slip(units * price, adv_usd))
        gross = units * px
        pf.cash += gross * (1 - fee)
        pos.units -= units
        if pos.units <= 1e-12 or pos.units * price < 0.01:
            del pf.positions[order.symbol]
        return Fill(order, px, units, gross * (1 - fee), gross * fee)

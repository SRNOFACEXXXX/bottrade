"""Execução por corretora centralizada via ccxt (Binance, Bybit, OKX, Kraken...).

Por que é o caminho padrão: é onde está o mercado cripto inteiro (BTC e ETH de verdade, centenas de
pares), com liquidez funda e taxa ~0,1%. Você deposita SOL na corretora, o bot vende o que a
estratégia não quer contra a moeda de caixa (USDT) e compra o que ela quer. O bot NUNCA saca.

Proteções antes de cada ordem: mercado ativo, teto em USD por compra, limite de ordens por dia,
spread máximo, desvio do preço de referência, mínimos e precisão da corretora, e ordem LIMITE IOC
(executa já até um preço-teto, o resto é cancelado: nunca há derrapagem acima do limite).
Na Binance, a chave com permissão de saque é recusada.
"""
from __future__ import annotations

import logging
import os
from datetime import date

from .config import ExchangeParams, LiveParams
from .portfolio import Fill, Order, Portfolio, Position
from .universe import Asset

log = logging.getLogger(__name__)


class ExchangeError(RuntimeError):
    pass


def make_client(p: ExchangeParams, with_keys: bool):
    import ccxt
    if not hasattr(ccxt, p.id):
        raise ExchangeError(f"corretora desconhecida no ccxt: {p.id}")
    opts = {"enableRateLimit": True, "options": {"defaultType": "spot"}}
    if with_keys:
        key, secret = os.environ.get("EXCHANGE_API_KEY", ""), os.environ.get("EXCHANGE_API_SECRET", "")
        if not key or not secret:
            raise ExchangeError("defina EXCHANGE_API_KEY e EXCHANGE_API_SECRET no SEU ambiente (.env)")
        opts.update(apiKey=key, secret=secret)
        if os.environ.get("EXCHANGE_API_PASSWORD"):
            opts["password"] = os.environ["EXCHANGE_API_PASSWORD"]
    client = getattr(ccxt, p.id)(opts)
    if p.sandbox:
        client.set_sandbox_mode(True)
    return client


class ExchangePrices:
    """Preços públicos da corretora (não precisa de chave). Usado na simulação e no modo real."""

    def __init__(self, client, quote: str):
        self.client, self.quote = client, quote
        self.last_tickers: dict[str, dict] = {}

    def get(self, symbols: list[str]) -> dict[str, float]:
        mkts = [f"{s}/{self.quote}" for s in symbols]
        markets = getattr(self.client, "markets", None) or self.client.load_markets()
        mkts = [m for m in mkts if m in markets]
        tick = self.client.fetch_tickers(mkts) if mkts else {}
        out = {}
        for m, t in tick.items():
            px = t.get("last") or t.get("close")
            if px and 0 < px < 1e9:
                out[m.split("/")[0]] = float(px)
                self.last_tickers[m.split("/")[0]] = t
        return out


class ExchangeBroker:
    def __init__(self, lv: LiveParams, p: ExchangeParams, client, assets: dict[str, Asset]):
        self.lv, self.p, self.client = lv, p, client
        self.assets = dict(assets)
        self.tokens = self.assets  # interface comum com o broker on-chain
        self.prices = ExchangePrices(client, p.quote)
        self.trades_today: tuple[str, int] = ("", 0)

    # ---- preparação ------------------------------------------------------------
    def load(self) -> list[str]:
        """Mantém só ativos com mercado spot ativo contra a moeda de caixa."""
        markets = self.client.load_markets()
        removed = []
        for sym in list(self.assets):
            m = markets.get(f"{sym}/{self.p.quote}")
            if not m or not m.get("active", True) or not m.get("spot", True):
                removed.append(sym)
                del self.assets[sym]
        return removed

    def check_permissions(self) -> str:
        """Recusa chave com saque liberado onde a corretora permite verificar."""
        if self.client.id == "binance" and hasattr(self.client, "sapi_get_account_apirestrictions"):
            r = self.client.sapi_get_account_apirestrictions()
            if r.get("enableWithdrawals") in (True, "true"):
                raise ExchangeError("a chave tem permissão de SAQUE. Crie uma só com 'spot trading'")
            if not r.get("enableSpotAndMarginTrading", True):
                raise ExchangeError("a chave não tem permissão de trade spot")
            return "chave verificada: trade spot sim, saque não"
        return "verifique na corretora que a chave NÃO permite saque e restrinja por IP"

    # ---- saldos = fonte da verdade --------------------------------------------
    def sync(self, pf: Portfolio, prices: dict[str, float], stop_fn) -> None:
        bal = self.client.fetch_balance()
        free = bal.get("total") or {}
        pf.cash = float(free.get(self.p.quote) or 0.0)
        seen = set()
        for sym in self.assets:
            units, px = float(free.get(sym) or 0.0), prices.get(sym)
            if not px or units * px < 1.0:
                continue
            seen.add(sym)
            pos = pf.positions.get(sym)
            if pos:
                pos.units = units
            else:  # apareceu (ex.: SOL que você depositou)
                pf.positions[sym] = Position(units, px, px, px * (1 - stop_fn(sym)))
        for sym in list(pf.positions):
            if sym not in seen:
                del pf.positions[sym]

    # ---- checagens antes de cada ordem ------------------------------------------
    def _count_trade(self) -> None:
        today = str(date.today())
        day, n = self.trades_today
        n = n + 1 if day == today else 1
        if n > self.lv.max_trades_per_day:
            raise ExchangeError("limite de ordens por dia atingido")
        self.trades_today = (today, n)

    def preorder(self, order: Order, ref_price: float, pf: Portfolio) -> tuple[str, float, float]:
        """Devolve (mercado, quantidade, preço-limite) ou levanta ExchangeError explicando o veto."""
        market = f"{order.symbol}/{self.p.quote}"
        m = self.client.markets.get(market) if getattr(self.client, "markets", None) else None
        if not m or not m.get("active", True):
            raise ExchangeError(f"{market} indisponível")
        t = self.client.fetch_ticker(market)
        bid, ask = float(t.get("bid") or 0), float(t.get("ask") or 0)
        if bid <= 0 or ask <= 0 or ask < bid:
            raise ExchangeError(f"{market}: livro de ofertas inválido")
        mid = (bid + ask) / 2
        spread = (ask - bid) / mid * 100
        if spread > self.p.max_spread_pct:
            raise ExchangeError(f"{market}: spread {spread:.2f}% acima do limite")
        dev = abs(mid / ref_price - 1) * 100
        if dev > self.lv.max_price_deviation_pct:
            raise ExchangeError(f"{market}: preço {dev:.2f}% longe da referência")
        slip = self.p.max_slippage_pct / 100
        if order.side == "buy":
            usd = min(order.usd, self.lv.max_trade_usd, pf.cash * 0.995)
            limit = ask * (1 + slip)
            amount = usd / limit
        else:
            held = pf.positions[order.symbol].units if order.symbol in pf.positions else 0.0
            amount = min(order.units or order.usd / ref_price, held)
            limit = bid * (1 - slip)
        amount = float(self.client.amount_to_precision(market, amount))
        limit = float(self.client.price_to_precision(market, limit))
        lim = m.get("limits") or {}
        min_amt = (lim.get("amount") or {}).get("min") or 0
        min_cost = (lim.get("cost") or {}).get("min") or 0
        if amount <= 0 or amount < min_amt or amount * limit < min_cost:
            raise ExchangeError(f"{market}: ordem abaixo do mínimo da corretora")
        return market, amount, limit

    def execute(self, pf: Portfolio, order: Order, price: float, adv_usd=None, stop_price=None) -> Fill | None:
        market, amount, limit = self.preorder(order, price, pf)
        self._count_trade()
        o = self.client.create_order(market, "limit", order.side, amount, limit, {"timeInForce": "IOC"})
        if o.get("id") and o.get("status") not in ("closed", "canceled", "cancelled", "expired"):
            o = self.client.fetch_order(o["id"], market)
        filled = float(o.get("filled") or 0)
        if filled <= 0:
            log.warning("%s %s: nada executado até o limite %.8f", order.side, market, limit)
            return None
        avg = float(o.get("average") or limit)
        cost = float(o.get("cost") or filled * avg)
        fee = o.get("fee") or {}
        fee_usd = float(fee.get("cost") or 0) if fee.get("currency") == self.p.quote else 0.0
        log.info("%s %s %.8f @ %.8f (limite %.8f)", order.side, market, filled, avg, limit)
        return Fill(order, avg, filled, cost, fee_usd)

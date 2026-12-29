"""Corretora falsa com a mesma interface do ccxt usada pelo bot (para testes de integração)."""
import itertools


class FakeExchange:
    id = "fake"

    def __init__(self, prices: dict[str, float], balance: dict[str, float], quote="USDT",
                 spread=0.001, fill_ratio=1.0, fee=0.001):
        self.px, self.bal, self.quote = dict(prices), dict(balance), quote
        self.spread, self.fill_ratio, self.fee = spread, fill_ratio, fee
        self.orders: list[dict] = []
        self._ids = itertools.count(1)
        self.markets = {}

    def load_markets(self):
        self.markets = {f"{s}/{self.quote}": {"active": True, "spot": True,
                                              "limits": {"amount": {"min": 1e-6}, "cost": {"min": 5}}}
                        for s in self.px}
        return self.markets

    def fetch_ticker(self, m):
        p = self.px[m.split("/")[0]]
        return {"last": p, "bid": p * (1 - self.spread / 2), "ask": p * (1 + self.spread / 2)}

    def fetch_tickers(self, ms):
        return {m: self.fetch_ticker(m) for m in ms}

    def amount_to_precision(self, m, a):
        return f"{a:.6f}"

    def price_to_precision(self, m, p):
        return f"{p:.6f}"

    def fetch_balance(self):
        return {"total": dict(self.bal)}

    def create_order(self, m, typ, side, amount, price, params):
        assert typ == "limit" and params.get("timeInForce") == "IOC"  # nunca ordem a mercado
        base = m.split("/")[0]
        t = self.fetch_ticker(m)
        exec_px = t["ask"] if side == "buy" else t["bid"]
        if (side == "buy" and exec_px > price) or (side == "sell" and exec_px < price):
            filled = 0.0
        else:
            filled = amount * self.fill_ratio
        cost = filled * exec_px
        if side == "buy":
            assert cost <= self.bal.get(self.quote, 0) + 1e-9, "comprou sem saldo"
            self.bal[self.quote] -= cost
            self.bal[base] = self.bal.get(base, 0) + filled * (1 - self.fee)
        else:
            assert filled <= self.bal.get(base, 0) + 1e-9, "vendeu o que não tem"
            self.bal[base] -= filled
            self.bal[self.quote] = self.bal.get(self.quote, 0) + cost * (1 - self.fee)
        o = {"id": str(next(self._ids)), "status": "closed", "filled": filled, "average": exec_px if filled else None,
             "cost": cost, "fee": {"cost": cost * self.fee, "currency": self.quote}, "side": side, "symbol": m}
        self.orders.append(o)
        return o

    def fetch_order(self, oid, m):
        return next(o for o in self.orders if o["id"] == oid)

    def fetch_ohlcv(self, m, tf, limit=1000):
        raise NotImplementedError

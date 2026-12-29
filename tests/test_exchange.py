"""Corretora: checagens pré-ordem, sincronização de saldo e ciclo completo do modo real com mocks."""
from datetime import datetime, timezone

import pytest

from bottrade import trader as tr
from bottrade.config import ExchangeParams, LiveParams
from bottrade.exchange import ExchangeBroker, ExchangeError
from bottrade.portfolio import Order, Portfolio
from bottrade.universe import tradable

from .fake_exchange import FakeExchange


def _broker(prices, bal, lv=None, ex=None, **fx):
    client = FakeExchange(prices, bal, **fx)
    b = ExchangeBroker(lv or LiveParams(), ex or ExchangeParams(), client, {a.symbol: a for a in tradable()})
    b.load()
    return b, client


def test_load_keeps_only_listed_markets():
    b, _ = _broker({"BTC": 50000, "ETH": 3000}, {})
    assert set(b.assets) == {"BTC", "ETH"}


def test_preorder_rejects_wide_spread_and_bad_reference():
    b, _ = _broker({"BTC": 50000}, {"USDT": 1000}, spread=0.02)
    with pytest.raises(ExchangeError, match="spread"):
        b.preorder(Order("BTC", "buy", 100), 50000, Portfolio(1000))
    b, _ = _broker({"BTC": 50000}, {"USDT": 1000})
    with pytest.raises(ExchangeError, match="referência"):
        b.preorder(Order("BTC", "buy", 100), 40000, Portfolio(1000))


def test_preorder_caps_buy_and_respects_minimum():
    b, _ = _broker({"BTC": 50000}, {"USDT": 5000}, lv=LiveParams(max_trade_usd=100))
    m, amt, lim = b.preorder(Order("BTC", "buy", 2000), 50000, Portfolio(5000))
    assert amt * lim <= 100.01 and lim > 50000
    with pytest.raises(ExchangeError, match="mínimo"):
        b.preorder(Order("BTC", "buy", 2), 50000, Portfolio(5000))


def test_execute_limit_ioc_and_trade_cap():
    b, c = _broker({"ETH": 3000}, {"USDT": 1000}, lv=LiveParams(max_trades_per_day=1))
    f = b.execute(Portfolio(1000), Order("ETH", "buy", 300), 3000)
    assert f.units > 0 and c.orders[0]["side"] == "buy"
    with pytest.raises(ExchangeError, match="por dia"):
        b.execute(Portfolio(700), Order("ETH", "buy", 300), 3000)


def test_unfilled_ioc_returns_none():
    b, c = _broker({"ETH": 3000}, {"USDT": 1000}, ex=ExchangeParams(max_slippage_pct=0.01), spread=0.004)
    # ask = 3006, limite = ask*1.0001 -> executa; agora move o preço depois da checagem
    orig = c.fetch_ticker
    calls = {"n": 0}

    def moving(m):
        calls["n"] += 1
        t = orig(m)
        if calls["n"] > 1:
            t = {k: v * 1.01 for k, v in t.items()}
        return t
    c.fetch_ticker = moving
    assert b.execute(Portfolio(1000), Order("ETH", "buy", 300), 3000) is None


def test_sync_reads_deposited_sol_and_ignores_dust():
    b, _ = _broker({"SOL": 150, "BTC": 50000}, {"SOL": 4.0, "BTC": 1e-8, "USDT": 12, "XYZ": 5})
    pf = Portfolio(0)
    b.sync(pf, {"SOL": 150, "BTC": 50000}, lambda s: 0.1)
    assert pf.cash == 12 and set(pf.positions) == {"SOL"}
    assert pf.positions["SOL"].units == 4.0 and pf.positions["SOL"].stop_price == pytest.approx(135)


def test_live_cycle_converts_sol_into_strategy_targets(cfg, monkeypatch):
    """Integração: SOL depositado -> o ciclo vende/compra até a alocação alvo, tudo por ordens limite."""
    from bottrade import data
    md = data.synthetic(700, seed=7)  # cenário com regime de alta (há o que comprar)
    i = len(md.index) - 1
    prices = {s: float(md.close[s].iloc[i]) for s in md.symbols if md.close[s].iloc[i] == md.close[s].iloc[i]}
    b, c = _broker(prices, {"SOL": 10.0}, lv=LiveParams(max_trade_usd=10_000))
    monkeypatch.setattr(tr, "load_market", lambda *a, **k: md)
    t = tr.Trader(cfg, b, b.prices, "live")
    targets = None
    orig = t.strat.target_weights

    def spy(k):
        nonlocal targets
        targets = orig(k)
        return targets
    t.strat.target_weights = spy
    out = t.run_once(datetime(2026, 1, 1, tzinfo=timezone.utc))
    eq0 = 10.0 * prices["SOL"]
    assert out["patrimonio_usd"] == pytest.approx(eq0, rel=0.02)  # só custos, nada some
    w = {s: v / out["patrimonio_usd"] for s, v in out["posicoes"].items()}
    for s, tw in (targets or {}).items():
        assert w.get(s, 0) == pytest.approx(min(tw, cfg.risk.max_position_weight), abs=0.04)
    assert targets and len(c.orders) >= 3
    assert c.orders[0]["side"] == "sell" and c.orders[0]["symbol"] == "SOL/USDT"  # converte o SOL primeiro
    assert all(o["symbol"].endswith("/USDT") for o in c.orders)

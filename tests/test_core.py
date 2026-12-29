from datetime import date

import pandas as pd
import pytest

from bottrade import backtest, config
from bottrade.portfolio import Order, Portfolio, Position, SimBroker, plan_orders
from bottrade.risk import RiskManager
from bottrade.strategy import SectorMomentum


def test_config_rejects_bad_values(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[risk]\nmax_drawdown = 1.5\n")
    with pytest.raises(ValueError):
        config.load(p)
    p.write_text("[risk]\nnao_existe = 1\n")
    with pytest.raises(ValueError):
        config.load(p)


def test_fingerprint_changes_with_strategy():
    a, b = config.load(), config.load()
    b.risk.max_drawdown = 0.5
    assert a.fingerprint() != b.fingerprint()


def test_simbroker_charges_costs():
    c = config.CostParams(fee_bps=30, slippage_bps=20, impact_coef=0)
    pf, br = Portfolio(1000), SimBroker(c)
    br.execute(pf, Order("SOL", "buy", 1000), 100)
    br.execute(pf, Order("SOL", "sell", 0, pf.positions["SOL"].units), 100)
    assert "SOL" not in pf.positions
    assert pf.cash == pytest.approx(1000 * 0.997 / 1.002 * 0.998 * 0.997, rel=1e-9)


def test_plan_orders_sells_first_and_skips_small():
    pf = Portfolio(500, {"A": Position(10, 50, 50, 40)})
    orders = plan_orders(pf, {"B": 0.5, "A": 0.01}, {"A": 50, "B": 10}, 5, 0.03)
    assert [o.side for o in orders] == ["sell", "buy"]
    assert plan_orders(pf, {"A": 0.51}, {"A": 50}, 5, 0.03) == []  # ajuste de 1% ignorado


def test_trailing_stop_only_ratchets_up():
    r = RiskManager(config.RiskParams(stop_atr_mult=2, stop_min_pct=0.1, stop_max_pct=0.2))
    pf = Portfolio(0, {"A": Position(1, 100, 100, 90)})
    r.update_trailing(pf, {"A": 120}, {"A": 0.05})
    assert pf.positions["A"].stop_price == pytest.approx(108)
    r.update_trailing(pf, {"A": 110}, {"A": 0.05})
    assert pf.positions["A"].stop_price == pytest.approx(108)
    assert r.stop_hits(pf, {"A": 107}) == ["A"]


def test_daily_loss_blocks_buys_and_drawdown_halts():
    r = RiskManager(config.RiskParams(daily_loss_limit=0.05, max_drawdown=0.2))
    r.on_equity(1000, date(2025, 1, 1))
    r.on_equity(940, date(2025, 1, 2))  # -6% no dia
    t = r.apply({"A": 0.3, "B": 0.2}, {"A": 0.1}, date(2025, 1, 3))
    assert t == {"A": 0.1}  # não aumenta posição nem abre nova
    r.on_equity(790, date(2025, 1, 4))
    assert r.s.halted and r.apply({"A": 0.3}, {}, date(2025, 1, 5)) == {}


def test_cooldown_and_caps():
    r = RiskManager(config.RiskParams(max_position_weight=0.25, cooldown_days=3))
    r.register_stop("A", date(2025, 1, 1))
    t = r.apply({"A": 0.5, "B": 0.5}, {}, date(2025, 1, 2))
    assert t == {"B": 0.25}
    assert r.apply({"A": 0.5}, {}, date(2025, 1, 5)) == {"A": 0.25}


def test_strategy_goes_to_cash_when_regime_off(md, cfg):
    s = SectorMomentum(cfg.strategy, [x for x in md.symbols if x != "BTC"])
    s.prepare(md)
    for i in range(150, len(md.index)):
        w = s.target_weights(i)
        if s.regime(i) == 0:
            assert w == {}
        assert sum(w.values()) <= 1.0 + 1e-9


def test_backtest_has_no_lookahead(md, cfg):
    """Mudar o futuro não pode mudar o passado."""
    full = backtest.run(md, cfg)
    cut = md.index[500]
    import copy
    md2 = copy.deepcopy(md)
    for f in ("open", "high", "low", "close"):
        getattr(md2, f).loc[md2.index > cut] *= 3.0
    alt = backtest.run(md2, cfg)
    pd.testing.assert_series_equal(full.equity.loc[:cut], alt.equity.loc[:cut])


def test_backtest_metrics_and_kill_switch(md, cfg):
    cfg.risk.max_drawdown = 0.05
    r = backtest.run(md, cfg)
    assert r.metrics["max_drawdown"] > -0.25  # para cedo e vai para caixa
    assert r.metrics["parada_por_drawdown"] != "não"
    assert {"SOL", "BTC"} <= set(r.benchmarks)


def test_core_only_when_trending(md, cfg):
    s = SectorMomentum(cfg.strategy, md.symbols)
    s.prepare(md)
    for i in range(150, len(md.index), 7):
        w = s.target_weights(i)
        for a in cfg.strategy.core_assets:
            if a in w:
                assert bool(s.core_up[a].iloc[i])


def test_explain_is_readable(md, cfg):
    s = SectorMomentum(cfg.strategy, md.symbols)
    s.prepare(md)
    e = s.explain(len(md.index) - 1)
    assert {"leitura", "exposicao", "setores", "alvo", "largura"} <= set(e)


def test_config_validates_execution_and_symbols(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[live]\nexecution = "outra"\n')
    with pytest.raises(ValueError):
        config.load(p)
    p.write_text('symbols = ["NAOEXISTE"]\n')
    with pytest.raises(ValueError):
        config.load(p)

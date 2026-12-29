import numpy as np
import pandas as pd
import pytest

from bottrade import deriv


def _D(n=200, drift=-0.003, spike_day=None, funding=0.0001, apy=0.05, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="D")
    close = pd.DataFrame({c: 100 * np.exp(np.cumsum(drift + 0.01 * rng.standard_normal(n))) for c in deriv.COINS}, index=idx)
    high, low = close * 1.01, close * 0.99
    if spike_day is not None:
        high.iloc[spike_day] = close.iloc[spike_day - 1] * 1.6
    P = {"open": close.shift().fillna(close), "high": high, "low": low, "close": close}
    F = pd.DataFrame(funding, index=idx, columns=list(deriv.COINS))
    return {"P": P, "F": F, "S": close * 1.0, "A": pd.Series(apy, index=idx), "idx": idx}


def _sig(D, bear=True, conv=-2.0):
    return pd.DataFrame({"bear": bear, "conv": conv}, index=D["idx"])


def test_short_profits_in_downtrend_and_receives_funding():
    D = _D()
    eq = deriv.simulate(D, _sig(D), "short", lev=1)
    D0 = _D(funding=0.0)
    eq0 = deriv.simulate(D0, _sig(D0), "short", lev=1)
    assert eq.iloc[-1] > 1000 and eq.iloc[-1] > eq0.iloc[-1]


def test_liquidation_wipes_leg_margin():
    D = _D(drift=0.0, spike_day=50)
    eq = deriv.simulate(D, _sig(D), "short", lev=3)
    assert eq.iloc[51] < eq.iloc[49] * 0.1  # 3x vendido + alta de 60% = margem perdida


def test_lending_accrues_apy():
    D = _D()
    eq = deriv.simulate(D, _sig(D, bear=False), "lend")
    assert eq.iloc[-1] == pytest.approx(1000 * (1 + 0.05 / 365) ** 199, rel=1e-6)


def test_carry_is_market_neutral():
    D = _D(drift=-0.01)  # mercado despencando
    eq = deriv.simulate(D, _sig(D), "carry", thr=0.0)
    assert eq.iloc[-1] > 990  # spot e perp se anulam; sobra funding menos custos


def test_no_position_without_bear_signal():
    D = _D()
    eq = deriv.simulate(D, _sig(D, bear=False), "short", lev=3)
    assert eq.iloc[-1] == pytest.approx(1000)


def test_live_paper_short_liquidation_and_lending(tmp_path, monkeypatch):
    from bottrade import deriv_live
    now = {c: {"mark": 100.0, "oracle": 100.0, "funding": 0.0001} for c in deriv.COINS}
    b = deriv_live.DerivPaper("short_baixa_3x", dict(kind="short", lev=3), tmp_path, 1000, 5.0)
    b.cycle(now, {"bear": True, "conv": -2.0}, {}, 0.05)
    assert len(b.s["legs"]) == 3 and all(l["notional"] < 0 for l in b.s["legs"].values())
    up = {c: {**v, "mark": 140.0} for c, v in now.items()}  # +40% com 3x vendido -> liquida
    b.cycle(up, {"bear": True, "conv": -2.0}, {}, 0.05)
    assert b.s["liquidacoes"] == 3 and b.s["eq"] < 10
    lend = deriv_live.DerivPaper("juros_usdc", dict(kind="lend"), tmp_path, 1000, 5.0)
    lend.cycle(now, {"bear": False, "conv": 0}, {}, 0.05)
    lend.s["ts"] -= 24 * 3600
    lend.cycle(now, {"bear": False, "conv": 0}, {}, 0.05)
    assert lend.s["eq"] == pytest.approx(1000 / 5 * 0.998 * (1 + 0.05 / 365), rel=1e-3)
    assert lend.panel({})["retorno"] > -0.01


def test_round2_variants_run():
    D = _D()
    for name, kw in deriv.variants():
        eq = deriv.simulate(D, _sig(D), **kw)
        assert len(eq) == len(D["idx"]) and eq.iloc[-1] >= 0, name

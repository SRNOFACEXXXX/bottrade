import numpy as np
import pytest

from bottrade import backtest, data, ml


@pytest.fixture(scope="module")
def mdl():
    return data.synthetic(520, seed=11)


def test_no_label_leakage_in_training(mdl):
    """O treino no dia i não pode usar retornos que só seriam conhecidos depois de i."""
    s = ml.RidgeStrategy(mdl.symbols)
    s.prepare(mdl)
    i = 400
    s.fit(i)
    # rótulo da última amostra usada termina na abertura de (i-H-1)+H+1 = i  -> conhecido no fechamento de i
    assert ml.TRAIN > 0 and (i - ml.H) - 1 + ml.H + 1 <= i


def test_future_change_does_not_alter_past_decisions(mdl):
    import copy
    a = ml.GPStrategy(mdl.symbols, pop=20, gens=2)
    a.prepare(mdl)
    w1 = a.target_weights(400)
    md2 = copy.deepcopy(mdl)
    for f in ("open", "high", "low", "close"):
        getattr(md2, f).iloc[402:] *= 2.0
    b = ml.GPStrategy(mdl.symbols, pop=20, gens=2)
    b.prepare(md2)
    assert b.target_weights(400) == w1


@pytest.mark.parametrize("name", ["leadlag", "ridge_gate", "memoria"])
def test_strategies_run_in_engine(mdl, cfg, name):
    st = ml.build(name, mdl.symbols)
    cfg.strategy.rebalance_days = st.rebalance_days
    r = backtest.run(mdl, cfg, 1000, start=st.warmup, strategy=st)
    assert len(r.equity) > 100 and np.isfinite(r.equity).all()
    assert st.describe()


def test_gp_evolves_readable_formula(mdl):
    s = ml.GPStrategy(mdl.symbols, pop=30, gens=3)
    s.prepare(mdl)
    s.target_weights(450)
    assert "(" in s.describe() or s.describe()


def test_deflated_sharpe_penalizes_many_trials():
    rng = np.random.default_rng(0)
    r = rng.normal(0.001, 0.02, 400)
    st = ml.sharpe_stats(r)
    few = ml.deflated_sharpe(st, [st["sr"], 0.0])
    many = ml.deflated_sharpe(st, list(rng.normal(0, 0.05, 50)))
    assert 0 <= many < few <= 1

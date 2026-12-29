import pytest
from datetime import datetime, timedelta, timezone

from bottrade import trader as tr
from bottrade.portfolio import SimBroker


class FakePrices:
    def __init__(self, md, i):
        self.md, self.i = md, i

    def get(self, symbols):
        row = self.md.close.iloc[self.i]
        return {s: float(row[s]) for s in symbols if s in row and row[s] == row[s]}


def test_paper_cycle_persists_and_respects_stop_file(md, cfg, monkeypatch):
    monkeypatch.setattr(tr, "load_market", lambda *a, **k: md)
    t = tr.Trader(cfg, SimBroker(cfg.costs), FakePrices(md, len(md.index) - 1), "paper", 1000)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    s1 = t.run_once(now)
    assert s1["patrimonio_usd"] > 0
    t2 = tr.Trader(cfg, SimBroker(cfg.costs), t.prices, "paper", 1000)  # recarrega do disco
    assert t2.pf.cash == t.pf.cash and t2.last_rebalance == "2026-01-01"
    (t2.dir / "STOP").touch()
    s2 = t2.run_once(now + timedelta(days=1))
    assert s2["posicoes"] == {} and "STOP" in s2["parado"]


def test_session_seed_cycle_and_report(md, cfg, monkeypatch):
    from bottrade import session
    monkeypatch.setattr(tr, "load_market", lambda *a, **k: md)
    i = len(md.index) - 1
    sol = float(md.close["SOL"].iloc[i])
    monkeypatch.setattr(session, "sol_brl_usd", lambda: (sol, sol * 5.5))
    t = tr.Trader(cfg, SimBroker(cfg.costs), FakePrices(md, i), "paper", 0)
    info = session.seed_with_brl(t, 1000)
    assert t.pf.positions["SOL"].units == pytest.approx(1000 / (sol * 5.5))
    monkeypatch.setattr(session.time, "sleep", lambda s: None)
    calls = {"n": 0}
    real = datetime.now

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            calls["n"] += 1
            return real(tz) if calls["n"] < 4 else real(tz) + timedelta(days=2)
    monkeypatch.setattr(session, "datetime", Clock)
    assert session.run_until(t, real(timezone.utc) + timedelta(hours=1), 300, panel=True) >= 1
    import json
    pj = json.loads((t.dir / "painel.json").read_text())
    assert pj["brl_inicial"] == 1000 and pj["serie"] and "retorno" in pj and "leitura" in pj
    txt = session.report(cfg.state_dir)
    assert "Resultado" in txt and "segurar SOL" in txt and info["usd_brl"] == pytest.approx(5.5)

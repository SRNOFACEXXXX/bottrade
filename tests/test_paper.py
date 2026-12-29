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

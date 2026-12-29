"""Gestão de risco obrigatória: stop móvel por ATR, cooldown, limite de perda diária,
kill switch por drawdown máximo e trava manual por arquivo STOP."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

from .config import RiskParams
from .portfolio import Portfolio


@dataclass
class RiskState:
    peak_equity: float = 0.0
    day: str = ""
    day_start_equity: float = 0.0
    last_equity: float = 0.0
    buys_blocked_day: str = ""
    halted: bool = False
    halt_reason: str = ""
    cooldown_until: dict[str, str] = field(default_factory=dict)


class RiskManager:
    def __init__(self, p: RiskParams, state: RiskState | None = None):
        self.p = p
        self.s = state or RiskState()

    # ---- stops -------------------------------------------------------------
    def stop_distance(self, atr_pct: float | None) -> float:
        d = self.p.stop_atr_mult * (atr_pct if atr_pct and atr_pct == atr_pct else self.p.stop_min_pct)
        return min(max(d, self.p.stop_min_pct), self.p.stop_max_pct)

    def update_trailing(self, pf: Portfolio, closes: dict[str, float], atr: dict[str, float]) -> None:
        for s, pos in pf.positions.items():
            c = closes.get(s)
            if c is None or c != c:
                continue
            pos.peak_close = max(pos.peak_close, c)
            pos.stop_price = max(pos.stop_price, pos.peak_close * (1 - self.stop_distance(atr.get(s))))

    def stop_hits(self, pf: Portfolio, lows: dict[str, float]) -> list[str]:
        return [s for s, pos in pf.positions.items() if lows.get(s, float("inf")) <= pos.stop_price]

    def register_stop(self, symbol: str, today: date) -> None:
        self.s.cooldown_until[symbol] = str(today + timedelta(days=self.p.cooldown_days))

    # ---- limites de perda ----------------------------------------------------
    def on_equity(self, equity: float, today: date) -> None:
        """Chamar a cada marcação a mercado (fechamento no backtest; cada ciclo no modo real)."""
        t = str(today)
        if self.s.day != t:  # novo dia: referência é a última marcação do dia anterior
            self.s.day, self.s.day_start_equity = t, (self.s.last_equity or equity)
        self.s.last_equity = equity
        if equity < self.s.day_start_equity * (1 - self.p.daily_loss_limit):
            self.s.buys_blocked_day = t
        self.s.peak_equity = max(self.s.peak_equity, equity)
        if self.s.peak_equity > 0 and equity <= self.s.peak_equity * (1 - self.p.max_drawdown):
            self.halt(f"drawdown máximo de {self.p.max_drawdown:.0%} atingido")

    def halt(self, reason: str) -> None:
        if not self.s.halted:
            self.s.halted, self.s.halt_reason = True, reason

    def reset_halt(self, equity: float) -> None:
        self.s.halted, self.s.halt_reason, self.s.peak_equity = False, "", equity

    # ---- filtro dos alvos da estratégia -------------------------------------
    def apply(self, targets: dict[str, float], current: dict[str, float], today: date) -> dict[str, float]:
        if self.s.halted:
            return {}
        out = {}
        t = str(today)
        for s, w in targets.items():
            if self.s.cooldown_until.get(s, "") >= t:
                w = min(w, current.get(s, 0.0))
            out[s] = min(w, self.p.max_position_weight)
        tot = sum(out.values())
        if tot > self.p.max_gross_exposure:
            out = {s: w * self.p.max_gross_exposure / tot for s, w in out.items()}
        blocked_yesterday = str(today - timedelta(days=1))
        if self.s.buys_blocked_day in (t, blocked_yesterday):
            out = {s: min(w, current.get(s, 0.0)) for s, w in out.items()}
        return {s: w for s, w in out.items() if w > 0}

    def to_dict(self) -> dict:
        return asdict(self.s)

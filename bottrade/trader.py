"""Loop contínuo (simulação ou real). A mesma estratégia e o mesmo risco do backtest.

Simulação: preços reais da Jupiter, execução simulada com custos, carteira em state/paper.json.
Real: mesma lógica, mas a carteira vem dos saldos on-chain e a execução é swap na Jupiter.
"""
from __future__ import annotations

import dataclasses as dc
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .data import load_market
from .portfolio import Order, Portfolio, Position, SimBroker, plan_orders
from .risk import RiskManager, RiskState
from .strategy import SectorMomentum
from .universe import tradable

log = logging.getLogger(__name__)


def _write_atomic(path: Path, obj) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, default=str)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class Trader:
    def __init__(self, cfg: Config, broker, prices, mode: str, capital: float = 1000.0, data_client=None,
                 strategy=None, state_name: str | None = None):
        self.cfg, self.broker, self.prices, self.mode = cfg, broker, prices, mode
        self.data_client = data_client
        self.dir = Path(cfg.state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.name = state_name or mode
        self.state_path = self.dir / f"{self.name}.json"
        self.tokens = {t.symbol: t for t in tradable(cfg.symbols)}
        if hasattr(broker, "tokens"):
            self.tokens = {s: t for s, t in self.tokens.items() if s in broker.tokens}
        st = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.pf = Portfolio(st.get("cash", capital if mode == "paper" else 0.0),
                            {s: Position(**p) for s, p in st.get("positions", {}).items()})
        self.risk = RiskManager(cfg.risk, RiskState(**st["risk"]) if "risk" in st else None)
        self.last_rebalance = st.get("last_rebalance", "")
        self.last_regime = st.get("last_regime")
        self.strat = strategy or SectorMomentum(cfg.strategy, list(self.tokens))

    def save(self) -> None:
        _write_atomic(self.state_path, {
            "cash": self.pf.cash, "positions": {s: dc.asdict(p) for s, p in self.pf.positions.items()},
            "risk": self.risk.to_dict(), "last_rebalance": self.last_rebalance,
            "last_regime": self.last_regime, "updated": datetime.now(timezone.utc).isoformat()})

    def _log_fill(self, f, why: str) -> None:
        with open(self.dir / f"{self.name}-trades.jsonl", "a") as fh:
            fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "ativo": f.order.symbol,
                                 "lado": f.order.side, "motivo": why, "preco": f.price,
                                 "unidades": f.units, "usd": f.usd, "taxa": f.fee_usd}) + "\n")
        log.info("%s %s %s %.4f @ %.6f (%s)", self.name, f.order.side, f.order.symbol, f.units, f.price, why)

    def _exec(self, order: Order, px: float, why: str, adv=None, stop=None) -> None:
        try:
            f = self.broker.execute(self.pf, order, px, adv, stop_price=stop)
        except Exception as e:  # uma ordem falhar não pode derrubar o loop nem o controle de risco
            log.error("ordem %s %s falhou: %s", order.side, order.symbol, e)
            return
        if f:
            if order.side == "buy" and order.symbol in self.pf.positions and stop:
                p = self.pf.positions[order.symbol]
                p.stop_price = max(p.stop_price, stop)
            self._log_fill(f, why)

    def run_once(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        today = now.date()
        md = load_market(list(self.tokens.values()), self.cfg.data_source, with_macro=self.cfg.strategy.use_macro,
                         client=self.data_client, quote=self.cfg.exchange.quote)
        self.strat.prepare(md)
        i = len(md.index) - 1
        atr = {s: float(v) for s, v in self.strat.atr_pct.iloc[i].items() if v == v}
        adv = {s: float(v) for s, v in self.strat.liq.iloc[i].items() if v == v}
        px = self.prices.get(list(self.tokens))
        if not px:
            raise RuntimeError("sem preços ao vivo")
        if hasattr(self.broker, "sync"):
            self.broker.sync(self.pf, px, lambda sym: self.risk.stop_distance(atr.get(sym)))
        if (self.dir / "STOP").exists():
            self.risk.halt("arquivo STOP encontrado (parada manual)")
        held_px = {s: px.get(s, p.peak_close) for s, p in self.pf.positions.items()}
        self.risk.on_equity(self.pf.equity(held_px), today)
        self.risk.update_trailing(self.pf, px, atr)
        for s in self.risk.stop_hits(self.pf, px):
            pos = self.pf.positions[s]
            self._exec(Order(s, "sell", pos.units * px[s], pos.units), px[s], "stop", adv.get(s))
            self.risk.register_stop(s, today)
        if self.risk.s.halted:
            for s, pos in list(self.pf.positions.items()):
                if s in px:
                    self._exec(Order(s, "sell", pos.units * px[s], pos.units), px[s], "kill switch", adv.get(s))
        else:
            reg = self.strat.regime(i)
            due = not self.last_rebalance or (
                (today - datetime.fromisoformat(self.last_rebalance).date()).days >= self.cfg.strategy.rebalance_days)
            if due or (self.last_regime is not None and reg < self.last_regime and self.last_rebalance != str(today)):
                cur_px = {s: px[s] for s in set(self.pf.positions) | set(self.tokens) if s in px}
                targets = self.risk.apply(self.strat.target_weights(i), self.pf.weights(cur_px), today)
                targets = {s: w for s, w in targets.items() if s in px}
                for o in plan_orders(self.pf, targets, cur_px, self.cfg.risk.min_trade_usd,
                                     self.cfg.strategy.min_trade_weight):
                    stop = cur_px[o.symbol] * (1 - self.risk.stop_distance(atr.get(o.symbol)))
                    self._exec(o, cur_px[o.symbol], "rebalance", adv.get(o.symbol), stop)
                    if hasattr(self.broker, "sync"):  # real: reconcilia com a chain após cada swap
                        self.broker.sync(self.pf, px, lambda sym: self.risk.stop_distance(atr.get(sym)))
                self.last_rebalance, self.last_regime = str(today), reg
        held_px = {s: px.get(s, p.peak_close) for s, p in self.pf.positions.items()}
        eq = self.pf.equity(held_px)
        self.save()
        summary = {"modo": self.mode, "patrimonio_usd": round(eq, 2), "caixa_usdc": round(self.pf.cash, 2),
                   "posicoes": {s: round(p.units * held_px[s], 2) for s, p in self.pf.positions.items()},
                   "regime": self.strat.regime(i), "parado": self.risk.s.halt_reason or "não"}
        log.info("ciclo: %s", summary)
        return summary

    def run(self, poll_seconds: int) -> None:
        log.info("iniciando modo %s (Ctrl+C para sair; crie %s/STOP para zerar e parar)", self.mode, self.dir)
        while True:
            try:
                self.run_once()
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log.exception("ciclo falhou: %s", e)
            time.sleep(poll_seconds)


def make_paper(cfg: Config, capital: float) -> Trader:
    """Simulação com preços reais públicos da corretora configurada (sem chave)."""
    from .exchange import ExchangePrices, make_client
    client = make_client(cfg.exchange, with_keys=False)
    client.load_markets()
    return Trader(cfg, SimBroker(cfg.costs), ExchangePrices(client, cfg.exchange.quote), "paper", capital,
                  data_client=client)


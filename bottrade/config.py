"""Configuração tipada e validada. Carrega de TOML (config.toml) por cima dos padrões."""
from __future__ import annotations

import dataclasses as dc
import hashlib
import json
import math
import tomllib
from pathlib import Path


@dc.dataclass
class StrategyParams:
    lookbacks: tuple[int, ...] = (7, 30, 90)
    lookback_weights: tuple[float, ...] = (0.2, 0.4, 0.4)
    vol_window: int = 30
    top_sectors: int = 2
    tokens_per_sector: int = 2
    min_sector_score: float = 0.0
    target_vol: float = 0.60          # vol anual alvo da carteira
    btc_sma: int = 100
    sol_sma: int = 50
    min_liquidity_usd: float = 250_000  # volume diário mediano mínimo (30d)
    rebalance_days: int = 7
    min_trade_weight: float = 0.03    # ignora ajustes menores que 3% da carteira (economiza taxa)
    use_macro: bool = True


@dc.dataclass
class RiskParams:
    max_position_weight: float = 0.30
    max_gross_exposure: float = 1.0
    stop_atr_mult: float = 3.0
    stop_min_pct: float = 0.08
    stop_max_pct: float = 0.25
    cooldown_days: int = 7
    daily_loss_limit: float = 0.06    # perdeu 6% no dia -> sem compras até amanhã
    max_drawdown: float = 0.30        # caiu 30% do pico -> zera tudo e PARA (kill switch)
    min_trade_usd: float = 5.0


@dc.dataclass
class CostParams:
    fee_bps: float = 25.0             # taxa média de pool/DEX
    slippage_bps: float = 20.0
    impact_coef: float = 0.02         # impacto ~ coef * sqrt(ordem / volume diário)


@dc.dataclass
class LiveParams:
    enabled: bool = False             # 1ª das 3 travas do modo real
    quote_mint_symbol: str = "USDC"
    max_trade_usd: float = 200.0      # teto por ordem
    max_trades_per_day: int = 30
    max_price_impact_pct: float = 1.0
    max_quote_deviation_pct: float = 2.5  # cotação vs preço de referência
    slippage_bps: int = 80
    sol_fee_reserve: float = 0.05     # SOL guardado para taxas, nunca negociado
    poll_seconds: int = 300
    jupiter_base: str = "https://lite-api.jup.ag"
    priority_fee_lamports: int = 200_000


@dc.dataclass
class Config:
    symbols: list[str] = dc.field(default_factory=list)  # vazio = universo todo
    data_source: str = "kraken"
    strategy: StrategyParams = dc.field(default_factory=StrategyParams)
    risk: RiskParams = dc.field(default_factory=RiskParams)
    costs: CostParams = dc.field(default_factory=CostParams)
    live: LiveParams = dc.field(default_factory=LiveParams)
    state_dir: str = "state"

    def validate(self) -> "Config":
        s, r, c, lv = self.strategy, self.risk, self.costs, self.live
        _req(len(s.lookbacks) == len(s.lookback_weights) > 0, "lookbacks e pesos com mesmo tamanho")
        _req(all(1 <= x <= 365 for x in s.lookbacks), "lookbacks entre 1 e 365")
        _req(1 <= s.top_sectors <= 10 and 1 <= s.tokens_per_sector <= 10, "top_sectors/tokens_per_sector")
        _req(0 < s.target_vol <= 5, "target_vol")
        _req(1 <= s.rebalance_days <= 90, "rebalance_days")
        _req(0 < r.max_position_weight <= 1 and 0 < r.max_gross_exposure <= 1, "pesos máximos")
        _req(0 < r.stop_min_pct <= r.stop_max_pct < 1, "stops")
        _req(0 < r.daily_loss_limit <= 1 and 0 < r.max_drawdown <= 1, "limites de perda (0-1]")
        _req(0 <= c.fee_bps < 1000 and 0 <= c.slippage_bps < 1000, "custos")
        _req(0 < lv.max_trade_usd and 0 < lv.max_price_impact_pct <= 10, "limites do modo real")
        _req(10 <= lv.slippage_bps <= 500, "slippage do modo real entre 10 e 500 bps")
        _req(lv.poll_seconds >= 30, "poll_seconds >= 30")
        _req(lv.jupiter_base.startswith("https://"), "jupiter_base deve ser https")
        return self

    def fingerprint(self) -> str:
        """Hash dos parâmetros que definem a estratégia. Mudou algo -> precisa aprovar de novo."""
        d = dc.asdict(self)
        d.pop("state_dir", None)
        d["live"] = {k: v for k, v in d["live"].items() if k not in ("poll_seconds", "enabled")}
        return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _req(ok: bool, msg: str) -> None:
    if not ok:
        raise ValueError(f"config inválida: {msg}")


def _merge(obj, data: dict):
    names = {f.name: f for f in dc.fields(obj)}
    for k, v in data.items():
        if k not in names:
            raise ValueError(f"config: chave desconhecida '{k}'")
        cur = getattr(obj, k)
        if dc.is_dataclass(cur):
            _merge(cur, v)
        else:
            if isinstance(cur, tuple):
                v = tuple(v)
            if isinstance(v, float) and not math.isfinite(v):
                raise ValueError(f"config: {k} não é finito")
            setattr(obj, k, v)
    return obj


def load(path: str | Path | None = None) -> Config:
    cfg = Config()
    if path:
        with open(path, "rb") as f:
            _merge(cfg, tomllib.load(f))
    return cfg.validate()

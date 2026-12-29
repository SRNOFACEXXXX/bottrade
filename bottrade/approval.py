"""Aprovação da estratégia pelo usuário antes do modo real.

`bottrade plan` gera state/plan.json e mostra o plano; `bottrade approve <código>` grava a
aprovação. O código é o fingerprint do config: qualquer mudança de parâmetro invalida a aprovação.
"""
from __future__ import annotations

import dataclasses as dc
import json
from datetime import datetime, timezone
from pathlib import Path

from .config import Config


def plan_text(cfg: Config, snapshot: dict | None, bt: dict | None) -> str:
    r, lv, s = cfg.risk, cfg.live, cfg.strategy
    lines = [
        "PLANO DA ESTRATÉGIA",
        f"código de aprovação: {cfg.fingerprint()}",
        "",
        "O que o bot faz:",
        f"- a cada {s.rebalance_days} dias (ou quando o regime muda) escolhe os {s.top_sectors} setores com",
        f"  melhor momentum ajustado ao risco e até {s.tokens_per_sector} tokens em cada; o resto fica em USDC",
        f"- só compra com BTC acima da média de {s.btc_sma}d e SOL acima da de {s.sol_sma}d (metade se só um);",
        "  com dólar ou juros dos EUA subindo forte, reduz a exposição" if s.use_macro else "  filtro macro desligado",
        f"- volatilidade alvo da carteira: {s.target_vol:.0%} ao ano",
        "",
        "Limites de risco:",
        f"- no máximo {r.max_position_weight:.0%} da carteira por token",
        f"- stop móvel de {r.stop_min_pct:.0%} a {r.stop_max_pct:.0%} conforme a volatilidade; {r.cooldown_days}d sem recomprar",
        f"- perdeu {r.daily_loss_limit:.0%} no dia: sem compras até o dia seguinte",
        f"- caiu {r.max_drawdown:.0%} do pico: vende tudo para USDC e PARA até você reativar",
        f"- até US$ {lv.max_trade_usd:.0f} por compra, {lv.max_trades_per_day} ordens por dia, impacto máx {lv.max_price_impact_pct}%",
        f"- {lv.sol_fee_reserve} SOL sempre reservado para taxas",
    ]
    if snapshot:
        lines += ["", f"Hoje ({snapshot['data']}): regime {snapshot['regime']}", f"alocação alvo: {snapshot['alvo'] or 'tudo em USDC'}"]
    if bt:
        lines += ["", "Backtest com dados reais:", json.dumps(bt, ensure_ascii=False)]
    lines += ["", "Para aprovar:  bottrade approve " + cfg.fingerprint()]
    return "\n".join(lines)


def write_plan(cfg: Config, text: str, snapshot: dict | None, synthetic: bool = False) -> Path:
    d = Path(cfg.state_dir)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "plan.json"
    p.write_text(json.dumps({"fingerprint": cfg.fingerprint(), "gerado": datetime.now(timezone.utc).isoformat(),
                             "config": dc.asdict(cfg), "hoje": snapshot, "sintetico": synthetic, "texto": text},
                            indent=2, ensure_ascii=False, default=str))
    return p


def approve(cfg: Config, code: str) -> Path:
    if code != cfg.fingerprint():
        raise ValueError("código não confere com o config atual; rode `bottrade plan` de novo")
    plan = Path(cfg.state_dir) / "plan.json"
    if not plan.exists():
        raise ValueError("gere o plano primeiro com `bottrade plan`")
    info = json.loads(plan.read_text())
    if info.get("sintetico") or info.get("fingerprint") != code:
        raise ValueError("o plano salvo é de dados sintéticos ou de outro config; rode `bottrade plan` com dados reais")
    p = Path(cfg.state_dir) / "approval.json"
    p.write_text(json.dumps({"fingerprint": code, "aprovado_em": datetime.now(timezone.utc).isoformat()}))
    return p


def is_approved(cfg: Config) -> bool:
    p = Path(cfg.state_dir) / "approval.json"
    try:
        return json.loads(p.read_text()).get("fingerprint") == cfg.fingerprint()
    except (OSError, ValueError):
        return False

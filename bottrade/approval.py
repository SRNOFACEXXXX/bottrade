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
        f"- opera em: {'corretora ' + cfg.exchange.id + ' contra ' + cfg.exchange.quote if lv.execution == 'exchange' else 'Solana on-chain via Jupiter contra USDC'}",
        "  (o SOL que você depositar é vendido/convertido conforme a estratégia mandar)",
        f"- núcleo: {s.core_weight:.0%} em {'/'.join(s.core_assets)} quando estão acima da média de {s.core_sma}d",
        f"- satélite: a cada {s.rebalance_days} dias escolhe os {s.top_sectors} setores com melhor momentum",
        f"  ajustado ao risco e até {s.tokens_per_sector} ativos em cada; o resto fica em caixa",
        f"- exposição cheia com BTC acima da média de {s.btc_sma}d e mais da metade do mercado acima da",
        f"  média de {s.breadth_sma}d; metade se só um dos dois; zero se nenhum (risco caindo = age no mesmo dia)",
        "  com dólar ou juros dos EUA subindo forte, reduz a exposição" if s.use_macro else "  filtro macro desligado",
        f"- volatilidade alvo da carteira: {s.target_vol:.0%} ao ano",
        "",
        "Limites de risco:",
        f"- no máximo {r.max_position_weight:.0%} da carteira por token",
        f"- stop móvel de {r.stop_min_pct:.0%} a {r.stop_max_pct:.0%} conforme a volatilidade; {r.cooldown_days}d sem recomprar",
        f"- perdeu {r.daily_loss_limit:.0%} no dia: sem compras até o dia seguinte",
        f"- caiu {r.max_drawdown:.0%} do pico: vende tudo para USDC e PARA até você reativar",
        f"- até US$ {lv.max_trade_usd:.0f} por compra, {lv.max_trades_per_day} ordens por dia, preço no máx",
        f"  {lv.max_price_deviation_pct}% longe da referência, ordens limite (nunca a mercado)",
    ]
    if snapshot:
        lines += ["", f"Momento do mercado ({snapshot['data']}): {snapshot['leitura']}",
                  f"- BTC {snapshot['btc_vs_media']}; {snapshot['largura']}; macro {snapshot['macro']}",
                  f"- setores mais fortes: {list(snapshot['setores'])[:3]}",
                  f"- alocação alvo hoje: {snapshot['alvo'] or 'tudo em caixa'}"]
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

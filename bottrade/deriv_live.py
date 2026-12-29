"""Simulação ao vivo das estratégias de alavancagem/DeFi com preços, funding e juros reais.
Nenhuma chave, nenhuma ordem real: tudo é contabilizado em dólares fictícios."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import deriv, http

log = logging.getLogger(__name__)


def hl_now() -> dict:
    meta, ctxs = http.post_json(deriv.HL, {"type": "metaAndAssetCtxs"})
    out = {}
    for u, c in zip(meta["universe"], ctxs):
        if u["name"] in deriv.COINS:
            out[u["name"]] = {"mark": float(c["markPx"]), "oracle": float(c["oraclePx"]), "funding": float(c["funding"])}
    return out


class DerivPaper:
    def __init__(self, name: str, kw: dict, state_dir: Path, brl: float, usd_brl: float):
        self.name, self.kw = name, kw
        self.path = state_dir / f"{name}.json"
        if self.path.exists():
            self.s = json.loads(self.path.read_text())
        else:
            self.s = {"eq": brl / usd_brl * (1 - 0.002), "usd_brl": usd_brl, "brl0": brl, "legs": {}, "carry": False,
                      "day": "", "ts": None, "px": {}, "serie": [], "ops": [], "liquidacoes": 0}

    def _op(self, txt: str) -> None:
        self.s["ops"].insert(0, {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "txt": txt})
        self.s["ops"] = self.s["ops"][:40]

    def cycle(self, now: dict, sig: dict, fund7: dict, apy: float) -> None:
        s, kw = self.s, self.kw
        t = time.time()
        dt_h = (t - s["ts"]) / 3600 if s["ts"] else 0.0
        eq, n = s["eq"], len(deriv.COINS)
        # ---- marcação a mercado, funding, juros e liquidação desde o último ciclo
        pnl, idle = 0.0, True
        for c, leg in list(s["legs"].items()):
            p0, p1 = s["px"].get(c, {}), now[c]
            if kw["kind"] == "carry":
                pnl += leg["N"] * ((p1["oracle"] / p0["oracle"] - 1) - (p1["mark"] / p0["mark"] - 1)) + leg["N"] * p1["funding"] * dt_h
                idle = False
                continue
            L = abs(leg["notional"]) / leg["margin"]
            adverse = (p1["mark"] / leg["entry"] - 1) * (-1 if leg["notional"] < 0 else 1) * -1
            if adverse >= 1 / L - deriv.MM:
                pnl -= leg["margin"] + abs(leg["notional"]) * deriv.LIQ_FEE + leg["upnl"]
                self._op(f"LIQUIDADO {'vendido' if leg['notional'] < 0 else 'comprado'} {c}")
                s["liquidacoes"] += 1
                del s["legs"][c]
                continue
            move = leg["notional"] * (p1["mark"] / p0["mark"] - 1)
            leg["upnl"] += move
            pnl += move - leg["notional"] * p1["funding"] * dt_h
            idle = False
        if kw["kind"] == "lend" or (kw.get("lend") and idle):
            pnl += eq * apy * dt_h / (365 * 24)
        eq = max(eq + pnl, 0.0)
        # ---- decisão diária (dados do dia anterior completo)
        today = datetime.now(timezone.utc).date().isoformat()
        if s["day"] != today:
            s["day"] = today
            if kw["kind"] in ("short", "conv"):
                if kw["kind"] == "short":
                    tgt = -kw["lev"] if sig["bear"] else 0.0
                else:
                    cv = sig["conv"]
                    tgt = 0.0 if not np.isfinite(cv) or abs(cv) < kw.get("thr", 1.0) else float(np.clip(kw.get("k", 1) * cv, -3, 2))
                cur = sum(l["notional"] for l in s["legs"].values()) / eq if eq else 0
                if abs(tgt - cur) > 0.05:
                    eq -= abs(tgt - cur) * eq * deriv.PERP_FEE
                    s["legs"] = {} if tgt == 0 else {c: {"notional": tgt / n * eq, "margin": eq / n, "entry": now[c]["mark"], "upnl": 0.0}
                                                     for c in deriv.COINS}
                    self._op(f"{'fora' if tgt == 0 else ('vendido ' if tgt < 0 else 'comprado ') + f'{abs(tgt):.1f}x'} em BTC/ETH/SOL"
                             f" (regime {'baixa' if sig['bear'] else 'não-baixa'}, convicção {sig['conv']:+.2f})")
            elif kw["kind"] == "carry":
                want = sum(v > kw["thr"] for v in fund7.values()) >= 2
                if want != s["carry"]:
                    eq -= eq / 1.5 * (deriv.SPOT_FEE + deriv.PERP_FEE)
                    s["carry"] = want
                    s["legs"] = {c: {"N": eq / 1.5 / n} for c in deriv.COINS} if want else {}
                    self._op(("montou" if want else "desmontou") + " carry spot+perp " +
                             ", ".join(f"{c} {v:+.1%}/ano" for c, v in fund7.items()))
        s["eq"], s["ts"], s["px"] = eq, t, now
        s["serie"].append([datetime.now(timezone.utc).isoformat(timespec="seconds"), round(eq * s["usd_brl"], 2)])
        self.path.write_text(json.dumps(s))

    def panel(self, evidence: dict) -> dict:
        s = self.s
        brl = s["eq"] * s["usd_brl"]
        pos = {f"{'vendido' if l.get('notional', 0) < 0 else 'carry' if 'N' in l else 'comprado'} {c}":
               round(abs(l.get("notional", l.get("N", 0))) * s["usd_brl"], 2) for c, l in s["legs"].items()}
        return {"nome": self.name, "modelo": deriv.DESC.get(self.name.rsplit("_", 1)[0], self.name), "evidencia": evidence,
                "patrimonio_brl": round(brl, 2), "retorno": brl / s["brl0"] - 1, "serie": s["serie"][-600:],
                "posicoes": pos, "caixa_brl": round(brl, 2) if not s["legs"] else 0.0,
                "operacoes": [{"ts": o["ts"], "lado": "info", "ativo": o["txt"], "brl": 0} for o in s["ops"][:10]],
                "liquidacoes": s["liquidacoes"], "atualizado": s["serie"][-1][0] if s["serie"] else None}

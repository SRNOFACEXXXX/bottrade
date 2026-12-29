"""Modo real: preços e swaps pela Jupiter, assinatura local com a chave do usuário.

Travas (todas precisam estar ligadas para operar dinheiro real):
  1) live.enabled = true no config.toml
  2) BOTTRADE_LIVE=1 no ambiente
  3) flag --live na linha de comando
  4) estratégia aprovada pelo usuário (state/approval.json com o mesmo fingerprint do config)

Caminho alternativo à corretora: autocustódia total, mas só negocia o que existe na Solana
(SOL, BTC/ETH embrulhados, JUP, PYTH, RENDER, HNT...) e com custo efetivo maior em tokens menores.

Proteções por ordem: teto em USD por compra, limite de ordens por dia, impacto de preço máximo,
desvio máximo entre a cotação e o preço de referência, e checagem de que a transação devolvida
pela API tem a carteira do bot como pagadora antes de assinar.
A chave só é lida de variável de ambiente/arquivo local, nunca é registrada em log nem salva.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import stat
import time
from dataclasses import dataclass
from datetime import date

from . import http
from .config import JupiterParams, LiveParams
from .portfolio import Fill, Order, Portfolio, Position
from .universe import SOL_MINT, USDC_MINT, Asset as Token

log = logging.getLogger(__name__)
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCAQpMjuo")


class LiveError(RuntimeError):
    pass


class _Redact(logging.Filter):
    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secret and self.secret in record.getMessage():
            record.msg, record.args = "[mensagem com segredo removida]", ()
        return True


def load_keypair():
    """Carrega a chave do ambiente do usuário. Nunca imprime nem persiste."""
    from solders.keypair import Keypair  # dependência opcional: pip install .[live]
    path = os.environ.get("SOLANA_KEYPAIR_PATH", "").strip()
    secret = os.environ.get("SOLANA_PRIVATE_KEY", "").strip()
    if path:
        st = os.stat(path)
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise LiveError(f"permissões abertas demais em {path}; rode: chmod 600 {path}")
        with open(path) as f:
            arr = json.load(f)
        if not (isinstance(arr, list) and len(arr) == 64 and all(isinstance(x, int) and 0 <= x < 256 for x in arr)):
            raise LiveError("arquivo de keypair inválido (esperado JSON com 64 bytes)")
        return Keypair.from_bytes(bytes(arr))
    if secret:
        logging.getLogger().addFilter(_Redact(secret))
        try:
            return Keypair.from_base58_string(secret)
        except Exception:
            raise LiveError("SOLANA_PRIVATE_KEY inválida") from None
    raise LiveError("defina SOLANA_KEYPAIR_PATH ou SOLANA_PRIVATE_KEY no SEU ambiente (.env)")


class JupiterPrices:
    def __init__(self, base: str, tokens: dict[str, Token]):
        self.base, self.tokens = base.rstrip("/"), tokens

    def get(self, symbols: list[str]) -> dict[str, float]:
        mints = {self.tokens[s].mint: s for s in symbols if s in self.tokens and self.tokens[s].mint}
        out: dict[str, float] = {}
        mint_list = list(mints)
        for k in range(0, len(mint_list), 50):
            js = http.get_json(f"{self.base}/price/v3", {"ids": ",".join(mint_list[k:k + 50])})
            for mint, info in (js or {}).items():
                px = float((info or {}).get("usdPrice") or 0)
                if mint in mints and 0 < px < 1e9:
                    out[mints[mint]] = px
        return out


@dataclass
class Rpc:
    url: str

    def call(self, method: str, params: list):
        js = http.post_json(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, retries=2)
        if "error" in js:
            raise LiveError(f"RPC {method}: {js['error'].get('message', js['error'])}")
        return js["result"]


class JupiterBroker:
    def __init__(self, lv: LiveParams, jp: JupiterParams, tokens: dict[str, Token], keypair, rpc_url: str):
        self.lv, self.p, self.kp = lv, jp, keypair
        self.pubkey = str(keypair.pubkey())
        self.base = jp.base.rstrip("/")
        http.allow_host(rpc_url)
        self.rpc = Rpc(rpc_url)
        self.tokens = dict(tokens)
        self.trades_today: tuple[str, int] = ("", 0)

    # ---- verificação dos tokens -----------------------------------------------
    def verify_tokens(self) -> list[str]:
        """Confere mint/símbolo/decimais na Jupiter. Token que não bate é retirado do universo."""
        removed = []
        for sym, tok in list(self.tokens.items()):
            try:
                res = http.get_json(f"{self.base}/tokens/v2/search", {"query": tok.mint})
                info = next((x for x in res if x.get("id") == tok.mint), None)
                ok = info and str(info.get("symbol", "")).upper().lstrip("$") == (tok.jup_symbol or sym).upper()
                if ok and int(info["decimals"]) != tok.decimals:
                    log.warning("%s: decimais %s na Jupiter (config %s); usando o da Jupiter",
                                sym, info["decimals"], tok.decimals)
                    self.tokens[sym] = Token(**{**tok.__dict__, "decimals": int(info["decimals"])})
            except Exception as e:
                ok = False
                log.warning("%s: verificação falhou (%s)", sym, e)
            if not ok:
                removed.append(sym)
                self.tokens.pop(sym)
        return removed

    # ---- saldos on-chain = fonte da verdade -------------------------------------
    def balances(self) -> dict[str, float]:
        """Saldos por mint (em unidades do token)."""
        out = {SOL_MINT: self.rpc.call("getBalance", [self.pubkey])["value"] / 1e9}
        for prog in TOKEN_PROGRAMS:
            res = self.rpc.call("getTokenAccountsByOwner",
                                [self.pubkey, {"programId": prog}, {"encoding": "jsonParsed"}])
            for acc in res["value"]:
                info = acc["account"]["data"]["parsed"]["info"]
                amt = float(info["tokenAmount"]["uiAmountString"] or 0)
                out[info["mint"]] = out.get(info["mint"], 0.0) + amt
        return out

    def sync(self, pf: Portfolio, prices: dict[str, float], atr_stop) -> None:
        bal = self.balances()
        pf.cash = bal.get(USDC_MINT, 0.0)
        seen = set()
        for sym, tok in self.tokens.items():
            units = bal.get(tok.mint, 0.0)
            if tok.mint == SOL_MINT:
                units = max(0.0, units - self.p.sol_fee_reserve)
            px = prices.get(sym)
            if not px or units * px < 1.0:  # poeira
                continue
            seen.add(sym)
            pos = pf.positions.get(sym)
            if pos:
                pos.units = units
            else:  # posição que apareceu (ex.: SOL depositado pelo usuário)
                pf.positions[sym] = Position(units, px, px, px * (1 - atr_stop(sym)))
        for sym in list(pf.positions):
            if sym not in seen:
                del pf.positions[sym]

    # ---- execução ---------------------------------------------------------------
    def _count_trade(self) -> None:
        today = str(date.today())
        day, n = self.trades_today
        n = n + 1 if day == today else 1
        if n > self.lv.max_trades_per_day:
            raise LiveError("limite de ordens por dia atingido")
        self.trades_today = (today, n)

    def quote(self, in_mint: str, out_mint: str, amount: int) -> dict:
        return http.get_json(f"{self.base}/swap/v1/quote", {
            "inputMint": in_mint, "outputMint": out_mint, "amount": amount,
            "slippageBps": self.p.slippage_bps, "restrictIntermediateTokens": "true"})

    def check_quote(self, q: dict, in_mint: str, out_mint: str, amount: int,
                    in_dec: int, out_dec: int, expected_out_per_in: float) -> None:
        if q.get("inputMint") != in_mint or q.get("outputMint") != out_mint or int(q.get("inAmount", -1)) != amount:
            raise LiveError("cotação não corresponde ao pedido")
        impact = abs(float(q.get("priceImpactPct") or 0)) * 100
        if impact > self.p.max_price_impact_pct:
            raise LiveError(f"impacto de preço {impact:.2f}% acima do limite")
        got = (int(q["outAmount"]) / 10 ** out_dec) / (amount / 10 ** in_dec)
        dev = abs(got / expected_out_per_in - 1) * 100
        if dev > self.lv.max_price_deviation_pct:
            raise LiveError(f"cotação desvia {dev:.2f}% do preço de referência")

    def execute(self, pf: Portfolio, order: Order, price: float, adv_usd=None, stop_price=None) -> Fill | None:
        tok = self.tokens.get(order.symbol)
        if not tok:
            raise LiveError(f"{order.symbol} não verificado")
        usdc_dec = 6
        if order.side == "buy":
            usd = min(order.usd, self.lv.max_trade_usd, pf.cash)
            if usd < 1:
                return None
            in_mint, out_mint, amount = USDC_MINT, tok.mint, int(usd * 10 ** usdc_dec)
            in_dec, out_dec, expected = usdc_dec, tok.decimals, 1 / price
        else:
            units = min(order.units or order.usd / price, pf.positions[order.symbol].units)
            in_mint, out_mint, amount = tok.mint, USDC_MINT, int(units * 10 ** tok.decimals)
            in_dec, out_dec, expected = tok.decimals, usdc_dec, price
        if amount <= 0:
            return None
        self._count_trade()
        q = self.quote(in_mint, out_mint, amount)
        self.check_quote(q, in_mint, out_mint, amount, in_dec, out_dec, expected)
        sig = self._swap_and_send(q)
        out_amt = int(q["outAmount"]) / 10 ** out_dec
        in_amt = amount / 10 ** in_dec
        log.info("swap %s %s confirmado: %s", order.side, order.symbol, sig)
        if order.side == "buy":
            return Fill(order, in_amt / out_amt, out_amt, in_amt, 0.0)
        return Fill(order, out_amt / in_amt, in_amt, out_amt, 0.0)

    def _swap_and_send(self, quote: dict) -> str:
        from solders.transaction import VersionedTransaction
        js = http.post_json(f"{self.base}/swap/v1/swap", {
            "quoteResponse": quote, "userPublicKey": self.pubkey, "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True, "prioritizationFeeLamports": self.p.priority_fee_lamports})
        raw = VersionedTransaction.from_bytes(base64.b64decode(js["swapTransaction"]))
        if str(raw.message.account_keys[0]) != self.pubkey:
            raise LiveError("transação recebida não tem a carteira do bot como pagadora; recusada")
        signed = VersionedTransaction(raw.message, [self.kp])
        sig = self.rpc.call("sendTransaction", [base64.b64encode(bytes(signed)).decode(),
                                                {"encoding": "base64", "maxRetries": 3}])
        self._confirm(sig)
        return sig

    def _confirm(self, sig: str, timeout: float = 75) -> None:
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = self.rpc.call("getSignatureStatuses", [[sig], {"searchTransactionHistory": False}])["value"][0]
            if st:
                if st.get("err"):
                    raise LiveError(f"transação falhou on-chain: {st['err']}")
                if st.get("confirmationStatus") in ("confirmed", "finalized"):
                    return
            time.sleep(2)
        raise LiveError(f"sem confirmação em {timeout:.0f}s (assinatura {sig}); saldos serão reconciliados")

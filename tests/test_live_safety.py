import base64
import json
import os
from datetime import date

import pytest

from bottrade import approval, http, live
from bottrade.config import JupiterParams, LiveParams
from bottrade.portfolio import Order, Portfolio
from bottrade.universe import TOKENS, USDC_MINT

solders = pytest.importorskip("solders")
from solders.hash import Hash  # noqa: E402
from solders.keypair import Keypair  # noqa: E402
from solders.message import MessageV0  # noqa: E402
from solders.system_program import TransferParams, transfer  # noqa: E402
from solders.transaction import VersionedTransaction  # noqa: E402

TOK = {t.symbol: t for t in TOKENS}


def _tx_b64(payer: Keypair) -> str:
    ix = transfer(TransferParams(from_pubkey=payer.pubkey(), to_pubkey=Keypair().pubkey(), lamports=1))
    msg = MessageV0.try_compile(payer.pubkey(), [ix], [], Hash.default())
    tx = VersionedTransaction(msg, [payer])
    return base64.b64encode(bytes(tx)).decode()


def test_http_only_allowlisted_https():
    with pytest.raises(http.HttpError):
        http.get_json("http://api.kraken.com/x")
    with pytest.raises(http.HttpError):
        http.get_json("https://evil.example.com/x")


def test_keypair_file_permissions(tmp_path, monkeypatch):
    kp = Keypair()
    p = tmp_path / "k.json"
    p.write_text(json.dumps(list(bytes(kp))))
    os.chmod(p, 0o644)
    monkeypatch.setenv("SOLANA_KEYPAIR_PATH", str(p))
    with pytest.raises(live.LiveError):
        live.load_keypair()
    os.chmod(p, 0o600)
    assert live.load_keypair().pubkey() == kp.pubkey()


def _broker(kp, **kw):
    return live.JupiterBroker(LiveParams(**kw), JupiterParams(), {"SOL": TOK["SOL"]}, kp,
                              "https://api.mainnet-beta.solana.com")


def test_quote_checks():
    b = _broker(Keypair())
    sol = TOK["SOL"].mint
    good = {"inputMint": USDC_MINT, "outputMint": sol, "inAmount": "100000000", "outAmount": "666666666",
            "priceImpactPct": "0.001"}
    b.check_quote(good, USDC_MINT, sol, 100_000_000, 6, 9, 1 / 150)
    with pytest.raises(live.LiveError, match="desvia"):
        b.check_quote({**good, "outAmount": "500000000"}, USDC_MINT, sol, 100_000_000, 6, 9, 1 / 150)
    with pytest.raises(live.LiveError, match="impacto"):
        b.check_quote({**good, "priceImpactPct": "0.05"}, USDC_MINT, sol, 100_000_000, 6, 9, 1 / 150)
    with pytest.raises(live.LiveError, match="corresponde"):
        b.check_quote({**good, "outputMint": USDC_MINT}, USDC_MINT, sol, 100_000_000, 6, 9, 1 / 150)


def test_refuses_to_sign_foreign_payer(monkeypatch):
    kp = Keypair()
    b = _broker(kp)
    monkeypatch.setattr(http, "post_json", lambda url, body, **k: {"swapTransaction": _tx_b64(Keypair())})
    with pytest.raises(live.LiveError, match="pagadora"):
        b._swap_and_send({})


def test_buy_is_capped_and_signed(monkeypatch):
    kp = Keypair()
    b = _broker(kp, max_trade_usd=50)
    sol = TOK["SOL"].mint
    sent = {}

    def get_json(url, params=None, **k):
        assert params["amount"] == 50_000_000  # teto de US$ 50 respeitado
        return {"inputMint": USDC_MINT, "outputMint": sol, "inAmount": str(params["amount"]),
                "outAmount": str(int(50 / 100 * 1e9)), "priceImpactPct": "0"}

    def post_json(url, body, **k):
        if url.endswith("/swap/v1/swap"):
            return {"swapTransaction": _tx_b64(kp)}
        if body["method"] == "sendTransaction":
            tx = VersionedTransaction.from_bytes(base64.b64decode(body["params"][0]))
            sent["ok"] = tx.verify_with_results()[0] if hasattr(tx, "verify_with_results") else True
            return {"result": "SIG"}
        return {"result": {"value": [{"confirmationStatus": "confirmed", "err": None}]}}

    monkeypatch.setattr(http, "get_json", get_json)
    monkeypatch.setattr(http, "post_json", post_json)
    f = b.execute(Portfolio(1000), Order("SOL", "buy", 500), 100)
    assert f.usd == 50 and f.units == pytest.approx(0.5) and "ok" in sent


def test_trade_limit_per_day():
    b = _broker(Keypair(), max_trades_per_day=1)
    b._count_trade()
    with pytest.raises(live.LiveError):
        b._count_trade()


def test_approval_flow(cfg):
    with pytest.raises(ValueError):
        approval.approve(cfg, cfg.fingerprint())  # sem plano
    approval.write_plan(cfg, "x", None, synthetic=True)
    with pytest.raises(ValueError):
        approval.approve(cfg, cfg.fingerprint())  # plano sintético não vale
    approval.write_plan(cfg, "x", None)
    with pytest.raises(ValueError):
        approval.approve(cfg, "errado")
    approval.approve(cfg, cfg.fingerprint())
    assert approval.is_approved(cfg)
    cfg.risk.max_drawdown = 0.9
    assert not approval.is_approved(cfg)  # mudou o config -> precisa aprovar de novo


def test_live_cli_blocked_without_all_locks(cfg, monkeypatch, tmp_path, capsys):
    from bottrade import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOTTRADE_LIVE", raising=False)
    assert cli.main(["live", "--once"]) == 2
    assert "BOTTRADE_LIVE" in capsys.readouterr().err

"""Cliente HTTP mínimo e defensivo (só stdlib).

- só HTTPS e só para hosts permitidos (evita SSRF / exfiltração por config adulterada)
- timeout, limite de tamanho de resposta, retry com backoff em 429/5xx
- nunca registra corpo de requisição (pode conter transação assinada)
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

ALLOWED_HOSTS: set[str] = {
    "api.kraken.com",
    "api.coingecko.com",
    "fred.stlouisfed.org",
    "lite-api.jup.ag",
    "api.jup.ag",
    "api.mainnet-beta.solana.com",
    "api.hyperliquid.xyz",
    "yields.llama.fi",
}
MAX_BYTES = 8_000_000
USER_AGENT = "bottrade/0.1"


class HttpError(RuntimeError):
    pass


def allow_host(url: str) -> None:
    """Permite explicitamente o host de uma URL (ex.: RPC privado vindo do .env)."""
    host = urllib.parse.urlsplit(url).hostname
    if host:
        ALLOWED_HOSTS.add(host.lower())


def _check(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise HttpError(f"apenas https é permitido: {parts.scheme}")
    if (parts.hostname or "").lower() not in ALLOWED_HOSTS:
        raise HttpError(f"host não permitido: {parts.hostname}")


def request(url: str, params: dict | None = None, *, body: dict | None = None,
            timeout: float = 20, retries: int = 3, headers: dict | None = None, max_bytes: int = MAX_BYTES) -> bytes:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    _check(url)
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise HttpError("resposta grande demais")
                return raw
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 504):
                raise HttpError(f"HTTP {e.code} em {urllib.parse.urlsplit(url).hostname}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
        if attempt < retries:
            time.sleep(min(2 ** attempt * 1.5, 20))
    raise HttpError(f"falha após {retries + 1} tentativas: {type(last).__name__}")


def get_json(url: str, params: dict | None = None, **kw):
    return json.loads(request(url, params, **kw))


def post_json(url: str, body: dict, **kw):
    return json.loads(request(url, body=body, **kw))


def get_text(url: str, params: dict | None = None, **kw) -> str:
    return request(url, params, **kw).decode("utf-8", "replace")

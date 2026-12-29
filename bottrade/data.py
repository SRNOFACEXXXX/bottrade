"""Dados de mercado: barras diárias OHLC + volume em USD.

Fontes sem chave: Kraken (≈720 dias) com fallback CoinGecko (365 dias, só fechamento),
indicadores macro do FRED (dólar e juros de 10 anos), e um gerador sintético para testes.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import numpy as np
import pandas as pd

from . import http
from .universe import BY_SYMBOL, Asset

log = logging.getLogger(__name__)
FIELDS = ("open", "high", "low", "close", "volume_usd")


@dataclass
class MarketData:
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    volume_usd: pd.DataFrame
    macro: pd.DataFrame | None = None  # colunas: dollar, us10y (já defasadas)

    @property
    def index(self) -> pd.DatetimeIndex:
        return self.close.index

    @property
    def symbols(self) -> list[str]:
        return list(self.close.columns)

    @classmethod
    def from_bars(cls, bars: dict[str, pd.DataFrame], macro: pd.DataFrame | None = None) -> "MarketData":
        frames = {f: pd.DataFrame({s: b[f] for s, b in bars.items()}).sort_index() for f in FIELDS}
        idx = frames["close"].index
        if macro is not None and len(macro):
            macro = macro.reindex(idx.union(macro.index)).ffill().reindex(idx)
        return cls(**frames, macro=macro)


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    df = df[~df.index.duplicated(keep="last")].sort_index()
    for c in ("open", "high", "low", "close"):
        df = df[(df[c] > 0) & np.isfinite(df[c])]
    df["volume_usd"] = df["volume_usd"].clip(lower=0).fillna(0)
    return df


def kraken_daily(pair: str) -> pd.DataFrame:
    js = http.get_json("https://api.kraken.com/0/public/OHLC", {"pair": pair, "interval": 1440})
    if js.get("error"):
        raise http.HttpError(f"kraken {pair}: {js['error']}")
    key = next(k for k in js["result"] if k != "last")
    rows = js["result"][key]
    df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "vwap", "vol", "n"])
    df.index = pd.to_datetime(df["t"].astype(int), unit="s").dt.normalize()
    df = df.astype({c: float for c in ("open", "high", "low", "close", "vwap", "vol")})
    df["volume_usd"] = df["vwap"] * df["vol"]
    return _clean(df[["open", "high", "low", "close", "volume_usd"]].iloc[:-1])  # descarta candle em aberto


def coingecko_daily(cg_id: str, days: int = 365) -> pd.DataFrame:
    js = http.get_json(f"https://api.coingecko.com/api/v3/coins/{cg_id}/market_chart",
                       {"vs_currency": "usd", "days": days, "interval": "daily"})
    px = pd.DataFrame(js["prices"], columns=["t", "close"])
    vol = pd.DataFrame(js["total_volumes"], columns=["t", "volume_usd"])
    df = px.merge(vol, on="t")
    df.index = pd.to_datetime(df["t"], unit="ms").dt.normalize()
    df["open"] = df["close"].shift(1).fillna(df["close"])
    df["high"] = df[["open", "close"]].max(axis=1)
    df["low"] = df[["open", "close"]].min(axis=1)
    return _clean(df[list(FIELDS)].iloc[:-1])


def fred_series(series_id: str) -> pd.Series:
    txt = http.get_text("https://fred.stlouisfed.org/graph/fredgraph.csv", {"id": series_id})
    df = pd.read_csv(StringIO(txt))
    df.columns = ["date", "v"]
    s = pd.to_numeric(df["v"], errors="coerce")
    s.index = pd.to_datetime(df["date"])
    return s.dropna()


_MACRO_CACHE: dict = {}


def load_macro(lag_days: int = 2, ttl_s: float = 6 * 3600) -> pd.DataFrame | None:
    """Dólar amplo (DTWEXBGS) e juros 10 anos (DGS10). Defasado p/ não usar dado que ainda não saiu."""
    hit = _MACRO_CACHE.get(lag_days)
    if hit and time.time() - hit[0] < ttl_s:
        return hit[1]
    try:
        m = pd.DataFrame({"dollar": fred_series("DTWEXBGS"), "us10y": fred_series("DGS10")})
        m = m.asfreq("D").ffill()
        m.index = m.index + pd.Timedelta(days=lag_days)
        _MACRO_CACHE[lag_days] = (time.time(), m)
        return m
    except Exception as e:  # macro é opcional: sem ela o filtro fica neutro
        log.warning("macro indisponível (%s); seguindo sem filtro macro", e)
        return None


def _cache_get(path: Path, ttl_h: float) -> pd.DataFrame | None:
    if path.exists() and time.time() - path.stat().st_mtime < ttl_h * 3600:
        return pd.read_csv(path, index_col=0, parse_dates=True)
    return None


def exchange_daily(client, market: str, limit: int = 1000) -> pd.DataFrame:
    """Barras diárias direto da corretora (ccxt). Volume em USD ≈ volume base × fechamento."""
    rows = client.fetch_ohlcv(market, "1d", limit=limit)
    df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "vol"])
    df.index = pd.to_datetime(df["t"], unit="ms").dt.normalize()
    df["volume_usd"] = df["vol"] * df["close"]
    return _clean(df[list(FIELDS)].iloc[:-1])


def load_market(tokens: list[Asset], source: str = "kraken", cache_dir: str | None = "data_cache",
                ttl_h: float = 6, with_macro: bool = True, client=None, quote: str = "USDT") -> MarketData:
    bars: dict[str, pd.DataFrame] = {}
    cache = Path(cache_dir) if cache_dir else None
    if cache:
        cache.mkdir(parents=True, exist_ok=True)
    toks = list(tokens) + ([BY_SYMBOL["BTC"]] if all(t.symbol != "BTC" for t in tokens) else [])
    for tok in toks:
        cpath = cache / f"{tok.symbol}.csv" if cache else None
        df = _cache_get(cpath, ttl_h) if cpath else None
        if df is None:
            df = _fetch(tok, source, client, quote)
            if df is not None and cpath:
                df.to_csv(cpath)
        if df is None or len(df) < 30:
            log.warning("%s: sem dados suficientes, fora do universo", tok.symbol)
            continue
        bars[tok.symbol] = df
    if "BTC" not in bars:
        raise RuntimeError("sem dados de BTC: não dá para medir o regime de mercado")
    return MarketData.from_bars(bars, load_macro() if with_macro else None)


def _fetch(tok: Asset, source: str, client=None, quote: str = "USDT") -> pd.DataFrame | None:
    order = {"kraken": ["kraken", "coingecko"], "coingecko": ["coingecko", "kraken"]}.get(
        source, ["exchange", "kraken", "coingecko"])
    for src in order:
        try:
            if src == "exchange" and client is not None:
                return exchange_daily(client, f"{tok.symbol}/{quote}")
            if src == "kraken" and tok.kraken:
                return kraken_daily(tok.kraken)
            if src == "coingecko" and tok.coingecko:
                time.sleep(2.5)  # respeita limite do plano gratuito
                return coingecko_daily(tok.coingecko)
        except Exception as e:
            log.info("%s via %s falhou: %s", tok.symbol, src, e)
    return None


def synthetic(n_days: int = 900, seed: int = 7, symbols: list[str] | None = None) -> MarketData:
    """Mercado sintético com regimes (alta/baixa/lateral), fator de mercado, fator de setor e caudas gordas.
    Serve para TESTAR o código, não para provar que a estratégia ganha dinheiro."""
    from .universe import ASSETS
    rng = np.random.default_rng(seed)
    toks = [t for t in ASSETS if not symbols or t.symbol in symbols or t.symbol == "BTC"]
    idx = pd.date_range("2023-01-01", periods=n_days, freq="D")
    # cadeia de Markov de regimes
    drift = {0: 0.0025, 1: -0.003, 2: 0.0}
    trans = np.array([[0.985, 0.005, 0.01], [0.008, 0.982, 0.01], [0.012, 0.012, 0.976]])
    reg = np.zeros(n_days, int)
    for i in range(1, n_days):
        reg[i] = rng.choice(3, p=trans[reg[i - 1]])
    mkt = np.array([drift[r] for r in reg]) + 0.025 * rng.standard_t(4, n_days) / math.sqrt(2)
    sectors = sorted({t.sector for t in toks})
    sec_f = {s: 0.012 * rng.standard_t(4, n_days) / math.sqrt(2) + rng.normal(0, 0.0008)
             + np.repeat(rng.normal(0, 0.003, n_days // 60 + 1), 60)[:n_days] for s in sectors}
    bars = {}
    for t in toks:
        beta = 0.7 if t.symbol == "BTC" else rng.uniform(1.0, 1.6)
        sf = 0 if t.symbol == "BTC" else sec_f[t.sector]
        r = beta * mkt + sf + 0.02 * rng.standard_t(4, n_days) / math.sqrt(2)
        close = 10 * np.exp(np.cumsum(r))
        op = close / np.exp(r * rng.uniform(0.2, 1.0, n_days))
        rng_hl = np.abs(rng.normal(0, 0.025, n_days))
        high = np.maximum(op, close) * (1 + rng_hl)
        low = np.minimum(op, close) * (1 - rng_hl)
        vol = rng.lognormal(math.log(5e6), 0.5, n_days)
        df = pd.DataFrame({"open": op, "high": high, "low": low, "close": close, "volume_usd": vol}, index=idx)
        start = int(rng.integers(0, n_days // 4)) if t.symbol not in ("BTC", "ETH", "SOL") else 0
        bars[t.symbol] = df.iloc[start:]
    return MarketData.from_bars(bars)

"""Historical OHLCV download with pagination and an on-disk CSV cache."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import pandas as pd

from app.config import BASE_DIR, tf_seconds
from app.core.indicators import ohlcv_to_frame

log = logging.getLogger(__name__)
CACHE_DIR = BASE_DIR / "data" / "cache"


def _cache_path(exchange_id: str, symbol: str, timeframe: str) -> Path:
    return CACHE_DIR / f"{exchange_id}_{symbol.replace('/', '-').replace(':', '-')}_{timeframe}.csv"


async def fetch_history(
    exchange,  # ccxt.async_support exchange instance
    symbol: str,
    timeframe: str,
    since_ms: int,
    until_ms: int | None = None,
    page_limit: int = 1000,
    use_cache: bool = True,
) -> pd.DataFrame:
    """Fetch closed candles in ``[since_ms, until_ms)``, paginating and caching to CSV.

    The most recent (still forming) candle is always excluded.
    """
    step = tf_seconds(timeframe) * 1000
    now_ms = int(time.time() * 1000)
    last_closed_open = (now_ms // step) * step - step
    until_ms = min(until_ms or now_ms, last_closed_open + step)
    path = _cache_path(exchange.id, symbol, timeframe)
    cached = pd.DataFrame()
    if use_cache and path.exists():
        try:
            cached = pd.read_csv(path)
        except Exception:  # corrupted cache -> refetch
            cached = pd.DataFrame()

    rows: list[list[float]] = []
    cursor = since_ms
    if not cached.empty and cached["time"].min() <= since_ms:
        cursor = int(cached["time"].max()) + step
    while cursor < until_ms:
        batch = await _fetch_with_retry(exchange, symbol, timeframe, cursor, page_limit)
        if not batch:
            break
        rows.extend(batch)
        nxt = int(batch[-1][0]) + step
        if nxt <= cursor:
            break
        cursor = nxt
        if len(batch) < 2:
            break

    fresh = ohlcv_to_frame(rows) if rows else pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
    frames = [x for x in (cached, fresh) if not x.empty]
    df = pd.concat(frames, ignore_index=True) if frames else fresh
    if not df.empty:
        df = df.drop_duplicates("time", keep="last").sort_values("time")
        df = df[df["time"] < last_closed_open + step]
        if use_cache:
            path.parent.mkdir(parents=True, exist_ok=True)
            df.to_csv(path, index=False)
        df = df[(df["time"] >= since_ms) & (df["time"] < until_ms)]
    return df.reset_index(drop=True).astype({"time": "int64"}) if not df.empty else df


async def _fetch_with_retry(exchange, symbol: str, timeframe: str, since: int, limit: int, attempts: int = 5) -> list:
    delay = 1.0
    for k in range(attempts):
        try:
            return await exchange.fetch_ohlcv(symbol, timeframe, since=since, limit=limit)
        except Exception as exc:  # network / rate-limit errors
            if k == attempts - 1:
                raise
            log.warning("fetch_ohlcv %s %s failed (%s), retrying in %.1fs", symbol, timeframe, exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
    return []


def history_days_for(timeframe: str) -> int:
    """Default amount of history used for validation per timeframe (~5-9k bars)."""
    return {"1m": 7, "5m": 30, "15m": 75, "30m": 120, "1h": 240, "2h": 400, "4h": 900, "1d": 1500}.get(timeframe, 365)


async def load_pair(exchange, symbol: str, timeframe: str, htf_timeframe: str, days: int | None = None,
                    htf_warmup_bars: int = 260) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Download LTF history plus enough HTF history for the trend filter's warm-up."""
    days = days or history_days_for(timeframe)
    now = int(time.time() * 1000)
    since = now - days * 86_400_000
    htf_since = since - htf_warmup_bars * tf_seconds(htf_timeframe) * 1000
    ltf = await fetch_history(exchange, symbol, timeframe, since)
    htf = await fetch_history(exchange, symbol, htf_timeframe, htf_since)
    return ltf, htf


def make_exchange(exchange_id: str):
    """Create a ccxt async exchange for public market data."""
    import ccxt.async_support as ccxt_async

    from app.core.net import ensure_threaded_dns

    ensure_threaded_dns()
    cls = getattr(ccxt_async, exchange_id)
    return cls({"enableRateLimit": True, "timeout": 20_000})

"""Real-time market data: ccxt.pro WebSocket streams with REST fallback.

* Warm-up: every (symbol, timeframe) buffer is seeded with REST history.
* Streaming: ``watch_ohlcv`` per (symbol, timeframe) and ``watch_ticker`` per
  symbol, each in its own task with exponential-backoff auto-reconnect and gap
  backfill after reconnects.
* REST mode (``MARKET_DATA_MODE=rest``) or repeated WebSocket failure: polling.
* A watchdog guarantees candle-close events even if a stream goes quiet, by
  fetching the latest candles over REST once a candle is overdue.

A candle is *closed* once a newer candle has been seen or its end time has
passed; only closed candles ever reach the strategy.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import pandas as pd

from app.config import Settings, tf_seconds
from app.core.events import EventBus, Topic
from app.core.indicators import ohlcv_to_frame
from app.core.net import ensure_threaded_dns

log = logging.getLogger(__name__)


def now_ms() -> int:
    return int(time.time() * 1000)


class MarketDataService:
    def __init__(self, settings: Settings, bus: EventBus) -> None:
        self.settings = settings
        self.bus = bus
        self.exchange: Any = None
        self.rest: Any = None
        self.symbols: list[str] = list(settings.symbols)
        self.timeframes: list[str] = settings.all_timeframes
        self.buffers: dict[tuple[str, str], list[list[float]]] = {}
        self.last_price: dict[str, float] = {}
        self.last_tick_ms: dict[str, int] = {}
        self._closed_emitted: dict[tuple[str, str], int] = {}
        self._tasks: list[asyncio.Task] = []
        self._running = False
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.mode = settings.market_data_mode
        self.stream_state: dict[str, dict[str, Any]] = {}
        self.ready = asyncio.Event()

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        ensure_threaded_dns()
        self._running = True
        import ccxt.async_support as ccxt_async

        self.rest = getattr(ccxt_async, self.settings.exchange_id)({"enableRateLimit": True, "timeout": 20_000})
        if self.mode == "websocket":
            try:
                import ccxt.pro as ccxtpro

                self.exchange = getattr(ccxtpro, self.settings.exchange_id)({"enableRateLimit": True, "timeout": 20_000})
            except Exception as exc:
                log.warning("ccxt.pro unavailable for %s (%s); falling back to REST polling", self.settings.exchange_id, exc)
                self.mode = "rest"
        self._tasks.append(asyncio.create_task(self._bootstrap(), name="md-bootstrap"))

    async def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for ex in (self.exchange, self.rest):
            if ex is not None:
                try:
                    await ex.close()
                except Exception:
                    pass

    async def _bootstrap(self) -> None:
        delay = 2.0
        while self._running:
            try:
                await self.rest.load_markets()
                break
            except Exception as exc:
                self._set_state("exchange", "error", str(exc))
                log.warning("load_markets failed: %s (retry in %.0fs)", exc, delay)
                await asyncio.sleep(delay + random.uniform(0, 3))  # jitter avoids a reconnect stampede
                delay = min(delay * 2, 60)
        unknown = [s for s in self.symbols if s not in self.rest.markets]
        if unknown:
            log.error("Symbols not listed on %s, ignored: %s", self.settings.exchange_id, unknown)
            self.symbols = [s for s in self.symbols if s in self.rest.markets]
        self._set_state("exchange", "connected", self.settings.exchange_id)

        await asyncio.gather(*(self._warmup(s, tf) for s in self.symbols for tf in self.timeframes))
        self.ready.set()
        await self.bus.publish(Topic.STATUS, {"market": self.status()})

        if self.mode == "websocket":
            # Stagger subscriptions: exchanges (e.g. Binance, 5 msgs/s) close the socket
            # with code 1008 if many subscribe messages arrive at once.
            for s in self.symbols:
                self._tasks.append(asyncio.create_task(self._watch_ticker_loop(s), name=f"ticker-{s}"))
                await asyncio.sleep(0.4)
                for tf in self.timeframes:
                    self._tasks.append(asyncio.create_task(self._watch_ohlcv_loop(s, tf), name=f"ohlcv-{s}-{tf}"))
                    await asyncio.sleep(0.4)
        else:
            self._tasks.append(asyncio.create_task(self._rest_poll_loop(), name="rest-poll"))
        self._tasks.append(asyncio.create_task(self._watchdog_loop(), name="md-watchdog"))

    # ------------------------------------------------------------------ access
    def candles(self, symbol: str, timeframe: str, closed_only: bool = True) -> pd.DataFrame:
        rows = list(self.buffers.get((symbol, timeframe), []))
        if closed_only and rows and rows[-1][0] + tf_seconds(timeframe) * 1000 > now_ms():
            rows = rows[:-1]
        return ohlcv_to_frame(rows) if rows else ohlcv_to_frame([])

    def price(self, symbol: str) -> float | None:
        return self.last_price.get(symbol)

    def status(self) -> dict[str, Any]:
        return {
            "exchange": self.settings.exchange_id,
            "mode": self.mode,
            "ready": self.ready.is_set(),
            "symbols": self.symbols,
            "timeframes": self.timeframes,
            "streams": self.stream_state,
            "prices": self.last_price,
            "last_tick_ms": self.last_tick_ms,
        }

    def _set_state(self, key: str, state: str, detail: str = "") -> None:
        self.stream_state[key] = {"state": state, "detail": detail[:200], "ts": now_ms()}

    # ---------------------------------------------------------------- ingest
    async def _warmup(self, symbol: str, timeframe: str) -> None:
        for attempt in range(5):
            try:
                rows = await self.rest.fetch_ohlcv(symbol, timeframe, limit=min(self.settings.candle_buffer_size, 1000))
                self.buffers[(symbol, timeframe)] = [list(map(float, r)) for r in rows]
                if rows:
                    self.last_price.setdefault(symbol, float(rows[-1][4]))
                    # Mark every already-closed candle as emitted so restart doesn't replay history.
                    step = tf_seconds(timeframe) * 1000
                    closed = [r for r in rows if r[0] + step <= now_ms()]
                    if closed:
                        self._closed_emitted[(symbol, timeframe)] = int(closed[-1][0])
                return
            except Exception as exc:
                log.warning("warmup %s %s failed (%s)", symbol, timeframe, exc)
                await asyncio.sleep(2 * (attempt + 1))

    async def ingest(self, symbol: str, timeframe: str, rows: list[list[float]]) -> None:
        """Merge new OHLCV rows into the buffer, emitting update / closed events."""
        key = (symbol, timeframe)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            buf = self.buffers.setdefault(key, [])
            step = tf_seconds(timeframe) * 1000
            for r in sorted(rows, key=lambda x: x[0]):
                row = [float(x) if x is not None else 0.0 for x in r[:6]]
                ts = int(row[0])
                if buf and ts == int(buf[-1][0]):
                    buf[-1] = row
                elif not buf or ts > int(buf[-1][0]):
                    if buf and ts - int(buf[-1][0]) > step:
                        await self._backfill(symbol, timeframe, int(buf[-1][0]) + step, ts)
                    buf.append(row)
                else:
                    # Late update for an older candle (e.g. REST overlap) -> replace in place.
                    for i in range(len(buf) - 1, -1, -1):
                        if int(buf[i][0]) == ts:
                            buf[i] = row
                            break
            excess = len(buf) - self.settings.candle_buffer_size
            if excess > 0:
                del buf[:excess]
            if buf:
                last = buf[-1]
                if timeframe == self.timeframes[0]:
                    self._update_price(symbol, last[4])
                await self.bus.publish(Topic.CANDLE_UPDATE, {"symbol": symbol, "timeframe": timeframe, "candle": last})
            await self._emit_closed(symbol, timeframe)

    async def _emit_closed(self, symbol: str, timeframe: str) -> None:
        buf = self.buffers.get((symbol, timeframe), [])
        step = tf_seconds(timeframe) * 1000
        t_now = now_ms()
        last_emitted = self._closed_emitted.get((symbol, timeframe), 0)
        for row in buf:
            ts = int(row[0])
            if ts <= last_emitted:
                continue
            # Closed once a newer candle exists, or 3s after its end (lets the final update arrive).
            is_closed = ts < int(buf[-1][0]) or ts + step + 3_000 <= t_now
            if not is_closed:
                break
            self._closed_emitted[(symbol, timeframe)] = ts
            await self.bus.publish(Topic.CANDLE_CLOSED, {"symbol": symbol, "timeframe": timeframe, "candle": row})

    async def _backfill(self, symbol: str, timeframe: str, since: int, until: int) -> None:
        try:
            rows = await self.rest.fetch_ohlcv(symbol, timeframe, since=since, limit=1000)
            buf = self.buffers.setdefault((symbol, timeframe), [])
            for r in rows:
                if since <= r[0] < until and (not buf or r[0] > buf[-1][0]):
                    buf.append([float(x) for x in r[:6]])
            log.info("backfilled %d candles for %s %s", len(rows), symbol, timeframe)
        except Exception as exc:
            log.warning("backfill %s %s failed: %s", symbol, timeframe, exc)

    def _update_price(self, symbol: str, price: float) -> None:
        self.last_price[symbol] = float(price)
        self.last_tick_ms[symbol] = now_ms()

    async def _tick(self, symbol: str, price: float | None) -> None:
        if price is None:
            return
        self._update_price(symbol, price)
        await self.bus.publish(Topic.TICK, {"symbol": symbol, "price": float(price), "ts": now_ms()})

    # ---------------------------------------------------------------- streams
    async def _watch_ohlcv_loop(self, symbol: str, timeframe: str) -> None:
        key = f"ohlcv:{symbol}:{timeframe}"
        delay = 1.0
        while self._running:
            try:
                rows = await self.exchange.watch_ohlcv(symbol, timeframe)
                if self.stream_state.get(key, {}).get("state") != "live":
                    self._set_state(key, "live")
                await self.ingest(symbol, timeframe, rows[-3:])
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_state(key, "reconnecting", str(exc))
                log.warning("%s stream error: %s (reconnect in %.0fs)", key, exc, delay)
                await asyncio.sleep(delay + random.uniform(0, 3))  # jitter avoids a reconnect stampede
                delay = min(delay * 2, 60)
                await self._rest_refresh(symbol, timeframe)

    async def _watch_ticker_loop(self, symbol: str) -> None:
        key = f"ticker:{symbol}"
        delay = 1.0
        while self._running:
            try:
                t = await self.exchange.watch_ticker(symbol)
                if self.stream_state.get(key, {}).get("state") != "live":
                    self._set_state(key, "live")
                await self._tick(symbol, t.get("last") or t.get("close"))
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_state(key, "reconnecting", str(exc))
                log.warning("%s stream error: %s (reconnect in %.0fs)", key, exc, delay)
                await asyncio.sleep(delay + random.uniform(0, 3))  # jitter avoids a reconnect stampede
                delay = min(delay * 2, 60)
                try:
                    t = await self.rest.fetch_ticker(symbol)
                    await self._tick(symbol, t.get("last"))
                except Exception:
                    pass

    async def _rest_refresh(self, symbol: str, timeframe: str) -> None:
        try:
            rows = await self.rest.fetch_ohlcv(symbol, timeframe, limit=5)
            await self.ingest(symbol, timeframe, rows)
        except Exception as exc:
            log.debug("rest refresh %s %s failed: %s", symbol, timeframe, exc)

    async def _rest_poll_loop(self) -> None:
        interval = self.settings.rest_poll_seconds
        while self._running:
            started = time.monotonic()
            for s in self.symbols:
                try:
                    t = await self.rest.fetch_ticker(s)
                    await self._tick(s, t.get("last"))
                    self._set_state(f"poll:{s}", "live")
                except Exception as exc:
                    self._set_state(f"poll:{s}", "error", str(exc))
            for s in self.symbols:
                for tf in self.timeframes:
                    await self._rest_refresh(s, tf)
            await asyncio.sleep(max(0.5, interval - (time.monotonic() - started)))

    async def _watchdog_loop(self) -> None:
        """Fetch overdue candles over REST so candle-close events are never missed."""
        grace_ms = 8_000
        while self._running:
            await asyncio.sleep(5)
            t_now = now_ms()
            for (s, tf), buf in list(self.buffers.items()):
                if not buf:
                    continue
                step = tf_seconds(tf) * 1000
                if int(buf[-1][0]) + step + grace_ms < t_now:
                    await self._rest_refresh(s, tf)
                else:
                    async with self._locks.setdefault((s, tf), asyncio.Lock()):
                        await self._emit_closed(s, tf)

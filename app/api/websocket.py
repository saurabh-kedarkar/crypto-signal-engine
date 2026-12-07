"""WebSocket hub: fan-out of live data to dashboard clients.

High-frequency data (ticks, forming candles, live trade PnL) is coalesced and
flushed every ``FLUSH_INTERVAL`` seconds; discrete events (signals, TP/SL hits)
are pushed immediately.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

from app.api.jsonutil import clean

log = logging.getLogger(__name__)
FLUSH_INTERVAL = 0.4


@dataclass
class Client:
    ws: WebSocket
    chart: tuple[str, str] | None = None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=500))


class ConnectionManager:
    def __init__(self) -> None:
        self.clients: dict[WebSocket, Client] = {}
        self._pending_prices: dict[str, float] = {}
        self._pending_candles: dict[tuple[str, str], list[float]] = {}
        self._flush_task: asyncio.Task | None = None
        self.trade_views_provider = None  # callable -> list[dict]

    def start(self) -> None:
        self._flush_task = asyncio.create_task(self._flush_loop(), name="ws-flush")

    async def stop(self) -> None:
        if self._flush_task:
            self._flush_task.cancel()
        for c in list(self.clients.values()):
            try:
                await c.ws.close()
            except Exception:
                pass

    async def connect(self, ws: WebSocket) -> Client:
        await ws.accept()
        client = Client(ws=ws)
        self.clients[ws] = client
        return client

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.pop(ws, None)

    async def sender(self, client: Client) -> None:
        """Per-client writer task so a slow client never blocks the others."""
        while True:
            msg = await client.queue.get()
            await client.ws.send_text(msg)

    def _enqueue(self, client: Client, text: str) -> None:
        try:
            client.queue.put_nowait(text)
        except asyncio.QueueFull:
            # Drop the oldest message to keep the stream current.
            try:
                client.queue.get_nowait()
                client.queue.put_nowait(text)
            except Exception:
                pass

    async def broadcast(self, msg: dict[str, Any]) -> None:
        text = json.dumps(clean(msg), default=_json_default)
        for c in list(self.clients.values()):
            self._enqueue(c, text)

    async def send(self, client: Client, msg: dict[str, Any]) -> None:
        self._enqueue(client, json.dumps(clean(msg), default=_json_default))

    # --------------------------------------------------- coalesced streams
    def queue_price(self, symbol: str, price: float) -> None:
        self._pending_prices[symbol] = price

    def queue_candle(self, symbol: str, timeframe: str, candle: list[float]) -> None:
        self._pending_candles[(symbol, timeframe)] = candle

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL)
            try:
                if not self.clients:
                    self._pending_prices.clear()
                    self._pending_candles.clear()
                    continue
                if self._pending_prices:
                    prices, self._pending_prices = self._pending_prices, {}
                    trades = self.trade_views_provider() if self.trade_views_provider else []
                    await self.broadcast({"type": "ticks", "prices": prices, "trades": trades})
                if self._pending_candles:
                    candles, self._pending_candles = self._pending_candles, {}
                    for (sym, tf), candle in candles.items():
                        text = json.dumps({"type": "candle", "symbol": sym, "timeframe": tf, "candle": candle})
                        for c in list(self.clients.values()):
                            if c.chart == (sym, tf):
                                self._enqueue(c, text)
            except Exception:
                log.exception("ws flush failed")


def _json_default(o: Any) -> Any:
    try:
        import numpy as np

        if isinstance(o, np.generic):
            return o.item()
    except Exception:  # pragma: no cover
        pass
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return str(o)

"""Tiny async publish/subscribe bus decoupling market data, engine and WebSocket layer."""
from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)
Handler = Callable[[dict[str, Any]], Awaitable[None]]


class Topic:
    TICK = "tick"  # {symbol, price, ts}
    CANDLE_UPDATE = "candle_update"  # {symbol, timeframe, candle}
    CANDLE_CLOSED = "candle_closed"  # {symbol, timeframe, candle}
    SIGNAL = "signal"  # {signal, live}
    TRADE_EVENT = "trade_event"  # {event, signal}
    TRADE_CLOSED = "trade_closed"  # {signal_id, ...}
    SCANNER = "scanner"  # {symbol, timeframe, ...}
    STATUS = "status"  # market data / validation status
    VALIDATION = "validation"


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Handler]] = defaultdict(list)

    def subscribe(self, topic: str, handler: Handler) -> None:
        self._handlers[topic].append(handler)

    async def publish(self, topic: str, payload: dict[str, Any]) -> None:
        for h in list(self._handlers.get(topic, ())):
            try:
                await h(payload)
            except Exception:  # one bad subscriber must not break the pipeline
                log.exception("handler %s failed for topic %s", getattr(h, "__qualname__", h), topic)

"""Live trade management: opens trades from signals and drives them on every tick."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings, tf_seconds
from app.core.events import EventBus, Topic
from app.core.risk import CostModel, position_size
from app.core.trade_logic import EventType, TradeEvent, TradeParams, TradeState
from app.db.repository import Repository
from app.strategies.base import SignalCandidate

log = logging.getLogger(__name__)
PERSIST_EVERY_S = 15.0


@dataclass
class LiveTrade:
    signal: dict[str, Any]
    trade_id: int
    state: TradeState
    last_persist: float = field(default_factory=time.monotonic)
    dirty: bool = False

    @property
    def signal_id(self) -> int:
        return int(self.signal["id"])

    @property
    def symbol(self) -> str:
        return self.signal["symbol"]

    @property
    def timeframe(self) -> str:
        return self.signal["timeframe"]

    def view(self) -> dict[str, Any]:
        s = self.signal
        return {
            "signal_id": self.signal_id,
            "trade_id": self.trade_id,
            "symbol": s["symbol"],
            "timeframe": s["timeframe"],
            "confidence_score": s["confidence_score"],
            "risk_reward": s["risk_reward"],
            "created_at": s.get("created_at"),
            **self.state.snapshot(),
        }


class TradeManager:
    def __init__(self, settings: Settings, repo: Repository, bus: EventBus, market) -> None:
        self.settings = settings
        self.repo = repo
        self.bus = bus
        self.market = market
        self.cost = CostModel(settings.taker_fee, settings.maker_fee, settings.slippage_bps)
        self.trades: dict[int, LiveTrade] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ setup
    def restore(self) -> int:
        """Reload open trades from the DB so a restart resumes management."""
        for sig, tr, state_json in self.repo.open_trades():
            try:
                st = TradeState.from_dict(state_json)
                self.trades[sig["id"]] = LiveTrade(signal=sig, trade_id=tr["id"], state=st)
            except Exception:
                log.exception("could not restore trade for signal %s", sig["id"])
        log.info("restored %d open trades", len(self.trades))
        return len(self.trades)

    def has_open(self, symbol: str, timeframe: str | None) -> bool:
        return any(t.symbol == symbol and (timeframe is None or t.timeframe == timeframe) for t in self.trades.values())

    def equity(self) -> float:
        base = self.settings.account_balance
        return base + self.repo.realized_pnl_total() if self.settings.compound_equity else base

    # ------------------------------------------------------------------- open
    async def open_from_candidate(self, cand: SignalCandidate) -> dict[str, Any] | None:
        async with self._lock:
            price = self.market.price(cand.symbol) if self.market else None
            ref = price if price else cand.entry_price
            fill = self.cost.market_fill(ref, cand.side, is_entry=True)
            s = cand.side.sign
            if (fill - cand.sl_price) * s <= 0 or (cand.tp1 - fill) * s <= 0:
                log.info("skip %s: price %.6g already beyond stop/TP1", cand.summary(), ref)
                return None
            ps = position_size(self.equity(), self.settings.risk_per_trade_pct, fill, cand.sl_price,
                               self.settings.max_leverage, self.cost)
            ts = int(time.time() * 1000)
            params = TradeParams(max_hold_seconds=self.settings.max_hold_bars * tf_seconds(cand.timeframe))
            state = TradeState(cand.side, fill, cand.sl_price, cand.targets, ps.quantity, ts, cand.atr,
                               ps.risk_usd, self.cost, params)
            events = [
                TradeEvent(EventType.SIGNAL_TRIGGERED, ts, cand.entry_price,
                           f"{cand.side.value} {cand.symbol} {cand.timeframe} signal (confidence {cand.confidence:.0f})",
                           {"confidence": cand.confidence, "risk_reward": cand.risk_reward}),
                TradeEvent(EventType.ENTRY_FILLED, ts, fill,
                           f"Entry filled @ {fill:.6g}, size {ps.quantity:.6g} (risk {ps.risk_usd:.2f} USD"
                           f"{', leverage-capped' if ps.capped else ''})",
                           {"qty": ps.quantity, "notional": ps.notional, "risk_usd": ps.risk_usd, "leverage": ps.leverage}),
            ]
            saved = await asyncio.to_thread(self.repo.create_signal_with_trade, cand, state, events)
            if saved is None:
                log.info("duplicate signal ignored: %s", cand.summary())
                return None
            sig, trade = saved
            lt = LiveTrade(signal=sig, trade_id=trade["id"], state=state)
            self.trades[sig["id"]] = lt
        log.info("NEW SIGNAL #%s %s", sig["id"], cand.summary())
        await self.bus.publish(Topic.SIGNAL, {"signal": sig, "live": lt.view()})
        await self.bus.publish(Topic.TRADE_EVENT, {"event": self._event_payload(lt, events[0]), "signal": sig})
        return sig

    # ------------------------------------------------------------------ ticks
    async def on_tick(self, payload: dict[str, Any]) -> None:
        symbol, price, ts = payload["symbol"], payload["price"], payload["ts"]
        for lt in [t for t in self.trades.values() if t.symbol == symbol]:
            events = lt.state.on_price(price, ts)
            await self._handle(lt, events)

    async def on_candle_closed(self, payload: dict[str, Any]) -> None:
        """Reconcile with the smallest timeframe's closed candle to catch wicks missed between ticks."""
        symbol, tf, c = payload["symbol"], payload["timeframe"], payload["candle"]
        if not self.market or tf != self.market.timeframes[0]:
            return
        for lt in [t for t in self.trades.values() if t.symbol == symbol]:
            if int(c[0]) < lt.state.entry_time:
                continue
            events = lt.state.on_bar(c[1], c[2], c[3], c[4], int(c[0]), tf_seconds(tf))
            await self._handle(lt, events)

    async def close_manual(self, signal_id: int) -> dict[str, Any] | None:
        lt = self.trades.get(signal_id)
        if lt is None:
            return None
        price = (self.market.price(lt.symbol) if self.market else None) or lt.state.last_price
        events = lt.state.close_market(price, int(time.time() * 1000), EventType.MANUAL_CLOSE)
        await self._handle(lt, events)
        return lt.view()

    async def _handle(self, lt: LiveTrade, events: list[TradeEvent]) -> None:
        if events:
            await asyncio.to_thread(self.repo.apply_trade_update, lt.signal_id, lt.trade_id, lt.state, events)
            lt.last_persist = time.monotonic()
            lt.dirty = False
            lt.signal["status"] = lt.state.status
            lt.signal["current_sl"] = lt.state.sl
            for ev in events:
                await self.bus.publish(Topic.TRADE_EVENT, {"event": self._event_payload(lt, ev), "signal": lt.signal})
            if not lt.state.is_open:
                self.trades.pop(lt.signal_id, None)
                await self.bus.publish(Topic.TRADE_CLOSED, {"signal_id": lt.signal_id, "live": lt.view()})
        else:
            lt.dirty = True
            if time.monotonic() - lt.last_persist > PERSIST_EVERY_S:
                lt.last_persist = time.monotonic()
                lt.dirty = False
                await asyncio.to_thread(self.repo.save_trade_state, lt.signal_id, lt.trade_id, lt.state)

    def _event_payload(self, lt: LiveTrade, ev: TradeEvent) -> dict[str, Any]:
        return {
            "type": ev.type,
            "ts": ev.ts,
            "price": ev.price,
            "message": ev.message,
            "data": ev.data,
            "signal_id": lt.signal_id,
            "symbol": lt.symbol,
            "timeframe": lt.timeframe,
            "side": lt.signal["side"],
            "entry_price": lt.state.entry_price,
            "sl": lt.state.sl,
            "targets": lt.state.targets,
            "confidence_score": lt.signal["confidence_score"],
        }

    def views(self) -> list[dict[str, Any]]:
        return [lt.view() for lt in sorted(self.trades.values(), key=lambda t: t.signal_id, reverse=True)]

    async def flush(self) -> None:
        for lt in list(self.trades.values()):
            if lt.dirty:
                await asyncio.to_thread(self.repo.save_trade_state, lt.signal_id, lt.trade_id, lt.state)
                lt.dirty = False

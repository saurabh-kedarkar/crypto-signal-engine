"""Trade lifecycle state machine shared by the live engine and the backtester.

A :class:`TradeState` receives prices (live ticks via :meth:`on_price`, or
historical bars via :meth:`on_bar`) and emits :class:`TradeEvent` objects for
every state change: TP hits with partial exits, stop moved to breakeven,
trailing stop moves, stop-loss / time exits.

Fill model
----------
* Entry: market order (taker fee, slippage applied by the caller).
* Take-profits: resting limit orders -> filled at the TP level (or better on a
  gap), maker fee, no slippage.
* Stop-loss: stop-market -> filled at the stop level (or the gapped price),
  taker fee plus adverse slippage.
* Bars are replayed with the classic OHLC path model: bullish bar
  O -> L -> H -> C, bearish bar O -> H -> L -> C, so a bar that touches both the
  stop and a target is resolved deterministically rather than optimistically.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from app.core.risk import CostModel, Side, fee, gross_pnl


class TradeStatus:
    ACTIVE = "ACTIVE"
    TP1_HIT = "TP1_HIT"
    TP2_HIT = "TP2_HIT"
    TP3_HIT = "TP3_HIT"
    SL_HIT = "SL_HIT"
    CLOSED = "CLOSED"

    OPEN = (ACTIVE, TP1_HIT, TP2_HIT)


class EventType:
    SIGNAL_TRIGGERED = "SIGNAL_TRIGGERED"
    ENTRY_FILLED = "ENTRY_FILLED"
    TP1_HIT = "TP1_HIT"
    TP2_HIT = "TP2_HIT"
    TP3_HIT = "TP3_HIT"
    SL_MOVED_BREAKEVEN = "SL_MOVED_BREAKEVEN"
    TRAILING_SL_MOVED = "TRAILING_SL_MOVED"
    SL_HIT = "SL_HIT"
    TIME_EXIT = "TIME_EXIT"
    MANUAL_CLOSE = "MANUAL_CLOSE"
    CLOSED = "CLOSED"


@dataclass
class TradeEvent:
    type: str
    ts: int  # epoch ms
    price: float
    message: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class TradeParams:
    tp_splits: tuple[float, float, float] = (0.4, 0.3, 0.3)
    breakeven_after_tp1: bool = True
    trailing_atr_mult: float = 2.0  # 0 disables ATR trailing after TP1
    lock_tp1_after_tp2: bool = True
    max_hold_seconds: int | None = None
    trail_event_step_atr: float = 0.25  # emit a trailing event every N*ATR of stop movement

    def __post_init__(self) -> None:
        splits = tuple(float(x) for x in self.tp_splits)
        if len(splits) != 3 or any(s < 0 for s in splits) or abs(sum(splits) - 1.0) > 1e-6:
            raise ValueError("tp_splits must be three non-negative fractions summing to 1")
        self.tp_splits = splits  # type: ignore[assignment]


@dataclass
class ExitFill:
    price: float
    qty: float
    reason: str
    ts: int
    fee: float


class TradeState:
    """Mutable lifecycle of one position."""

    def __init__(
        self,
        side: Side | str,
        entry_price: float,
        stop_loss: float,
        targets: tuple[float, float, float] | list[float],
        quantity: float,
        entry_time: int,
        atr: float,
        risk_usd: float | None = None,
        cost: CostModel | None = None,
        params: TradeParams | None = None,
    ) -> None:
        self.side = Side(side)
        self.entry_price = float(entry_price)
        self.initial_sl = float(stop_loss)
        self.sl = float(stop_loss)
        self.targets = [float(t) for t in targets]
        self.qty_initial = float(quantity)
        self.qty_open = float(quantity)
        self.entry_time = int(entry_time)
        self.atr = float(atr)
        self.cost = cost or CostModel()
        self.params = params or TradeParams()
        s = self.side.sign
        if (self.entry_price - self.sl) * s <= 0:
            raise ValueError("stop-loss must be on the losing side of entry")
        if any((t - self.entry_price) * s <= 0 for t in self.targets):
            raise ValueError("targets must be on the winning side of entry")
        if sorted(self.targets, reverse=s < 0) != self.targets:
            raise ValueError("targets must be ordered TP1 -> TP3")
        self.risk_usd = float(risk_usd) if risk_usd else abs(self.entry_price - self.sl) * self.qty_initial
        self.status = TradeStatus.ACTIVE
        self.tp_hits = 0
        self.sl_mode = "INITIAL"
        self.realized_gross = 0.0
        self.fees_paid = fee(self.entry_price * self.qty_initial, self.cost.taker_fee)
        self.exits: list[ExitFill] = []
        self.best_price = self.entry_price
        self.worst_price = self.entry_price
        self.last_price = self.entry_price
        self.last_ts = self.entry_time
        self.exit_time: int | None = None
        self.exit_reason: str | None = None
        self._last_trail_event_sl = self.sl

    # ------------------------------------------------------------------ props
    @property
    def is_open(self) -> bool:
        return self.qty_open > 1e-12 and self.exit_reason is None

    @property
    def realized_pnl(self) -> float:
        """Net realised PnL (after all fees paid so far)."""
        return self.realized_gross - self.fees_paid

    def unrealized_pnl(self, price: float | None = None) -> float:
        p = self.last_price if price is None else price
        return gross_pnl(self.side, self.entry_price, p, self.qty_open)

    def total_pnl(self, price: float | None = None) -> float:
        return self.realized_pnl + self.unrealized_pnl(price)

    @property
    def avg_exit_price(self) -> float | None:
        q = sum(e.qty for e in self.exits)
        if q <= 0:
            return None
        return sum(e.price * e.qty for e in self.exits) / q

    @property
    def mfe_usd(self) -> float:
        return max(0.0, (self.best_price - self.entry_price) * self.side.sign) * self.qty_initial

    @property
    def mae_usd(self) -> float:
        """Max adverse excursion as a non-positive USD number."""
        return -max(0.0, (self.entry_price - self.worst_price) * self.side.sign) * self.qty_initial

    @property
    def mfe_r(self) -> float:
        return self.mfe_usd / self.risk_usd if self.risk_usd else 0.0

    @property
    def mae_r(self) -> float:
        return self.mae_usd / self.risk_usd if self.risk_usd else 0.0

    @property
    def r_multiple(self) -> float:
        return self.realized_pnl / self.risk_usd if self.risk_usd else 0.0

    # --------------------------------------------------------------- updates
    def on_bar(self, o: float, h: float, low: float, c: float, ts: int, bar_seconds: int | None = None) -> list[TradeEvent]:
        """Replay one OHLC bar using the O->L->H->C / O->H->L->C path model."""
        events: list[TradeEvent] = []
        path = (o, low, h, c) if c >= o else (o, h, low, c)
        for k, p in enumerate(path):
            if not self.is_open:
                break
            events += self.on_price(p, ts, gap=(k == 0), check_time=False)
        if self.is_open:
            close_ts = ts + (bar_seconds or 0) * 1000
            events += self._check_time_exit(c, close_ts)
        return events

    def on_price(self, price: float, ts: int, gap: bool = False, check_time: bool = True) -> list[TradeEvent]:
        """Process one observed price. ``gap`` means no trading occurred between the
        previous price and this one (e.g. a bar open), so fills happen at ``price``."""
        if not self.is_open:
            return []
        price = float(price)
        s = self.side.sign
        events: list[TradeEvent] = []
        move = (price - self.last_price) * s
        self.last_ts = ts

        # Stop is evaluated first (price at or beyond the stop level).
        if (price - self.sl) * s <= 0:
            self.worst_price = price if (price - self.worst_price) * s < 0 else self.worst_price
            fill_level = price if gap else self.sl
            # Never fill better than the observed price on a gap through the stop.
            events += self._exit_stop(fill_level, ts)
            self.last_price = price
            return events

        if (price - self.best_price) * s > 0:
            self.best_price = price
        if (price - self.worst_price) * s < 0:
            self.worst_price = price

        if move >= 0:
            while self.tp_hits < 3 and self.is_open and (price - self.targets[self.tp_hits]) * s >= 0:
                level = self.targets[self.tp_hits]
                fill_price = price if gap and (price - level) * s > 0 else level
                events += self._hit_target(self.tp_hits, fill_price, ts)
            if self.is_open:
                events += self._update_trailing(ts)

        self.last_price = price
        if self.is_open and check_time:
            events += self._check_time_exit(price, ts)
        return events

    def close_market(self, price: float, ts: int, reason: str = EventType.MANUAL_CLOSE) -> list[TradeEvent]:
        if not self.is_open:
            return []
        fill_price = self.cost.market_fill(price, self.side, is_entry=False)
        qty = self.qty_open
        self._fill_exit(fill_price, qty, reason, ts, self.cost.taker_fee)
        self.last_price = price
        events = [
            TradeEvent(
                reason,
                ts,
                fill_price,
                f"Position closed at market ({reason.replace('_', ' ').lower()}) @ {fill_price:.6g}",
                {"qty": qty},
            )
        ]
        return events + self._finalize(reason, ts, fill_price)

    # -------------------------------------------------------------- internals
    def _check_time_exit(self, price: float, ts: int) -> list[TradeEvent]:
        mh = self.params.max_hold_seconds
        if mh and (ts - self.entry_time) >= mh * 1000:
            return self.close_market(price, ts, EventType.TIME_EXIT)
        return []

    def _fill_exit(self, price: float, qty: float, reason: str, ts: int, fee_rate: float) -> None:
        qty = min(qty, self.qty_open)
        f = fee(price * qty, fee_rate)
        self.realized_gross += gross_pnl(self.side, self.entry_price, price, qty)
        self.fees_paid += f
        self.qty_open -= qty
        if self.qty_open < 1e-12:
            self.qty_open = 0.0
        self.exits.append(ExitFill(price, qty, reason, ts, f))

    def _exit_stop(self, level: float, ts: int) -> list[TradeEvent]:
        fill_price = self.cost.market_fill(level, self.side, is_entry=False)
        qty = self.qty_open
        mode = self.sl_mode
        self._fill_exit(fill_price, qty, EventType.SL_HIT, ts, self.cost.taker_fee)
        label = {"INITIAL": "Stop-loss", "BREAKEVEN": "Breakeven stop", "TRAILING": "Trailing stop", "LOCKED_TP1": "Trailing stop"}[mode]
        events = [
            TradeEvent(
                EventType.SL_HIT,
                ts,
                fill_price,
                f"{label} hit @ {fill_price:.6g}",
                {"qty": qty, "sl_mode": mode, "stop_level": level},
            )
        ]
        reason = {"INITIAL": "SL_HIT", "BREAKEVEN": "BREAKEVEN_SL", "TRAILING": "TRAILING_SL", "LOCKED_TP1": "TRAILING_SL"}[mode]
        return events + self._finalize(reason, ts, fill_price)

    def _hit_target(self, idx: int, fill_price: float, ts: int) -> list[TradeEvent]:
        s = self.side.sign
        is_last = idx == 2
        qty = self.qty_open if is_last else min(self.qty_open, self.qty_initial * self.params.tp_splits[idx])
        events: list[TradeEvent] = []
        if qty > 0:
            self._fill_exit(fill_price, qty, f"TP{idx + 1}", ts, self.cost.maker_fee)
        self.tp_hits = idx + 1
        ev_type = (EventType.TP1_HIT, EventType.TP2_HIT, EventType.TP3_HIT)[idx]
        events.append(
            TradeEvent(ev_type, ts, fill_price, f"TP{idx + 1} hit @ {fill_price:.6g} (closed {qty:.6g})", {"qty": qty})
        )
        if self.qty_open <= 1e-12:
            return events + self._finalize(f"TP{idx + 1}", ts, fill_price)

        self.status = (TradeStatus.TP1_HIT, TradeStatus.TP2_HIT, TradeStatus.TP3_HIT)[idx]
        if idx == 0 and self.params.breakeven_after_tp1:
            be = self.entry_price * (1 + s * (2 * self.cost.taker_fee + self.cost.slippage))
            if (be - self.sl) * s > 0:
                self.sl = be
                self.sl_mode = "BREAKEVEN"
                self._last_trail_event_sl = be
                events.append(
                    TradeEvent(EventType.SL_MOVED_BREAKEVEN, ts, be, f"Stop moved to breakeven @ {be:.6g}", {"new_sl": be})
                )
        if idx == 1 and self.params.lock_tp1_after_tp2:
            lock = self.targets[0]
            if (lock - self.sl) * s > 0:
                self.sl = lock
                self.sl_mode = "LOCKED_TP1"
                self._last_trail_event_sl = lock
                events.append(
                    TradeEvent(EventType.TRAILING_SL_MOVED, ts, lock, f"Stop locked at TP1 @ {lock:.6g}", {"new_sl": lock})
                )
        return events

    def _update_trailing(self, ts: int) -> list[TradeEvent]:
        mult = self.params.trailing_atr_mult
        if self.tp_hits < 1 or mult <= 0 or self.atr <= 0:
            return []
        s = self.side.sign
        candidate = self.best_price - s * mult * self.atr
        if (candidate - self.sl) * s <= 0:
            return []
        self.sl = candidate
        self.sl_mode = "TRAILING"
        if abs(candidate - self._last_trail_event_sl) >= self.params.trail_event_step_atr * self.atr:
            self._last_trail_event_sl = candidate
            return [
                TradeEvent(EventType.TRAILING_SL_MOVED, ts, candidate, f"Trailing stop moved to {candidate:.6g}", {"new_sl": candidate})
            ]
        return []

    def _finalize(self, reason: str, ts: int, price: float) -> list[TradeEvent]:
        self.exit_time = ts
        self.exit_reason = reason
        if self.tp_hits == 3:
            self.status = TradeStatus.TP3_HIT
        elif reason == "SL_HIT" and self.tp_hits == 0:
            self.status = TradeStatus.SL_HIT
        else:
            self.status = TradeStatus.CLOSED
        return [
            TradeEvent(
                EventType.CLOSED,
                ts,
                price,
                f"Trade closed ({reason}); net PnL {self.realized_pnl:+.2f} USD ({self.r_multiple:+.2f}R)",
                {"exit_reason": reason, "realized_pnl": self.realized_pnl, "r_multiple": self.r_multiple},
            )
        ]

    # ---------------------------------------------------------- persistence
    def to_dict(self) -> dict[str, Any]:
        return {
            "side": self.side.value,
            "entry_price": self.entry_price,
            "initial_sl": self.initial_sl,
            "sl": self.sl,
            "targets": self.targets,
            "qty_initial": self.qty_initial,
            "qty_open": self.qty_open,
            "entry_time": self.entry_time,
            "atr": self.atr,
            "risk_usd": self.risk_usd,
            "cost": asdict(self.cost),
            "params": {**asdict(self.params), "tp_splits": list(self.params.tp_splits)},
            "status": self.status,
            "tp_hits": self.tp_hits,
            "sl_mode": self.sl_mode,
            "realized_gross": self.realized_gross,
            "fees_paid": self.fees_paid,
            "exits": [asdict(e) for e in self.exits],
            "best_price": self.best_price,
            "worst_price": self.worst_price,
            "last_price": self.last_price,
            "last_ts": self.last_ts,
            "exit_time": self.exit_time,
            "exit_reason": self.exit_reason,
            "last_trail_event_sl": self._last_trail_event_sl,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TradeState":
        params = dict(d["params"])
        params["tp_splits"] = tuple(params["tp_splits"])
        st = cls(
            side=d["side"],
            entry_price=d["entry_price"],
            stop_loss=d["initial_sl"],
            targets=d["targets"],
            quantity=d["qty_initial"],
            entry_time=d["entry_time"],
            atr=d["atr"],
            risk_usd=d["risk_usd"],
            cost=CostModel(**d["cost"]),
            params=TradeParams(**params),
        )
        st.sl = d["sl"]
        st.qty_open = d["qty_open"]
        st.status = d["status"]
        st.tp_hits = d["tp_hits"]
        st.sl_mode = d["sl_mode"]
        st.realized_gross = d["realized_gross"]
        st.fees_paid = d["fees_paid"]
        st.exits = [ExitFill(**e) for e in d["exits"]]
        st.best_price = d["best_price"]
        st.worst_price = d["worst_price"]
        st.last_price = d["last_price"]
        st.last_ts = d["last_ts"]
        st.exit_time = d["exit_time"]
        st.exit_reason = d["exit_reason"]
        st._last_trail_event_sl = d.get("last_trail_event_sl", st.sl)
        return st

    def snapshot(self, price: float | None = None) -> dict[str, Any]:
        """Live view used by the dashboard."""
        p = self.last_price if price is None else price
        upnl = self.unrealized_pnl(p) if self.is_open else 0.0
        open_notional = self.entry_price * self.qty_open
        return {
            "side": self.side.value,
            "status": self.status,
            "entry_price": self.entry_price,
            "current_price": p,
            "initial_sl": self.initial_sl,
            "sl": self.sl,
            "sl_mode": self.sl_mode,
            "targets": self.targets,
            "tp_hits": self.tp_hits,
            "qty_initial": self.qty_initial,
            "qty_open": self.qty_open,
            "unrealized_pnl": upnl,
            "unrealized_pnl_pct": (upnl / open_notional * 100.0) if open_notional else 0.0,
            "realized_pnl": self.realized_pnl,
            "total_pnl": self.realized_pnl + upnl,
            "total_r": (self.realized_pnl + upnl) / self.risk_usd if self.risk_usd else 0.0,
            "fees_paid": self.fees_paid,
            "risk_usd": self.risk_usd,
            "mfe_usd": self.mfe_usd,
            "mae_usd": self.mae_usd,
            "mfe_r": self.mfe_r,
            "mae_r": self.mae_r,
            "entry_time": self.entry_time,
            "is_open": self.is_open,
            "exit_reason": self.exit_reason,
        }

"""Data-access layer. All writes for one logical operation happen in one transaction."""
from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.backtest.metrics import ClosedTrade
from app.core.trade_logic import TradeEvent as LifecycleEvent
from app.core.trade_logic import TradeState, TradeStatus
from app.db.models import (
    BacktestRun,
    IndicatorSnapshot,
    Signal,
    StrategyConfig,
    Trade,
    TradeEvent,
    from_ms,
    utcnow,
)
from app.db.session import Database
from app.strategies.base import SignalCandidate


class Repository:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------- signals
    def has_open_trade(self, symbol: str, timeframe: str | None = None) -> bool:
        with self.db.session() as s:
            q = select(func.count(Signal.id)).where(Signal.symbol == symbol, Signal.status.in_(TradeStatus.OPEN))
            if timeframe:
                q = q.where(Signal.timeframe == timeframe)
            return (s.scalar(q) or 0) > 0

    def signal_exists(self, symbol: str, timeframe: str, strategy: str, candle_time: int) -> bool:
        with self.db.session() as s:
            q = select(Signal.id).where(
                Signal.symbol == symbol,
                Signal.timeframe == timeframe,
                Signal.strategy == strategy,
                Signal.candle_time == candle_time,
            )
            return s.scalar(q) is not None

    def create_signal_with_trade(
        self,
        cand: SignalCandidate,
        state: TradeState,
        events: Iterable[LifecycleEvent],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Persist signal + trade + snapshot + initial events atomically.

        Returns ``None`` if the (symbol, timeframe, strategy, candle) already exists.
        """
        try:
            with self.db.session() as s:
                sig = Signal(
                    symbol=cand.symbol,
                    timeframe=cand.timeframe,
                    strategy=cand.strategy,
                    side=cand.side.value,
                    candle_time=cand.candle_time,
                    entry_price=state.entry_price,
                    sl_price=cand.sl_price,
                    tp1=cand.tp1,
                    tp2=cand.tp2,
                    tp3=cand.tp3,
                    risk_reward=round(cand.risk_reward, 3),
                    confidence_score=round(cand.confidence, 2),
                    reasons_json=[r.as_dict() for r in cand.reasons],
                    status=state.status,
                    current_sl=state.sl,
                    atr=cand.atr,
                    position_size=state.qty_initial,
                    risk_usd=state.risk_usd,
                )
                s.add(sig)
                s.flush()
                trade = Trade(
                    signal_id=sig.id,
                    position_size=state.qty_initial,
                    entry_price=state.entry_price,
                    entry_time=from_ms(state.entry_time),
                    qty_open=state.qty_open,
                    current_sl=state.sl,
                    fees_usd=state.fees_paid,
                    state_json=state.to_dict(),
                )
                s.add(trade)
                s.flush()
                s.add(
                    IndicatorSnapshot(
                        signal_id=sig.id,
                        symbol=cand.symbol,
                        timeframe=cand.timeframe,
                        candle_time=cand.candle_time,
                        values_json=cand.indicators,
                    )
                )
                for ev in events:
                    s.add(self._event_row(sig.id, trade.id, ev))
                s.flush()
                return sig.as_dict(), trade.as_dict()
        except IntegrityError:
            return None

    @staticmethod
    def _event_row(signal_id: int, trade_id: int | None, ev: LifecycleEvent) -> TradeEvent:
        return TradeEvent(
            signal_id=signal_id,
            trade_id=trade_id,
            event_type=ev.type,
            price=ev.price,
            message=ev.message,
            data_json=ev.data,
            created_at=from_ms(ev.ts) or utcnow(),
        )

    def apply_trade_update(
        self, signal_id: int, trade_id: int, state: TradeState, events: Iterable[LifecycleEvent]
    ) -> list[dict[str, Any]]:
        """Write state + lifecycle events; returns the persisted events as dicts."""
        with self.db.session() as s:
            sig = s.get(Signal, signal_id)
            trade = s.get(Trade, trade_id)
            if sig is None or trade is None:
                return []
            rows = [self._event_row(signal_id, trade_id, ev) for ev in events]
            s.add_all(rows)
            self._sync_trade(sig, trade, state)
            s.flush()
            return [r.as_dict() for r in rows]

    @staticmethod
    def _sync_trade(sig: Signal, trade: Trade, st: TradeState) -> None:
        sig.status = st.status
        sig.current_sl = st.sl
        sig.max_tp_hit = st.tp_hits
        trade.qty_open = st.qty_open
        trade.current_sl = st.sl
        trade.sl_mode = st.sl_mode
        trade.fees_usd = st.fees_paid
        trade.realized_pnl_usd = st.realized_pnl
        notional = st.entry_price * st.qty_initial
        trade.realized_pnl_pct = st.realized_pnl / notional * 100.0 if notional else 0.0
        trade.r_multiple = st.r_multiple
        trade.max_favorable_excursion = st.mfe_usd
        trade.max_adverse_excursion = st.mae_usd
        trade.mfe_r = st.mfe_r
        trade.mae_r = st.mae_r
        trade.avg_exit_price = st.avg_exit_price
        trade.state_json = st.to_dict()
        if not st.is_open:
            trade.exit_time = from_ms(st.exit_time)
            trade.exit_reason = st.exit_reason
            sig.closed_at = from_ms(st.exit_time)

    def save_trade_state(self, signal_id: int, trade_id: int, state: TradeState) -> None:
        self.apply_trade_update(signal_id, trade_id, state, [])

    def open_trades(self) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
        """(signal, trade, state_json) for every open trade - used to resume after restart."""
        with self.db.session() as s:
            rows = s.execute(
                select(Signal, Trade).join(Trade, Trade.signal_id == Signal.id).where(Signal.status.in_(TradeStatus.OPEN))
            ).all()
            return [(sig.as_dict(), tr.as_dict(), tr.state_json) for sig, tr in rows]

    def list_signals(
        self,
        status: str | None = None,
        symbol: str | None = None,
        timeframe: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(Signal).options(selectinload(Signal.trade)).order_by(Signal.id.desc())
            if status == "OPEN":
                q = q.where(Signal.status.in_(TradeStatus.OPEN))
            elif status == "CLOSED_ALL":
                q = q.where(Signal.status.not_in(TradeStatus.OPEN))
            elif status:
                q = q.where(Signal.status == status)
            if symbol:
                q = q.where(Signal.symbol == symbol)
            if timeframe:
                q = q.where(Signal.timeframe == timeframe)
            out = []
            for sig in s.scalars(q.limit(limit).offset(offset)):
                d = sig.as_dict()
                d["trade"] = sig.trade.as_dict() if sig.trade else None
                out.append(d)
            return out

    def signal_detail(self, signal_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            sig = s.get(Signal, signal_id)
            if sig is None:
                return None
            d = sig.as_dict()
            d["trade"] = sig.trade.as_dict() if sig.trade else None
            d["events"] = [e.as_dict() for e in sig.events]
            d["indicators"] = sig.snapshot.values_json if sig.snapshot else {}
            return d

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(TradeEvent, Signal.symbol, Signal.timeframe, Signal.side).join(Signal).order_by(TradeEvent.id.desc()).limit(limit)
            return [{**e.as_dict(), "symbol": sym, "timeframe": tf, "side": side} for e, sym, tf, side in s.execute(q)]

    # ------------------------------------------------------------- history
    def trade_history(
        self,
        symbol: str | None = None,
        timeframe: str | None = None,
        side: str | None = None,
        status: str | None = None,
        search: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        closed_only: bool = True,
        limit: int = 500,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        with self.db.session() as s:
            q = select(Signal, Trade).join(Trade, Trade.signal_id == Signal.id)
            if closed_only:
                q = q.where(Trade.exit_time.is_not(None))
            if symbol:
                q = q.where(Signal.symbol == symbol)
            if timeframe:
                q = q.where(Signal.timeframe == timeframe)
            if side:
                q = q.where(Signal.side == side.upper())
            if status:
                q = q.where(Signal.status == status)
            if search:
                like = f"%{search}%"
                q = q.where(or_(Signal.symbol.ilike(like), Trade.exit_reason.ilike(like), Signal.status.ilike(like)))
            if start:
                q = q.where(Trade.entry_time >= start)
            if end:
                q = q.where(Trade.entry_time <= end)
            total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
            rows = s.execute(q.order_by(Trade.entry_time.desc()).limit(limit).offset(offset)).all()
            return [self._history_row(sig, tr) for sig, tr in rows], total

    @staticmethod
    def _history_row(sig: Signal, tr: Trade) -> dict[str, Any]:
        t = tr.as_dict()
        return {
            "signal_id": sig.id,
            "trade_id": tr.id,
            "symbol": sig.symbol,
            "timeframe": sig.timeframe,
            "side": sig.side,
            "status": sig.status,
            "confidence_score": sig.confidence_score,
            "risk_reward": sig.risk_reward,
            "sl_price": sig.sl_price,
            "tp1": sig.tp1,
            "tp2": sig.tp2,
            "tp3": sig.tp3,
            "max_tp_hit": sig.max_tp_hit,
            "risk_usd": sig.risk_usd,
            **{k: t[k] for k in (
                "position_size", "entry_price", "entry_time", "entry_ms", "exit_time", "exit_ms", "avg_exit_price",
                "realized_pnl_usd", "realized_pnl_pct", "r_multiple", "fees_usd", "max_favorable_excursion",
                "max_adverse_excursion", "mfe_r", "mae_r", "exit_reason",
            )},
        }

    def closed_trades(self, symbol: str | None = None, timeframe: str | None = None) -> list[ClosedTrade]:
        rows, _ = self.trade_history(symbol=symbol, timeframe=timeframe, limit=1_000_000)
        return [
            ClosedTrade(
                symbol=r["symbol"],
                timeframe=r["timeframe"],
                side=r["side"],
                entry_time=r["entry_ms"],
                exit_time=r["exit_ms"],
                entry_price=r["entry_price"],
                exit_price=r["avg_exit_price"] or r["entry_price"],
                quantity=r["position_size"],
                pnl_usd=r["realized_pnl_usd"],
                pnl_pct=r["realized_pnl_pct"],
                r_multiple=r["r_multiple"],
                fees_usd=r["fees_usd"],
                confidence=r["confidence_score"],
                exit_reason=r["exit_reason"] or "",
                mfe_usd=r["max_favorable_excursion"],
                mae_usd=r["max_adverse_excursion"],
                tp_hits=r["max_tp_hit"],
            )
            for r in rows
        ]

    def realized_pnl_total(self) -> float:
        with self.db.session() as s:
            return float(s.scalar(select(func.coalesce(func.sum(Trade.realized_pnl_usd), 0.0)).where(Trade.exit_time.is_not(None))) or 0.0)

    def trades_csv(self, **filters: Any) -> str:
        rows, _ = self.trade_history(limit=1_000_000, **filters)
        buf = io.StringIO()
        if rows:
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        return buf.getvalue()

    # -------------------------------------------------------- configs / runs
    def get_configs(self) -> list[dict[str, Any]]:
        with self.db.session() as s:
            return [c.as_dict() for c in s.scalars(select(StrategyConfig).order_by(StrategyConfig.symbol, StrategyConfig.timeframe))]

    def get_config(self, symbol: str, timeframe: str, strategy: str = "confluence_v1") -> dict[str, Any] | None:
        with self.db.session() as s:
            c = s.scalar(select(StrategyConfig).where(
                StrategyConfig.symbol == symbol, StrategyConfig.timeframe == timeframe, StrategyConfig.strategy == strategy))
            return c.as_dict() if c else None

    def upsert_config(self, symbol: str, timeframe: str, strategy: str, params: dict[str, Any], enabled: bool, reason: str,
                      in_sample: dict[str, Any], oos: dict[str, Any], full: dict[str, Any]) -> dict[str, Any]:
        with self.db.session() as s:
            c = s.scalar(select(StrategyConfig).where(
                StrategyConfig.symbol == symbol, StrategyConfig.timeframe == timeframe, StrategyConfig.strategy == strategy))
            if c is None:
                c = StrategyConfig(symbol=symbol, timeframe=timeframe, strategy=strategy)
                s.add(c)
            c.params_json = params
            c.enabled = enabled
            c.reason = reason
            c.in_sample_json = in_sample
            c.oos_json = oos
            c.full_json = full
            c.validated_at = utcnow()
            s.flush()
            return c.as_dict()

    def set_config_override(self, config_id: int, override: bool | None) -> dict[str, Any] | None:
        with self.db.session() as s:
            c = s.get(StrategyConfig, config_id)
            if c is None:
                return None
            c.manual_override = override
            s.flush()
            return c.as_dict()

    def save_backtest_run(self, result, strategy: str = "confluence_v1") -> int:
        with self.db.session() as s:
            run = BacktestRun(
                symbol=result.symbol,
                timeframe=result.timeframe,
                strategy=strategy,
                params_json=result.params,
                in_sample_json=result.in_sample,
                oos_json=result.out_of_sample,
                summary_json=result.full,
                report_json=result.full_report,
                grid_json=[{"params": g.params, "summary": g.summary, "score": g.score} for g in result.grid],
                enabled=result.enabled,
                reason=result.reason,
                start_time=result.start_time,
                end_time=result.end_time,
            )
            s.add(run)
            s.flush()
            return run.id

    def list_backtest_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as s:
            return [r.as_dict() for r in s.scalars(select(BacktestRun).order_by(BacktestRun.id.desc()).limit(limit))]

    def get_backtest_run(self, run_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            r = s.get(BacktestRun, run_id)
            return r.as_dict(full=True) if r else None

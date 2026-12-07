"""SQLAlchemy ORM models (SQLite by default, PostgreSQL-compatible)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(dt: datetime | None) -> str | None:
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def to_ms(dt: datetime | None) -> int | None:
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000) if dt else None


def from_ms(ms: int | None) -> datetime | None:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None) if ms is not None else None


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


class Signal(Base):
    __tablename__ = "signals"
    __table_args__ = (
        UniqueConstraint("symbol", "timeframe", "strategy", "candle_time", name="uq_signal_candle"),
        Index("ix_signals_status", "status"),
        Index("ix_signals_symbol_tf", "symbol", "timeframe"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    strategy: Mapped[str] = mapped_column(String(64), default="confluence_v1")
    side: Mapped[str] = mapped_column(String(5))
    candle_time: Mapped[int] = mapped_column(BigInteger)
    entry_price: Mapped[float] = mapped_column(Float)
    sl_price: Mapped[float] = mapped_column(Float)
    tp1: Mapped[float] = mapped_column(Float)
    tp2: Mapped[float] = mapped_column(Float)
    tp3: Mapped[float] = mapped_column(Float)
    risk_reward: Mapped[float] = mapped_column(Float)
    confidence_score: Mapped[float] = mapped_column(Float)
    reasons_json: Mapped[list[Any]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    current_sl: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_tp_hit: Mapped[int] = mapped_column(Integer, default=0)
    atr: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    trade: Mapped["Trade | None"] = relationship(back_populates="signal", uselist=False, cascade="all, delete-orphan")
    events: Mapped[list["TradeEvent"]] = relationship(
        back_populates="signal", cascade="all, delete-orphan", order_by="TradeEvent.id"
    )
    snapshot: Mapped["IndicatorSnapshot | None"] = relationship(
        back_populates="signal", uselist=False, cascade="all, delete-orphan"
    )

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "strategy": self.strategy,
            "side": self.side,
            "candle_time": self.candle_time,
            "entry_price": self.entry_price,
            "sl_price": self.sl_price,
            "tp1": self.tp1,
            "tp2": self.tp2,
            "tp3": self.tp3,
            "risk_reward": self.risk_reward,
            "confidence_score": self.confidence_score,
            "reasons": self.reasons_json,
            "status": self.status,
            "current_sl": self.current_sl,
            "max_tp_hit": self.max_tp_hit,
            "atr": self.atr,
            "position_size": self.position_size,
            "risk_usd": self.risk_usd,
            "created_at": iso(self.created_at),
            "created_ms": to_ms(self.created_at),
            "closed_at": iso(self.closed_at),
        }


class Trade(Base):
    __tablename__ = "trades"
    __table_args__ = (Index("ix_trades_exit_time", "exit_time"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey("signals.id", ondelete="CASCADE"), unique=True)
    position_size: Mapped[float] = mapped_column(Float)
    entry_price: Mapped[float] = mapped_column(Float)
    entry_time: Mapped[datetime] = mapped_column(DateTime)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    avg_exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    realized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_pct: Mapped[float] = mapped_column(Float, default=0.0)
    r_multiple: Mapped[float] = mapped_column(Float, default=0.0)
    fees_usd: Mapped[float] = mapped_column(Float, default=0.0)
    max_favorable_excursion: Mapped[float] = mapped_column(Float, default=0.0)
    max_adverse_excursion: Mapped[float] = mapped_column(Float, default=0.0)
    mfe_r: Mapped[float] = mapped_column(Float, default=0.0)
    mae_r: Mapped[float] = mapped_column(Float, default=0.0)
    exit_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    qty_open: Mapped[float] = mapped_column(Float, default=0.0)
    current_sl: Mapped[float | None] = mapped_column(Float, nullable=True)
    sl_mode: Mapped[str] = mapped_column(String(16), default="INITIAL")
    state_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    signal: Mapped[Signal] = relationship(back_populates="trade")

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "signal_id": self.signal_id,
            "position_size": self.position_size,
            "entry_price": self.entry_price,
            "entry_time": iso(self.entry_time),
            "entry_ms": to_ms(self.entry_time),
            "exit_time": iso(self.exit_time),
            "exit_ms": to_ms(self.exit_time),
            "avg_exit_price": self.avg_exit_price,
            "realized_pnl_usd": self.realized_pnl_usd,
            "realized_pnl_pct": self.realized_pnl_pct,
            "r_multiple": self.r_multiple,
            "fees_usd": self.fees_usd,
            "max_favorable_excursion": self.max_favorable_excursion,
            "max_adverse_excursion": self.max_adverse_excursion,
            "mfe_r": self.mfe_r,
            "mae_r": self.mae_r,
            "exit_reason": self.exit_reason,
            "qty_open": self.qty_open,
            "current_sl": self.current_sl,
            "sl_mode": self.sl_mode,
        }


class TradeEvent(Base):
    __tablename__ = "trade_events"
    __table_args__ = (Index("ix_events_signal", "signal_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey("signals.id", ondelete="CASCADE"))
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id", ondelete="CASCADE"), nullable=True)
    event_type: Mapped[str] = mapped_column(String(32))
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    message: Mapped[str] = mapped_column(Text, default="")
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    signal: Mapped[Signal] = relationship(back_populates="events")

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "signal_id": self.signal_id,
            "trade_id": self.trade_id,
            "event_type": self.event_type,
            "price": self.price,
            "message": self.message,
            "data": self.data_json,
            "created_at": iso(self.created_at),
            "created_ms": to_ms(self.created_at),
        }


class IndicatorSnapshot(Base):
    __tablename__ = "indicator_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey("signals.id", ondelete="CASCADE"), unique=True)
    symbol: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    candle_time: Mapped[int] = mapped_column(BigInteger)
    values_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    signal: Mapped[Signal] = relationship(back_populates="snapshot")


class StrategyConfig(Base):
    """Validated parameter set per (symbol, timeframe); only ``enabled`` rows signal live."""

    __tablename__ = "strategy_configs"
    __table_args__ = (UniqueConstraint("symbol", "timeframe", "strategy", name="uq_config"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    strategy: Mapped[str] = mapped_column(String(64), default="confluence_v1")
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    manual_override: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    in_sample_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    oos_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    full_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    validated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def is_live(self) -> bool:
        return self.manual_override if self.manual_override is not None else self.enabled

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "strategy": self.strategy,
            "params": self.params_json,
            "enabled": self.enabled,
            "manual_override": self.manual_override,
            "is_live": self.is_live,
            "reason": self.reason,
            "in_sample": self.in_sample_json,
            "out_of_sample": self.oos_json,
            "full": self.full_json,
            "validated_at": iso(self.validated_at),
        }


class BacktestRun(Base):
    __tablename__ = "backtest_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    strategy: Mapped[str] = mapped_column(String(64), default="confluence_v1")
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    in_sample_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    oos_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    report_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    grid_json: Mapped[list[Any]] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    start_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    end_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    def as_dict(self, full: bool = False) -> dict[str, Any]:
        d = {
            "id": self.id,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "strategy": self.strategy,
            "params": self.params_json,
            "in_sample": self.in_sample_json,
            "out_of_sample": self.oos_json,
            "full": self.summary_json,
            "enabled": self.enabled,
            "reason": self.reason,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "created_at": iso(self.created_at),
        }
        if full:
            d["report"] = self.report_json
            d["grid"] = self.grid_json
        return d

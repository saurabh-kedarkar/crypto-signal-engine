"""Strategy interface and the signal candidate data structure."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from app.core.risk import Side


@dataclass
class Reason:
    category: str  # TREND | MOMENTUM | VOLATILITY_VOLUME | RISK
    factor: str
    passed: bool
    points: float
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "factor": self.factor,
            "passed": self.passed,
            "points": round(self.points, 2),
            "detail": self.detail,
        }


@dataclass
class SignalCandidate:
    """A fully parameterised trade idea produced by a strategy on a closed candle."""

    symbol: str
    timeframe: str
    side: Side
    candle_time: int  # open time (ms) of the closed signal candle
    entry_price: float
    sl_price: float
    tp1: float
    tp2: float
    tp3: float
    atr: float
    risk_reward: float  # fee-aware R:R to TP3
    confidence: float
    reasons: list[Reason] = field(default_factory=list)
    indicators: dict[str, float] = field(default_factory=dict)
    strategy: str = "confluence_v1"

    @property
    def targets(self) -> tuple[float, float, float]:
        return (self.tp1, self.tp2, self.tp3)

    def summary(self) -> str:
        passed = [r.factor for r in self.reasons if r.passed and r.points > 0]
        return f"{self.side.value} {self.symbol} {self.timeframe} conf {self.confidence:.0f}: " + ", ".join(passed)


class Strategy(ABC):
    """A strategy turns OHLCV into a feature frame and reads signals out of it.

    ``prepare`` is fully vectorised so a backtest computes all features once;
    ``signal_at`` is a cheap per-bar lookup. Live trading calls the same two
    methods on its rolling candle buffer, which guarantees backtest/live parity.
    """

    name: str = "base"

    @abstractmethod
    def prepare(
        self,
        df: pd.DataFrame,
        htf_df: pd.DataFrame | None,
        timeframe: str,
        htf_timeframe: str | None,
    ) -> pd.DataFrame: ...

    @abstractmethod
    def signal_at(self, features: pd.DataFrame, i: int, symbol: str, timeframe: str) -> SignalCandidate | None: ...

    @property
    @abstractmethod
    def warmup_bars(self) -> int: ...

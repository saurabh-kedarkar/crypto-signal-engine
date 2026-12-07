"""Position sizing, fee/slippage and PnL math shared by live trading and backtests."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1


@dataclass(frozen=True)
class CostModel:
    """Exchange cost assumptions. Fees are fractions of notional (0.0005 = 0.05%)."""

    taker_fee: float = 0.0005
    maker_fee: float = 0.0002
    slippage_bps: float = 3.0

    @property
    def slippage(self) -> float:
        return self.slippage_bps / 10_000.0

    def market_fill(self, price: float, side: Side, is_entry: bool) -> float:
        """Price after adverse slippage for a market order.

        Buying (long entry / short exit) fills higher, selling fills lower.
        """
        buying = (side is Side.LONG) == is_entry
        return price * (1.0 + self.slippage) if buying else price * (1.0 - self.slippage)

    def round_trip_cost_fraction(self) -> float:
        """Worst-case cost of entering (taker) and exiting by stop (taker) incl. slippage."""
        return 2.0 * self.taker_fee + 2.0 * self.slippage


@dataclass(frozen=True)
class PositionSize:
    quantity: float
    notional: float
    risk_usd: float
    leverage: float
    capped: bool


def position_size(
    balance: float,
    risk_pct: float,
    entry: float,
    stop: float,
    max_leverage: float = 3.0,
    cost: CostModel | None = None,
) -> PositionSize:
    """Size a position so that hitting the stop loses ``risk_pct``% of ``balance``.

    The per-unit risk includes the expected round-trip cost so that the realised
    loss on a stop-out (fees + slippage) stays close to the configured risk.
    Notional is capped at ``balance * max_leverage``.
    """
    if balance <= 0 or entry <= 0:
        raise ValueError("balance and entry must be positive")
    per_unit = abs(entry - stop)
    if per_unit <= 0:
        raise ValueError("stop must differ from entry")
    if cost is not None:
        per_unit += entry * cost.round_trip_cost_fraction()
    risk_usd = balance * risk_pct / 100.0
    qty = risk_usd / per_unit
    max_notional = balance * max_leverage
    capped = qty * entry > max_notional
    if capped:
        qty = max_notional / entry
        risk_usd = qty * per_unit
    notional = qty * entry
    return PositionSize(quantity=qty, notional=notional, risk_usd=risk_usd, leverage=notional / balance, capped=capped)


def gross_pnl(side: Side, entry: float, exit_price: float, qty: float) -> float:
    return (exit_price - entry) * qty * side.sign


def fee(notional: float, rate: float) -> float:
    return abs(notional) * rate


def net_risk_reward(side: Side, entry: float, stop: float, target: float, cost: CostModel) -> float:
    """Fee/slippage-aware reward:risk to ``target`` (target exit is a maker limit order)."""
    risk = abs(entry - stop) + entry * (cost.taker_fee + cost.slippage) + stop * (cost.taker_fee + cost.slippage)
    reward = (target - entry) * side.sign - entry * (cost.taker_fee + cost.slippage) - target * cost.maker_fee
    if risk <= 0:
        return 0.0
    return reward / risk

"""Bar-by-bar backtester that reuses the live strategy and trade state machine.

Execution assumptions (deliberately conservative):
* A signal is evaluated on the *closed* bar ``i`` and filled at the open of bar
  ``i+1`` with taker fee + slippage. If that open has already gapped through the
  stop or TP1 the trade is skipped.
* Position size is recomputed from the actual fill and current equity.
* Exits follow :class:`app.core.trade_logic.TradeState` (maker TPs, taker stops
  with slippage, O-L-H-C / O-H-L-C intrabar path).
* One position per (symbol, timeframe) at a time - the same dedup rule as live.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from app.backtest.metrics import ClosedTrade, full_report
from app.config import tf_seconds
from app.core.risk import CostModel, Side, position_size
from app.core.trade_logic import TradeParams, TradeState
from app.strategies.base import Strategy


@dataclass
class BacktestConfig:
    initial_balance: float = 10_000.0
    risk_pct: float = 1.0
    max_leverage: float = 3.0
    compound: bool = True
    cost: CostModel = field(default_factory=CostModel)
    trade_params: TradeParams = field(default_factory=TradeParams)
    max_hold_bars: int = 96


@dataclass
class BacktestResult:
    symbol: str
    timeframe: str
    trades: list[ClosedTrade]
    report: dict[str, Any]
    bars: int
    start_time: int | None
    end_time: int | None

    @property
    def summary(self) -> dict[str, Any]:
        return self.report["summary"]


def run_backtest(
    df: pd.DataFrame,
    htf_df: pd.DataFrame | None,
    strategy: Strategy,
    symbol: str,
    timeframe: str,
    htf_timeframe: str | None,
    config: BacktestConfig | None = None,
    features: pd.DataFrame | None = None,
    start_index: int | None = None,
    end_index: int | None = None,
) -> BacktestResult:
    """Run one backtest. ``features`` may be passed in to reuse a prepared frame;
    ``start_index``/``end_index`` restrict trading to a slice (for in/out-of-sample)."""
    cfg = config or BacktestConfig()
    feats = features if features is not None else strategy.prepare(df, htf_df, timeframe, htf_timeframe)
    n = len(feats)
    bar_sec = tf_seconds(timeframe)
    tparams = TradeParams(
        tp_splits=cfg.trade_params.tp_splits,
        breakeven_after_tp1=cfg.trade_params.breakeven_after_tp1,
        trailing_atr_mult=cfg.trade_params.trailing_atr_mult,
        lock_tp1_after_tp2=cfg.trade_params.lock_tp1_after_tp2,
        max_hold_seconds=cfg.max_hold_bars * bar_sec if cfg.max_hold_bars else None,
    )
    times = feats["time"].to_numpy()
    opens = feats["open"].to_numpy()
    highs = feats["high"].to_numpy()
    lows = feats["low"].to_numpy()
    closes = feats["close"].to_numpy()
    long_sig = feats["long_signal"].to_numpy() if "long_signal" in feats else None
    short_sig = feats["short_signal"].to_numpy() if "short_signal" in feats else None

    lo = max(strategy.warmup_bars, start_index or 0)
    hi = min(n, end_index if end_index is not None else n)
    equity = cfg.initial_balance
    trades: list[ClosedTrade] = []
    open_trade: TradeState | None = None
    open_conf = 0.0

    for i in range(lo, hi):
        if open_trade is not None:
            open_trade.on_bar(opens[i], highs[i], lows[i], closes[i], int(times[i]), bar_sec)
            if not open_trade.is_open:
                ct = _to_closed(open_trade, symbol, timeframe, open_conf)
                trades.append(ct)
                equity += ct.pnl_usd
                open_trade = None

        if open_trade is not None or i + 1 >= hi:
            continue
        if long_sig is not None and not (long_sig[i] or short_sig[i]):  # fast path
            continue
        cand = strategy.signal_at(feats, i, symbol, timeframe)
        if cand is None:
            continue
        side = cand.side
        fill = cfg.cost.market_fill(opens[i + 1], side, is_entry=True)
        s = side.sign
        if (fill - cand.sl_price) * s <= 0 or (cand.tp1 - fill) * s <= 0:
            continue  # gapped through stop or first target
        bal = equity if cfg.compound else cfg.initial_balance
        if bal <= 0:
            break
        ps = position_size(bal, cfg.risk_pct, fill, cand.sl_price, cfg.max_leverage, cfg.cost)
        open_trade = TradeState(
            side=side,
            entry_price=fill,
            stop_loss=cand.sl_price,
            targets=cand.targets,
            quantity=ps.quantity,
            entry_time=int(times[i + 1]),
            atr=cand.atr,
            risk_usd=ps.risk_usd,
            cost=cfg.cost,
            params=tparams,
        )
        open_conf = cand.confidence

    if open_trade is not None and open_trade.is_open:
        last = min(hi, n) - 1
        open_trade.close_market(closes[last], int(times[last]) + bar_sec * 1000, "END_OF_DATA")
        trades.append(_to_closed(open_trade, symbol, timeframe, open_conf))

    report = full_report(trades, cfg.initial_balance)
    return BacktestResult(
        symbol=symbol,
        timeframe=timeframe,
        trades=trades,
        report=report,
        bars=max(0, hi - lo),
        start_time=int(times[lo]) if lo < n else None,
        end_time=int(times[hi - 1]) if hi - 1 < n and hi > lo else None,
    )


def _to_closed(st: TradeState, symbol: str, timeframe: str, confidence: float) -> ClosedTrade:
    notional = st.entry_price * st.qty_initial
    return ClosedTrade(
        symbol=symbol,
        timeframe=timeframe,
        side=st.side.value if isinstance(st.side, Side) else str(st.side),
        entry_time=st.entry_time,
        exit_time=st.exit_time or st.last_ts,
        entry_price=st.entry_price,
        exit_price=st.avg_exit_price or st.last_price,
        quantity=st.qty_initial,
        pnl_usd=st.realized_pnl,
        pnl_pct=st.realized_pnl / notional * 100.0 if notional else 0.0,
        r_multiple=st.r_multiple,
        fees_usd=st.fees_paid,
        confidence=confidence,
        exit_reason=st.exit_reason or "",
        mfe_usd=st.mfe_usd,
        mae_usd=st.mae_usd,
        tp_hits=st.tp_hits,
    )

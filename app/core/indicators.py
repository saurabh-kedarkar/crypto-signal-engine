"""Vectorised technical indicators (pandas / numpy).

Implemented in-house (Wilder smoothing where the canonical definition uses it)
so the live engine and the backtester compute *identical* values and so every
formula is unit-tested. All functions are causal: the value at bar ``i`` only
uses data from bars ``<= i``.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, length: int) -> pd.Series:
    """Exponential moving average (span-based, like TradingView's EMA)."""
    return series.ewm(span=length, adjust=False, min_periods=length).mean()


def sma(series: pd.Series, length: int) -> pd.Series:
    return series.rolling(length, min_periods=length).mean()


def _wilder(series: pd.Series, length: int) -> pd.Series:
    """Wilder's RMA smoothing (alpha = 1/length)."""
    return series.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()


def rsi(close: pd.Series, length: int = 14) -> pd.Series:
    """Relative Strength Index with Wilder smoothing; returns values in [0, 100]."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = _wilder(gain, length)
    avg_loss = _wilder(loss, length)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - 100.0 / (1.0 + rs)
    # No losses at all -> RSI 100; no gains and no losses -> 50.
    out = out.where(avg_loss != 0.0, np.where(avg_gain > 0, 100.0, 50.0))
    return out.where(avg_gain.notna())


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """MACD line, signal line and histogram."""
    macd_line = close.ewm(span=fast, adjust=False).mean() - close.ewm(span=slow, adjust=False).mean()
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    hist = macd_line - signal_line
    warm = slow + signal
    mask = np.arange(len(close)) < warm
    return pd.DataFrame(
        {
            "macd": macd_line.mask(mask),
            "macd_signal": signal_line.mask(mask),
            "macd_hist": hist.mask(mask),
        },
        index=close.index,
    )


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    tr.iloc[0] = high.iloc[0] - low.iloc[0]
    return tr


def atr(high: pd.Series, low: pd.Series, close: pd.Series, length: int = 14) -> pd.Series:
    """Average True Range (Wilder)."""
    return _wilder(true_range(high, low, close), length)


def adx(high: pd.Series, low: pd.Series, close: pd.Series, length: int = 14) -> pd.DataFrame:
    """Average Directional Index with +DI / -DI (Wilder)."""
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=high.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=high.index)
    tr_s = _wilder(true_range(high, low, close), length)
    plus_di = 100.0 * _wilder(plus_dm, length) / tr_s.replace(0.0, np.nan)
    minus_di = 100.0 * _wilder(minus_dm, length) / tr_s.replace(0.0, np.nan)
    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum
    adx_line = _wilder(dx.fillna(0.0), length).where(plus_di.notna())
    return pd.DataFrame({"adx": adx_line, "plus_di": plus_di, "minus_di": minus_di}, index=high.index)


def bollinger(close: pd.Series, length: int = 20, mult: float = 2.0) -> pd.DataFrame:
    """Bollinger Bands plus normalised bandwidth ((upper-lower)/mid)."""
    mid = sma(close, length)
    std = close.rolling(length, min_periods=length).std(ddof=0)
    upper = mid + mult * std
    lower = mid - mult * std
    bandwidth = (upper - lower) / mid
    return pd.DataFrame({"bb_mid": mid, "bb_upper": upper, "bb_lower": lower, "bb_width": bandwidth}, index=close.index)


def session_vwap(df: pd.DataFrame) -> pd.Series:
    """VWAP anchored at each UTC day (requires a DatetimeIndex or ``time`` column in ms)."""
    ts = _time_index(df)
    day = ts.normalize()
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    pv = (typical * df["volume"]).groupby(day.values).cumsum()
    vv = df["volume"].groupby(day.values).cumsum()
    return (pv / vv.replace(0.0, np.nan)).set_axis(df.index)


def rolling_vwap(df: pd.DataFrame, length: int = 50) -> pd.Series:
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    pv = (typical * df["volume"]).rolling(length, min_periods=length).sum()
    vv = df["volume"].rolling(length, min_periods=length).sum()
    return pv / vv.replace(0.0, np.nan)


def swing_low(low: pd.Series, lookback: int) -> pd.Series:
    """Lowest low of the last ``lookback`` bars (inclusive of current bar)."""
    return low.rolling(lookback, min_periods=lookback).min()


def swing_high(high: pd.Series, lookback: int) -> pd.Series:
    return high.rolling(lookback, min_periods=lookback).max()


def bullish_divergence(low: pd.Series, osc: pd.Series, window: int = 10) -> pd.Series:
    """Regular bullish divergence: price makes a lower low while the oscillator makes a higher low.

    Compares the most recent ``window`` bars against the ``window`` bars before them.
    """
    recent_price = low.rolling(window).min()
    prior_price = low.shift(window).rolling(window).min()
    recent_osc = osc.rolling(window).min()
    prior_osc = osc.shift(window).rolling(window).min()
    # The new low must be recent (in the last 3 bars) to be actionable.
    fresh = low.rolling(3).min() <= recent_price
    return ((recent_price < prior_price) & (recent_osc > prior_osc) & fresh).fillna(False)


def bearish_divergence(high: pd.Series, osc: pd.Series, window: int = 10) -> pd.Series:
    recent_price = high.rolling(window).max()
    prior_price = high.shift(window).rolling(window).max()
    recent_osc = osc.rolling(window).max()
    prior_osc = osc.shift(window).rolling(window).max()
    fresh = high.rolling(3).max() >= recent_price
    return ((recent_price > prior_price) & (recent_osc < prior_osc) & fresh).fillna(False)


def _time_index(df: pd.DataFrame) -> pd.DatetimeIndex:
    if isinstance(df.index, pd.DatetimeIndex):
        idx = df.index
    elif "time" in df.columns:
        idx = pd.DatetimeIndex(pd.to_datetime(df["time"], unit="ms", utc=True))
    else:  # pragma: no cover - defensive
        raise ValueError("DataFrame needs a DatetimeIndex or a 'time' column (ms)")
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    return idx


def ohlcv_to_frame(rows: list[list[float]]) -> pd.DataFrame:
    """Convert ccxt OHLCV rows ``[ts, o, h, l, c, v]`` into a typed DataFrame."""
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    df["time"] = df["time"].astype("int64")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = df[col].astype("float64")
    df = df.drop_duplicates("time", keep="last").sort_values("time").reset_index(drop=True)
    return df

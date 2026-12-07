import numpy as np
import pandas as pd
import pytest

from app.core import indicators as ind
from tests.conftest import make_ohlcv


def test_ema_matches_recursive_definition():
    s = pd.Series(np.arange(1, 31, dtype=float))
    out = ind.ema(s, 10)
    alpha = 2 / 11
    manual = [s.iloc[0]]
    for x in s.iloc[1:]:
        manual.append(alpha * x + (1 - alpha) * manual[-1])
    assert out.iloc[:9].isna().all()
    assert out.iloc[-1] == pytest.approx(manual[-1])


def test_rsi_bounds_and_extremes():
    up = pd.Series(np.arange(1, 60, dtype=float))
    assert ind.rsi(up, 14).iloc[-1] == pytest.approx(100.0)
    down = pd.Series(np.arange(60, 1, -1, dtype=float))
    assert ind.rsi(down, 14).iloc[-1] == pytest.approx(0.0)
    rng = np.random.default_rng(0)
    r = ind.rsi(pd.Series(100 + rng.normal(0, 1, 500).cumsum()), 14).dropna()
    assert ((r >= 0) & (r <= 100)).all()


def test_atr_constant_range():
    df = make_ohlcv([100.0] * 50, spread=0.01)
    a = ind.atr(df["high"], df["low"], df["close"], 14)
    assert a.iloc[-1] == pytest.approx(100 * 1.01 - 100 * 0.99, rel=1e-6)


def test_bollinger_symmetric():
    s = pd.Series(np.sin(np.linspace(0, 20, 200)) + 10)
    bb = ind.bollinger(s, 20, 2.0).dropna()
    assert np.allclose(bb["bb_upper"] - bb["bb_mid"], bb["bb_mid"] - bb["bb_lower"])


def test_adx_strong_trend_high():
    df = make_ohlcv(np.linspace(100, 200, 200))
    a = ind.adx(df["high"], df["low"], df["close"], 14)
    assert a["adx"].iloc[-1] > 40
    assert a["plus_di"].iloc[-1] > a["minus_di"].iloc[-1]


def test_indicators_are_causal(trending_df):
    """Appending future bars must not change past indicator values (no look-ahead)."""
    full = trending_df
    part = trending_df.iloc[:600].copy()
    for fn in (lambda d: ind.rsi(d["close"]), lambda d: ind.atr(d["high"], d["low"], d["close"]),
               lambda d: ind.macd(d["close"])["macd_hist"], lambda d: ind.session_vwap(d)):
        a = fn(part).iloc[:600].to_numpy()
        b = fn(full).iloc[:600].to_numpy()
        assert np.allclose(a, b, equal_nan=True)


def test_session_vwap_resets_daily():
    midnight = 1_700_006_400_000  # 2023-11-15 00:00 UTC
    df = make_ohlcv([100.0] * 192, start_ms=midnight, step_ms=900_000)  # 2 days of 15m
    df.loc[96:, ["open", "high", "low", "close"]] = 200.0
    v = ind.session_vwap(df)
    assert v.iloc[95] == pytest.approx(100.0)
    assert v.iloc[100] == pytest.approx(200.0)  # day 2 VWAP ignores day 1


def test_divergence_detection():
    low = pd.Series([10, 9, 8, 9, 10, 11, 10, 9, 8.5, 9, 10, 9, 8, 7.5, 7.8, 8, 9, 10, 9, 7.0], dtype=float)
    osc = pd.Series([50, 40, 30, 40, 50, 55, 50, 45, 40, 45, 50, 45, 40, 38, 39, 42, 45, 50, 46, 41], dtype=float)
    d = ind.bullish_divergence(low, osc, window=5)
    assert bool(d.iloc[-1])

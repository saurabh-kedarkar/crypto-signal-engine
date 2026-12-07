import numpy as np
import pandas as pd
import pytest

from app.backtest.engine import BacktestConfig, run_backtest
from app.core.risk import CostModel, Side
from app.strategies.confluence import ConfluenceParams, ConfluenceStrategy
from tests.conftest import make_ohlcv


def _htf_from(df: pd.DataFrame, factor: int = 16) -> pd.DataFrame:
    g = np.arange(len(df)) // factor
    out = df.groupby(g).agg(time=("time", "first"), open=("open", "first"), high=("high", "max"),
                            low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
    return out.reset_index(drop=True)


def test_htf_merge_has_no_lookahead():
    """An HTF (4h) candle may only be used after it has closed."""
    rng = np.random.default_rng(1)
    ltf = make_ohlcv(100 * np.exp(rng.normal(0, 0.003, 16 * 260).cumsum()))
    htf = _htf_from(ltf, 16)  # 16 x 15m = 4h, 260 HTF candles (enough for EMA200)
    f = ConfluenceStrategy().prepare(ltf, htf, "15m", "4h")
    # LTF bar 16*k + j closes at open + 15m. HTF candle k closes at its open + 4h,
    # which coincides with the close of LTF bar 16*k + 15.
    for k in (210, 230, 250):
        last_in_candle = 16 * k + 15
        mid_candle = 16 * k + 7
        assert f.loc[last_in_candle, "htf_close"] == pytest.approx(htf.loc[k, "close"])
        assert f.loc[mid_candle, "htf_close"] == pytest.approx(htf.loc[k - 1, "close"])


def test_signal_invariants(trending_df):
    """Every emitted signal must satisfy the gates and risk rules."""
    params = ConfluenceParams(min_confidence=40, vol_mult=1.1, adx_min=10, min_room_r=0.0)
    strat = ConfluenceStrategy(params=params)
    htf = _htf_from(trending_df, 16)
    f = strat.prepare(trending_df, htf, "15m", "4h")
    count = 0
    for i in range(strat.warmup_bars, len(f)):
        sig = strat.signal_at(f, i, "TEST/USDT", "15m")
        if sig is None:
            continue
        count += 1
        s = sig.side.sign
        assert (sig.entry_price - sig.sl_price) * s > 0
        assert (sig.tp1 - sig.entry_price) * s > 0
        assert (sig.tp2 - sig.tp1) * s > 0 and (sig.tp3 - sig.tp2) * s > 0
        assert sig.risk_reward >= params.min_rr
        assert params.min_confidence <= sig.confidence <= 100
        risk = abs(sig.entry_price - sig.sl_price)
        assert params.min_sl_atr * sig.atr - 1e-9 <= risk <= params.max_sl_atr * sig.atr + 1e-9
        cats = {r.category for r in sig.reasons if r.passed}
        assert {"TREND", "MOMENTUM", "VOLATILITY_VOLUME"} <= cats
        row = f.iloc[i]
        side = "long" if sig.side is Side.LONG else "short"
        assert row[f"{side}_htf"] and row["adx_ok"] and row[f"{side}_trigger"]
        assert sig.indicators["rsi"] is not None
    assert count > 0, "synthetic trend should produce at least one signal"


def test_no_long_signals_in_downtrend():
    closes = 100 * np.exp(np.linspace(0, -0.8, 900) + np.random.default_rng(3).normal(0, 0.003, 900).cumsum())
    df = make_ohlcv(closes)
    f = ConfluenceStrategy(ConfluenceParams(min_confidence=0)).prepare(df, _htf_from(df), "15m", "4h")
    assert not f["long_signal"].iloc[300:].any()


def test_side_toggles(trending_df):
    strat = ConfluenceStrategy(ConfluenceParams(allow_long=False, allow_short=False))
    f = strat.prepare(trending_df, _htf_from(trending_df), "15m", "4h")
    assert not f["long_signal"].any() and not f["short_signal"].any()


def test_params_roundtrip():
    p = ConfluenceParams(adx_min=25, tp_r=(1.5, 2.5, 4.0))
    q = ConfluenceParams.from_dict({**p.to_dict(), "unknown_key": 1})
    assert q == p


def test_backtest_consistency(trending_df):
    params = ConfluenceParams(min_confidence=40, vol_mult=1.1, adx_min=10, min_room_r=0.0)
    strat = ConfluenceStrategy(params=params, cost=CostModel())
    htf = _htf_from(trending_df)
    res = run_backtest(trending_df, htf, strat, "TEST/USDT", "15m", "4h", BacktestConfig(cost=CostModel()))
    s = res.summary
    assert s["trades"] == len(res.trades) > 0
    assert s["net_pnl"] == pytest.approx(sum(t.pnl_usd for t in res.trades), abs=0.05)
    # one position at a time, chronological
    for a, b in zip(res.trades, res.trades[1:]):
        assert b.entry_time >= a.exit_time
    # entries are at a bar open (next bar after the signal), never on the signal bar's close
    opens = dict(zip(trending_df["time"], trending_df["open"]))
    for t in res.trades:
        assert t.entry_time in opens
        assert t.fees_usd > 0
    assert res.report["equity_curve"][-1]["equity"] == pytest.approx(10_000 + s["net_pnl"], abs=0.05)

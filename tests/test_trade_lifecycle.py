import pytest

from app.core.risk import CostModel, Side
from app.core.trade_logic import EventType, TradeParams, TradeState, TradeStatus

ZERO = CostModel(0.0, 0.0, 0.0)


def long_trade(**kw) -> TradeState:
    base = dict(side=Side.LONG, entry_price=100.0, stop_loss=95.0, targets=(105.0, 110.0, 115.0), quantity=10.0,
                entry_time=0, atr=2.0, cost=ZERO, params=TradeParams(tp_splits=(0.4, 0.3, 0.3), trailing_atr_mult=0))
    base.update(kw)
    return TradeState(**base)


def types(evs):
    return [e.type for e in evs]


def test_stop_loss_full_loss():
    t = long_trade()
    evs = t.on_price(94.0, 1000)
    assert EventType.SL_HIT in types(evs) and EventType.CLOSED in types(evs)
    assert t.status == TradeStatus.SL_HIT
    assert t.realized_pnl == pytest.approx(-50.0)  # fills at the stop level, not the tick
    assert t.r_multiple == pytest.approx(-1.0)
    assert t.exit_reason == "SL_HIT"


def test_gap_through_stop_fills_at_gap_price():
    t = long_trade()
    t.on_price(90.0, 1000, gap=True)
    assert t.realized_pnl == pytest.approx(-100.0)


def test_tp1_moves_stop_to_breakeven_then_breakeven_exit():
    t = long_trade()
    evs = t.on_price(105.0, 1000)
    assert types(evs) == [EventType.TP1_HIT, EventType.SL_MOVED_BREAKEVEN]
    assert t.status == TradeStatus.TP1_HIT
    assert t.qty_open == pytest.approx(6.0)
    assert t.sl == pytest.approx(100.0)
    evs = t.on_price(99.0, 2000)
    assert EventType.SL_HIT in types(evs)
    assert t.status == TradeStatus.CLOSED
    assert t.exit_reason == "BREAKEVEN_SL"
    assert t.realized_pnl == pytest.approx(4 * 5.0)  # only TP1 profit


def test_all_targets_hit():
    t = long_trade()
    evs = t.on_price(116.0, 1000)
    assert types(evs)[:5] == [EventType.TP1_HIT, EventType.SL_MOVED_BREAKEVEN, EventType.TP2_HIT, EventType.TRAILING_SL_MOVED, EventType.TP3_HIT]
    assert t.status == TradeStatus.TP3_HIT
    assert not t.is_open
    assert t.realized_pnl == pytest.approx(4 * 5 + 3 * 10 + 3 * 15)
    assert t.avg_exit_price == pytest.approx((4 * 105 + 3 * 110 + 3 * 115) / 10)


def test_tp2_locks_stop_at_tp1():
    t = long_trade()
    t.on_price(111.0, 1000)
    assert t.tp_hits == 2 and t.sl == pytest.approx(105.0) and t.sl_mode == "LOCKED_TP1"
    t.on_price(104.0, 2000)
    assert t.exit_reason == "TRAILING_SL"
    assert t.realized_pnl == pytest.approx(4 * 5 + 3 * 10 + 3 * 5)


def test_atr_trailing_stop_after_tp1():
    t = long_trade(params=TradeParams(trailing_atr_mult=1.5, lock_tp1_after_tp2=False))
    t.on_price(105.0, 1000)  # TP1 -> BE
    t.on_price(108.0, 2000)  # trail = 108 - 3 = 105
    assert t.sl == pytest.approx(105.0) and t.sl_mode == "TRAILING"
    t.on_price(107.0, 3000)  # pullback doesn't loosen the stop
    assert t.sl == pytest.approx(105.0)


def test_short_trade_mirror():
    t = TradeState(Side.SHORT, 100.0, 105.0, (95.0, 90.0, 85.0), 10.0, 0, 2.0, cost=ZERO,
                   params=TradeParams(trailing_atr_mult=0))
    t.on_price(95.0, 1)
    assert t.tp_hits == 1 and t.sl == pytest.approx(100.0)
    t.on_price(101.0, 2)
    assert t.realized_pnl == pytest.approx(4 * 5.0)


def test_bar_path_model_bearish_bar_hits_stop_first():
    # bearish bar: O->H->L->C. High reaches TP1 first, then low hits the breakeven stop.
    t = long_trade()
    t.on_bar(100.0, 106.0, 94.0, 96.0, 1000)
    assert t.tp_hits == 1 and t.exit_reason == "BREAKEVEN_SL"
    # bullish bar: O->L->H->C. Low hits the stop before the high is seen.
    t2 = long_trade()
    t2.on_bar(100.0, 106.0, 94.0, 104.0, 1000)
    assert t2.tp_hits == 0 and t2.exit_reason == "SL_HIT"


def test_fees_and_slippage_reduce_pnl():
    cost = CostModel(taker_fee=0.001, maker_fee=0.0005, slippage_bps=10)
    t = long_trade(cost=cost)
    t.on_price(94.0, 1)
    stop_fill = 95.0 * (1 - 0.001)
    expected = (stop_fill - 100.0) * 10 - 100.0 * 10 * 0.001 - stop_fill * 10 * 0.001
    assert t.realized_pnl == pytest.approx(expected)
    assert t.fees_paid == pytest.approx(100.0 * 10 * 0.001 + stop_fill * 10 * 0.001)


def test_time_exit():
    t = long_trade(params=TradeParams(max_hold_seconds=60, trailing_atr_mult=0))
    assert t.on_price(101.0, 30_000) == []
    evs = t.on_price(101.0, 61_000)
    assert EventType.TIME_EXIT in types(evs) and not t.is_open
    assert t.exit_reason == EventType.TIME_EXIT


def test_mfe_mae_tracking():
    t = long_trade()
    t.on_price(97.0, 1)
    t.on_price(103.0, 2)
    assert t.mfe_usd == pytest.approx(30.0)
    assert t.mae_usd == pytest.approx(-30.0)
    assert t.mfe_r == pytest.approx(0.6)


def test_serialization_roundtrip():
    t = long_trade()
    t.on_price(105.0, 1)
    t2 = TradeState.from_dict(t.to_dict())
    assert t2.to_dict() == t.to_dict()
    t2.on_price(99.0, 2)
    assert t2.exit_reason == "BREAKEVEN_SL"


def test_invalid_levels_rejected():
    with pytest.raises(ValueError):
        long_trade(stop_loss=101.0)
    with pytest.raises(ValueError):
        long_trade(targets=(110.0, 105.0, 115.0))
    with pytest.raises(ValueError):
        TradeParams(tp_splits=(0.5, 0.5, 0.5))

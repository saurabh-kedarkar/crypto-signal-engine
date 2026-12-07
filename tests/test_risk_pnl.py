import pytest

from app.backtest.metrics import ClosedTrade, basic_stats, full_report, risk_ratios
from app.core.risk import CostModel, Side, gross_pnl, net_risk_reward, position_size


def test_position_size_risks_exact_percent():
    ps = position_size(10_000, 1.0, entry=100.0, stop=98.0, max_leverage=100)
    assert ps.risk_usd == pytest.approx(100.0)
    assert ps.quantity == pytest.approx(50.0)
    assert not ps.capped


def test_position_size_includes_costs():
    cost = CostModel(0.001, 0.0005, 10)
    ps = position_size(10_000, 1.0, entry=100.0, stop=98.0, max_leverage=100, cost=cost)
    per_unit = 2.0 + 100 * (2 * 0.001 + 2 * 0.001)
    assert ps.quantity == pytest.approx(100.0 / per_unit)


def test_position_size_leverage_cap():
    ps = position_size(1_000, 1.0, entry=100.0, stop=99.9, max_leverage=2)
    assert ps.capped
    assert ps.notional == pytest.approx(2_000)
    assert ps.risk_usd < 10.0


def test_position_size_validation():
    with pytest.raises(ValueError):
        position_size(1_000, 1.0, 100.0, 100.0)


def test_gross_pnl_sign():
    assert gross_pnl(Side.LONG, 100, 110, 2) == 20
    assert gross_pnl(Side.SHORT, 100, 110, 2) == -20


def test_market_fill_slippage_direction():
    c = CostModel(0, 0, 10)
    assert c.market_fill(100, Side.LONG, is_entry=True) == pytest.approx(100.1)
    assert c.market_fill(100, Side.LONG, is_entry=False) == pytest.approx(99.9)
    assert c.market_fill(100, Side.SHORT, is_entry=True) == pytest.approx(99.9)


def test_net_rr_lower_than_gross():
    c = CostModel(0.0005, 0.0002, 3)
    rr = net_risk_reward(Side.LONG, 100, 99, 103, c)
    assert 2.5 < rr < 3.0
    assert net_risk_reward(Side.LONG, 100, 99, 103, CostModel(0, 0, 0)) == pytest.approx(3.0)


def _t(pnl, r, entry, exit_, **kw):
    return ClosedTrade("BTC/USDT", "1h", kw.get("side", "LONG"), entry, exit_, 100, 101, 1, pnl, pnl, r, 1.0, kw.get("conf", 70))


def test_basic_stats():
    day = 86_400_000
    trades = [_t(200, 2, 0, day), _t(-100, -1, day, 2 * day), _t(150, 1.5, 2 * day, 3 * day), _t(-100, -1, 3 * day, 4 * day)]
    s = basic_stats(trades)
    assert s["trades"] == 4
    assert s["net_pnl"] == 150
    assert s["win_rate"] == 50
    assert s["profit_factor"] == pytest.approx(1.75)
    assert s["expectancy_r"] == pytest.approx(0.375)
    assert s["avg_win"] == 175 and s["avg_loss"] == -100
    assert s["avg_hold_hours"] == 24


def test_drawdown_and_ratios():
    day = 86_400_000
    trades = [_t(1000, 1, 0, day), _t(-1500, -1, day, 2 * day), _t(500, 1, 2 * day, 3 * day)]
    r = risk_ratios(trades, 10_000)
    assert r["max_drawdown_usd"] == -1500
    assert r["max_drawdown_pct"] == pytest.approx(-1500 / 11_000 * 100, abs=1e-3)
    assert r["sharpe"] is not None


def test_full_report_breakdowns():
    day = 86_400_000
    trades = [_t(100, 1, 0, day, side="LONG", conf=85), _t(-50, -0.5, day, 2 * day, side="SHORT", conf=62)]
    rep = full_report(trades, 10_000)
    assert {b["key"] for b in rep["by_side"]} == {"LONG", "SHORT"}
    assert {b["key"] for b in rep["by_confidence"]} == {"80-100", "60-69"}
    assert rep["equity_curve"][-1]["equity"] == 10_050
    assert len(rep["daily_pnl"]) == 2

from app.core.risk import CostModel, Side
from app.core.trade_logic import EventType, TradeEvent, TradeParams, TradeState
from app.strategies.base import Reason, SignalCandidate


def cand(candle_time=1_700_000_000_000, symbol="BTC/USDT", tf="15m") -> SignalCandidate:
    return SignalCandidate(
        symbol=symbol, timeframe=tf, side=Side.LONG, candle_time=candle_time, entry_price=100.0, sl_price=95.0,
        tp1=105.0, tp2=110.0, tp3=115.0, atr=2.0, risk_reward=2.8, confidence=72.0,
        reasons=[Reason("TREND", "HTF trend", True, 15, "ok")], indicators={"rsi": 48.2, "atr": 2.0},
    )


def state(ts=1_700_000_900_000) -> TradeState:
    return TradeState(Side.LONG, 100.0, 95.0, (105.0, 110.0, 115.0), 10.0, ts, 2.0, 50.0, CostModel(0, 0, 0),
                      TradeParams(trailing_atr_mult=0))


def open_one(repo, c=None):
    st = state()
    ev = [TradeEvent(EventType.SIGNAL_TRIGGERED, st.entry_time, 100.0, "signal")]
    saved = repo.create_signal_with_trade(c or cand(), st, ev)
    assert saved is not None
    sig, trade = saved
    return sig, trade, st


def test_signal_persisted_with_snapshot_and_events(repo):
    sig, trade, _ = open_one(repo)
    d = repo.signal_detail(sig["id"])
    assert d["status"] == "ACTIVE" and d["side"] == "LONG"
    assert d["reasons"][0]["factor"] == "HTF trend"
    assert d["indicators"]["rsi"] == 48.2
    assert [e["event_type"] for e in d["events"]] == ["SIGNAL_TRIGGERED"]
    assert d["trade"]["position_size"] == 10.0
    assert repo.has_open_trade("BTC/USDT", "15m")
    assert not repo.has_open_trade("ETH/USDT")


def test_duplicate_candle_rejected(repo):
    open_one(repo)
    assert repo.create_signal_with_trade(cand(), state(), []) is None
    assert len(repo.list_signals()) == 1


def test_lifecycle_updates_and_history(repo):
    sig, trade, st = open_one(repo)
    evs = st.on_price(105.0, st.entry_time + 60_000)
    repo.apply_trade_update(sig["id"], trade["id"], st, evs)
    assert repo.signal_detail(sig["id"])["status"] == "TP1_HIT"
    assert len(repo.open_trades()) == 1
    evs = st.on_price(99.0, st.entry_time + 120_000)
    repo.apply_trade_update(sig["id"], trade["id"], st, evs)
    d = repo.signal_detail(sig["id"])
    assert d["status"] == "CLOSED"
    assert d["trade"]["exit_reason"] == "BREAKEVEN_SL"
    assert d["trade"]["realized_pnl_usd"] == 20.0
    assert d["closed_at"] is not None
    assert [e["event_type"] for e in d["events"]] == ["SIGNAL_TRIGGERED", "TP1_HIT", "SL_MOVED_BREAKEVEN", "SL_HIT", "CLOSED"]
    assert repo.open_trades() == []
    rows, total = repo.trade_history()
    assert total == 1 and rows[0]["realized_pnl_usd"] == 20.0
    assert repo.realized_pnl_total() == 20.0
    closed = repo.closed_trades()
    assert closed[0].r_multiple == 20.0 / 50.0
    csv_text = repo.trades_csv()
    assert csv_text.splitlines()[0].startswith("signal_id,")
    assert len(csv_text.strip().splitlines()) == 2


def test_history_filters(repo):
    for i, sym in enumerate(["BTC/USDT", "ETH/USDT"]):
        sig, trade, st = open_one(repo, cand(candle_time=1_700_000_000_000 + i, symbol=sym))
        repo.apply_trade_update(sig["id"], trade["id"], st, st.on_price(90.0, st.entry_time + 1000))
    assert repo.trade_history(symbol="ETH/USDT")[1] == 1
    assert repo.trade_history(search="eth")[1] == 1
    assert repo.trade_history(side="SHORT")[1] == 0


def test_state_restore(repo):
    sig, trade, st = open_one(repo)
    st.on_price(105.0, st.entry_time + 1000)
    repo.save_trade_state(sig["id"], trade["id"], st)
    (_, _, state_json), = repo.open_trades()
    restored = TradeState.from_dict(state_json)
    assert restored.tp_hits == 1 and restored.sl == 100.0


def test_config_upsert_and_override(repo):
    c = repo.upsert_config("BTC/USDT", "1h", "confluence_v1", {"adx_min": 20}, False, "neg OOS", {}, {}, {})
    assert c["is_live"] is False
    c = repo.set_config_override(c["id"], True)
    assert c["is_live"] is True
    c2 = repo.upsert_config("BTC/USDT", "1h", "confluence_v1", {"adx_min": 25}, True, "ok", {}, {}, {})
    assert c2["id"] == c["id"] and c2["params"]["adx_min"] == 25
    assert len(repo.get_configs()) == 1

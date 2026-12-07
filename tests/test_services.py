"""Signal service dedup + trade manager behaviour with a fake market."""
import asyncio
import dataclasses

import pandas as pd
import pytest

from app.config import get_settings
from app.core.events import EventBus, Topic
from app.core.signal_service import SignalService
from app.core.trade_manager import TradeManager
from tests.test_db import cand


class FakeMarket:
    def __init__(self, price=100.0):
        self._price = price
        self.timeframes = ["15m", "4h"]

    def price(self, symbol):
        return self._price

    def candles(self, *a, **k):
        return pd.DataFrame()


def settings():
    return dataclasses.replace(get_settings(), symbols=["BTC/USDT"], timeframes=["15m"], require_validation=False,
                               taker_fee=0.0, maker_fee=0.0, slippage_bps=0.0, account_balance=10_000,
                               risk_per_trade_pct=1.0, compound_equity=False)


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_trade_manager_open_and_close_flow(repo):
    bus = EventBus()
    seen = []

    async def rec(p):
        seen.append(p["event"]["type"])

    bus.subscribe(Topic.TRADE_EVENT, rec)
    tm = TradeManager(settings(), repo, bus, FakeMarket(100.0))

    async def flow():
        sig = await tm.open_from_candidate(cand())
        assert sig is not None and sig["status"] == "ACTIVE"
        # same candle again -> duplicate, ignored
        assert await tm.open_from_candidate(cand()) is None
        await tm.on_tick({"symbol": "BTC/USDT", "price": 105.5, "ts": 1})
        await tm.on_tick({"symbol": "BTC/USDT", "price": 94.0, "ts": 2})
        return sig

    sig = run(flow())
    # TP1 -> breakeven, then the 2xATR trail tightens the stop to 105.5 - 4 = 101.5
    assert seen == ["SIGNAL_TRIGGERED", "TP1_HIT", "SL_MOVED_BREAKEVEN", "TRAILING_SL_MOVED", "SL_HIT", "CLOSED"]
    assert tm.trades == {}
    d = repo.signal_detail(sig["id"])
    assert d["status"] == "CLOSED" and d["trade"]["exit_reason"] == "TRAILING_SL"
    # risk sizing: 1% of 10k over a 5-point stop -> 20 units
    assert d["trade"]["position_size"] == pytest.approx(20.0)


def test_trade_manager_skips_when_price_beyond_stop(repo):
    tm = TradeManager(settings(), repo, EventBus(), FakeMarket(94.0))
    assert run(tm.open_from_candidate(cand())) is None
    assert repo.list_signals() == []


def test_restore_resumes_open_trades(repo):
    tm = TradeManager(settings(), repo, EventBus(), FakeMarket(100.0))
    run(tm.open_from_candidate(cand()))
    tm2 = TradeManager(settings(), repo, EventBus(), FakeMarket(100.0))
    assert tm2.restore() == 1
    assert tm2.has_open("BTC/USDT", "15m")


def test_signal_service_dedupes_same_candle(repo, monkeypatch):
    s = settings()
    tm = TradeManager(s, repo, EventBus(), FakeMarket(100.0))
    svc = SignalService(s, repo, EventBus(), FakeMarket(100.0), tm)
    calls = []
    monkeypatch.setattr(svc.market, "candles", lambda *a, **k: calls.append(1) or pd.DataFrame())
    payload = {"symbol": "BTC/USDT", "timeframe": "15m", "candle": [1_700_000_000_000, 1, 1, 1, 1, 1]}
    run(svc.on_candle_closed(payload))
    run(svc.on_candle_closed(payload))
    assert len(calls) == 2  # ltf + htf fetched once -> second call was deduplicated

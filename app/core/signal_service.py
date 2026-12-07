"""Turns closed candles into signals and keeps the validated strategy configs."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.backtest.data_loader import load_pair
from app.backtest.optimizer import default_bt_config, default_criteria, optimize_and_validate
from app.config import Settings
from app.core.events import EventBus, Topic
from app.core.risk import CostModel
from app.core.trade_manager import TradeManager
from app.db.repository import Repository
from app.strategies.confluence import ConfluenceParams, ConfluenceStrategy

log = logging.getLogger(__name__)


class SignalService:
    def __init__(self, settings: Settings, repo: Repository, bus: EventBus, market, trades: TradeManager) -> None:
        self.settings = settings
        self.repo = repo
        self.bus = bus
        self.market = market
        self.trades = trades
        self.cost = CostModel(settings.taker_fee, settings.maker_fee, settings.slippage_bps)
        self.strategies: dict[tuple[str, str], ConfluenceStrategy] = {}
        self.live_enabled: dict[tuple[str, str], bool] = {}
        self.scanner: dict[str, dict[str, Any]] = {}
        self._last_eval: dict[tuple[str, str], int] = {}
        self.reload_configs()

    def default_params(self) -> ConfluenceParams:
        p = ConfluenceParams()
        p.min_confidence = self.settings.min_confidence
        p.min_rr = self.settings.min_risk_reward
        return p

    def reload_configs(self) -> None:
        configs = {(c["symbol"], c["timeframe"]): c for c in self.repo.get_configs()}
        for sym in self.settings.symbols:
            for tf in self.settings.timeframes:
                cfg = configs.get((sym, tf))
                params = ConfluenceParams.from_dict(cfg["params"]) if cfg else self.default_params()
                # The global floor for R:R always applies, even to optimised params.
                params.min_rr = max(params.min_rr, self.settings.min_risk_reward)
                self.strategies[(sym, tf)] = ConfluenceStrategy(params=params, cost=self.cost)
                if self.settings.require_validation:
                    self.live_enabled[(sym, tf)] = bool(cfg and cfg["is_live"])
                else:
                    self.live_enabled[(sym, tf)] = cfg["is_live"] if cfg and cfg["manual_override"] is not None else True

    async def on_candle_closed(self, payload: dict[str, Any]) -> None:
        symbol, tf, candle = payload["symbol"], payload["timeframe"], payload["candle"]
        if tf not in self.settings.timeframes or symbol not in self.settings.symbols:
            return
        key = (symbol, tf)
        candle_time = int(candle[0])
        if self._last_eval.get(key) == candle_time:
            return  # already evaluated this candle
        self._last_eval[key] = candle_time
        strat = self.strategies.get(key)
        if strat is None:
            return
        df = self.market.candles(symbol, tf, closed_only=True)
        htf_tf = self.settings.htf_for(tf)
        htf = self.market.candles(symbol, htf_tf, closed_only=True)
        if df.empty or int(df["time"].iloc[-1]) != candle_time or len(df) < strat.warmup_bars + 2:
            self._scan(key, candle_time, None, None, note=f"insufficient data ({len(df)} bars)")
            return

        feats = await asyncio.to_thread(strat.prepare, df, htf, tf, htf_tf)
        i = len(feats) - 1
        cand = strat.signal_at(feats, i, symbol, tf)
        row = feats.iloc[i]
        enabled = self.live_enabled.get(key, False)
        note = ""
        if cand is not None:
            blocked_by_trade = self.trades.has_open(symbol, None if self.settings.one_trade_per_symbol else tf)
            if not enabled:
                note = f"{cand.side.value} setup ignored: config not validated for live signalling"
            elif blocked_by_trade:
                note = f"{cand.side.value} setup ignored: trade already open"
            else:
                sig = await self.trades.open_from_candidate(cand)
                note = f"signal #{sig['id']} {cand.side.value}" if sig else f"{cand.side.value} setup skipped (price moved / duplicate)"
        self._scan(key, candle_time, row, cand, note=note)
        await self.bus.publish(Topic.SCANNER, {"row": self.scanner[f"{symbol}|{tf}"]})

    def _scan(self, key: tuple[str, str], candle_time: int, row, cand, note: str = "") -> None:
        symbol, tf = key
        entry: dict[str, Any] = {
            "symbol": symbol,
            "timeframe": tf,
            "candle_time": candle_time,
            "evaluated_at": int(time.time() * 1000),
            "enabled": self.live_enabled.get(key, False),
            "note": note,
        }
        if row is not None:
            def g(col: str) -> float | None:
                v = row.get(col)
                return None if v is None or v != v else round(float(v), 4)

            entry.update(
                close=g("close"), rsi=g("rsi"), adx=g("adx"), atr_pct=g("atr_pct"), vol_ratio=g("vol_ratio"),
                long_conf=g("long_conf"), short_conf=g("short_conf"),
                trend="UP" if bool(row.get("long_htf")) else "DOWN" if bool(row.get("short_htf")) else "FLAT",
                setup=cand.side.value if cand else None,
            )
        self.scanner[f"{symbol}|{tf}"] = entry


class ValidationService:
    """Runs grid search + out-of-sample validation and stores the results."""

    def __init__(self, settings: Settings, repo: Repository, bus: EventBus, signals: SignalService) -> None:
        self.settings = settings
        self.repo = repo
        self.bus = bus
        self.signals = signals
        self.running = False
        self.progress: dict[str, Any] = {"done": 0, "total": 0, "current": None, "last_finished": None, "error": None}
        self._task: asyncio.Task | None = None

    def needs_validation(self) -> bool:
        configs = {(c["symbol"], c["timeframe"]): c for c in self.repo.get_configs()}
        for sym in self.settings.symbols:
            for tf in self.settings.timeframes:
                c = configs.get((sym, tf))
                if c is None or not c["validated_at"]:
                    return True
        return False

    def start(self, symbols: list[str] | None = None, timeframes: list[str] | None = None) -> bool:
        if self.running:
            return False
        self._task = asyncio.create_task(self.run(symbols, timeframes), name="validation")
        return True

    async def run(self, symbols: list[str] | None = None, timeframes: list[str] | None = None) -> list[dict[str, Any]]:
        from app.backtest.data_loader import make_exchange

        self.running = True
        pairs = [(s, tf) for s in (symbols or self.settings.symbols) for tf in (timeframes or self.settings.timeframes)]
        self.progress.update(done=0, total=len(pairs), current=None, error=None)
        await self._publish()
        ex = make_exchange(self.settings.exchange_id)
        results = []
        bt_cfg = default_bt_config(self.settings)
        crit = default_criteria(self.settings)
        try:
            for sym, tf in pairs:
                self.progress["current"] = f"{sym} {tf}"
                await self._publish()
                try:
                    htf_tf = self.settings.htf_for(tf)
                    ltf, htf = await load_pair(ex, sym, tf, htf_tf)
                    base = self.signals.default_params()
                    res = await asyncio.to_thread(optimize_and_validate, ltf, htf, sym, tf, htf_tf, bt_cfg, crit, None, base)
                    await asyncio.to_thread(self.repo.save_backtest_run, res)
                    await asyncio.to_thread(
                        self.repo.upsert_config, sym, tf, "confluence_v1", res.params, res.enabled, res.reason,
                        res.in_sample, res.out_of_sample, res.full,
                    )
                    results.append(res.as_dict())
                    log.info("validation %s %s -> %s (%s)", sym, tf, "ENABLED" if res.enabled else "disabled", res.reason)
                except Exception as exc:
                    log.exception("validation failed for %s %s", sym, tf)
                    self.progress["error"] = f"{sym} {tf}: {exc}"
                self.progress["done"] += 1
            self.signals.reload_configs()
        finally:
            await ex.close()
            self.running = False
            self.progress["current"] = None
            self.progress["last_finished"] = int(time.time() * 1000)
            await self._publish()
        return results

    async def periodic(self) -> None:
        interval = max(self.settings.revalidate_hours, 1.0) * 3600
        while True:
            await asyncio.sleep(interval)
            if not self.running:
                await self.run()

    async def _publish(self) -> None:
        await self.bus.publish(Topic.VALIDATION, {"running": self.running, **self.progress})

# Crypto Signal Engine

A real-time crypto trading **signal, analytics and live dashboard** system. It streams public market
data from Binance (or any ccxt exchange), generates multi-confluence LONG/SHORT signals with structure-based
stops and tiered targets, manages every signal as a paper trade (partial take-profits, breakeven, trailing
stop, MFE/MAE), stores everything in SQL, and pushes it all to a dark-mode dashboard over WebSockets with
browser notifications.

> **Not financial advice.** This is an analytics / paper-signal tool. It never places orders. Backtest
> results don't guarantee future performance. Use it for research, not as a reason to trade real money.

---

## Quick start

```powershell
python -m pip install -r requirements.txt
copy .env.example .env      # optional: edit symbols, risk, fees …
python main.py              # or: uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open **http://127.0.0.1:8000**. On first start the server

1. downloads history and warms up candle buffers for every pair × timeframe (+ the HTFs),
2. opens ccxt.pro WebSocket streams (klines + tickers) with automatic reconnects,
3. runs the **backtest validation gate** in the background (a few minutes; progress shows in the header
   and in *Strategy Validation*). Only pair/timeframes that pass go live.

Run the tests:

```powershell
python -m pytest
```

No API keys are required; only public market-data endpoints are used.

---

## Project layout

```
app/
  config.py              settings from .env (symbols, timeframes, risk, fees, validation thresholds)
  main.py                FastAPI app factory, lifespan, event wiring
  core/
    indicators.py        EMA, RSI, MACD, ATR, ADX/DI, Bollinger, VWAP, swings, divergences (vectorised, causal)
    risk.py              cost model (maker/taker/slippage), position sizing, PnL, fee-aware R:R
    trade_logic.py       TradeState: the trade lifecycle state machine (shared by live + backtest)
    market_data.py       ccxt.pro WebSocket streams, REST fallback, gap backfill, candle-close watchdog
    trade_manager.py     opens trades from signals, drives them on every tick, persists events
    signal_service.py    closed candle -> strategy -> dedup -> trade; ValidationService (grid search gate)
    events.py            async pub/sub bus
    net.py               aiohttp threaded-DNS fix for Windows
  strategies/
    base.py              Strategy interface, SignalCandidate, Reason
    confluence.py        the multi-confluence strategy
  backtest/
    engine.py            bar-by-bar backtester (next-bar-open fills, fees, slippage)
    metrics.py           win rate, PF, expectancy, drawdown, Sharpe/Sortino, breakdowns
    optimizer.py         grid search, in-sample selection, out-of-sample validation
    data_loader.py       paginated OHLCV download with CSV cache
    cli.py               python -m app.backtest.cli …
  db/
    models.py            signals, trades, trade_events, indicator_snapshots, strategy_configs, backtest_runs
    session.py           engine/session (SQLite WAL; PostgreSQL works via DATABASE_URL)
    repository.py        data access, history queries, CSV export
  api/
    routes.py            REST + /ws endpoints
    websocket.py         client hub with coalesced tick/candle streaming
  static/                index.html, js/app.js, js/sw.js (service worker), css, icon
tests/                   pytest suite (indicators, strategy, SL/TP lifecycle, PnL math, DB, services, API)
main.py                  python main.py
```

---

## How a signal is produced

Signals are evaluated **only on closed candles** of the signal timeframe. The higher-timeframe (HTF) trend
filter uses `5m→1h`, `15m→4h`, `1h→4h`, `4h→1d`, and an HTF candle is only used *after it has closed*
(no look-ahead; covered by a test).

All three confluence categories must pass their gate:

| Category (max pts) | Factors | Gate |
|---|---|---|
| **Trend (30)** | HTF close > EMA50 > EMA200 (15) · LTF EMA50/200 stack (5) · ADX strength scaled from `adx_min` to `adx_strong` (10) | HTF aligned **and** ADX ≥ min **and** +DI/−DI aligned |
| **Momentum (35)** | RSI pullback into the 45/55 zone then turning back (15) · MACD histogram shift / zero-cross in the last 3 bars (12) · RSI divergence (8) | RSI not overbought/oversold **and** ≥1 factor |
| **Volatility & volume (35)** | Volume spike ≥ `vol_mult`× avg (10–15) · close on the right side of session VWAP (8) · Bollinger expansion, bonus after a squeeze (6/10) · ATR% regime (2) | ATR% in range **and** ≥2 of volume / VWAP / Bollinger |

Then: a confirming trigger candle, a **structure stop** (beyond the 8-bar swing low/high plus a 0.3 ATR buffer,
widened to ≥0.8 ATR, rejected if >3.5 ATR), **room** to the nearest opposing swing level, a **fee-aware R:R to TP3 ≥
`MIN_RISK_REWARD`** (default 2.0), and **confidence ≥ threshold**. Every signal stores its 0–100 confidence, a
human-readable reason list and a full indicator snapshot.

**Targets:** TP1/TP2/TP3 at 1R/2R/3R by default (the optimiser may pick 1.5/2.5/4R), closing 40% / 30% / 30%.

**Trade management** (identical in backtest and live, `app/core/trade_logic.py`):
- TP1 → stop to breakeven (entry + round-trip costs), then an ATR trailing stop (2×ATR from the best price).
- TP2 → stop locked at TP1 at minimum.
- Time exit after `MAX_HOLD_BARS`.
- MFE/MAE tracked in USD and R.

**Position sizing:** `qty = equity × risk% / (|entry − stop| + round-trip costs)`, capped at `MAX_LEVERAGE × equity`.

**Dedup / anti-spam:** one evaluation per (symbol, timeframe, candle) in memory, a DB unique constraint on
(symbol, timeframe, strategy, candle_time), and no new signal while a trade is open on that symbol/timeframe
(or on the symbol at all with `ONE_TRADE_PER_SYMBOL=true`).

---

## Backtesting and the validation gate

The backtester replays bars through the same `TradeState`:
- Entry at the **next bar's open** + taker fee + slippage (skipped if that open already gapped past SL/TP1).
- TPs fill as maker limit orders; stops fill as taker stop-market orders with slippage, or at the gap price.
- Intrabar path model: bullish bar O→L→H→C, bearish bar O→H→L→C, so a bar touching both stop and target is
  resolved deterministically rather than optimistically.

`optimizer.py` runs a 16-combination grid (ADX min, confidence threshold, TP ladder, volume multiplier) on the
first 70% of history, picks the winner by `expectancy_R × √trades`, and re-tests it on the untouched last 30%.
A pair/timeframe is **enabled** only if:
- in-sample trades ≥ ~70% of `VALIDATION_MIN_TRADES`, PF ≥ `VALIDATION_MIN_PROFIT_FACTOR`, t-stat ≥ `VALIDATION_MIN_T_STAT`
- out-of-sample expectancy > 0 with ≥ 5 OOS trades
- full-sample expectancy > 0

Results land in `strategy_configs` and `backtest_runs` (and the *Strategy Validation* tab). Revalidation runs
every `REVALIDATE_HOURS`. You can force a configuration on or off from the UI; that's flagged as manual.

**Expect many configurations to be disabled.** After realistic costs, short-timeframe edges are thin.
The gate is there to say "no" honestly. Set `REQUIRE_VALIDATION=false` to signal on every pair with default
params, for forward-testing only.

CLI:

```powershell
python -m app.backtest.cli backtest --symbol BTC/USDT --timeframe 1h
python -m app.backtest.cli backtest --symbol ETH/USDT --timeframe 15m --params "{\"adx_min\": 25, \"tp_r\": [1.5, 2.5, 4]}"
python -m app.backtest.cli validate                       # all pairs, writes to the DB
python -m app.backtest.cli validate --symbols SOL/USDT --timeframes 1h,4h --no-save
```

Reports (JSON) and trade lists (CSV) are written to `data/backtests/`.

---

## Dashboard

- **Live**: candlestick chart (Lightweight Charts) with Entry / SL / TP1-3 price lines and signal markers; active
  trades panel with ticking price, unrealised PnL (USD/%/R), a progress bar from SL through TP1/TP2 to TP3, live
  MFE/MAE, stop mode (initial/breakeven/trailing), and manual close; signal feed with reason chips; market scanner
  showing every pair's latest confluence scores.
- **Performance**: net PnL, return, win rate, profit factor, expectancy (USD and R), max drawdown (USD and %), Sharpe,
  Sortino, average win/loss, hold time, fees; equity, drawdown, daily and monthly PnL charts; breakdowns by coin,
  timeframe, side, confidence bucket and exit reason.
- **Trade History**: searchable and filterable (coin, TF, side, date range), paginated, with CSV/JSON export.
- **Strategy Validation**: in-sample and out-of-sample stats per pair, live status, manual overrides, re-run button.
- **Signal detail**: click any signal for its reasons, indicator snapshot, lifecycle timeline and a position-size calculator.

### Notifications
- **Enable Notifications** in the header calls `Notification.requestPermission()`.
- Alerts go through a service worker (`registration.showNotification`), so they fire while the tab is in the
  background. The tab does need to stay open, since there's no push server.
- Events: new signal (symbol, side, entry, SL, TP1, confidence), TP1/TP2/TP3 hit, stop-loss hit, stop moved to
  breakeven, trailing stop moved, trade closed. Each has a per-event filter in the **History** drawer.
- An optional synthesized audio chime (different tones for good/bad events), a **Test** button that sends a
  notification through the server's real WebSocket path, and a notification history drawer (kept in localStorage).
- Notifications need a secure context. `http://localhost` / `127.0.0.1` count as secure. For remote access, serve over HTTPS.

---

## REST / WebSocket API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | market/stream state, settings, scanner, validation progress |
| GET | `/api/candles?symbol=&timeframe=` | buffered OHLCV |
| GET | `/api/signals?status=&symbol=&timeframe=` | signal list (`status=OPEN` / `CLOSED_ALL` / exact) |
| GET | `/api/signals/{id}` | signal + trade + events + indicator snapshot + live state |
| GET | `/api/trades/active` | live trade views |
| POST | `/api/trades/{signal_id}/close` | manual market close |
| GET | `/api/trades/history` | filterable closed trades (`symbol, timeframe, side, status, search, start, end, limit, offset`) |
| GET | `/api/analytics?symbol=&timeframe=` | full performance report |
| GET | `/api/export/trades.csv` · `trades.json` · `signals.json` | exports |
| GET | `/api/configs` · POST `/api/configs/{id}/override` | validated configs, manual override `{override: true/false/null}` |
| POST | `/api/backtest/validate` | re-run validation (optional `{symbols, timeframes}`) |
| GET | `/api/backtests` · `/api/backtests/{id}` | stored backtest runs (with grid + equity curve) |
| POST | `/api/notifications/test` | broadcast a test notification |
| WS | `/ws` | `snapshot`, `ticks` (prices + live trades, ~2.5/s), `candle` (subscribed chart), `signal`, `trade_event`, `trade_closed`, `scanner`, `status`, `validation`, `configs`. Client sends `{"action":"subscribe_chart","symbol","timeframe"}` / `{"action":"ping"}` |

The browser client reconnects with exponential backoff and re-syncs candles after a reconnect.
The server's exchange streams reconnect with backoff too, backfill gaps over REST, and a watchdog fetches
overdue candles so candle-close events aren't missed.

---

## Configuration notes

- **Exchange**: any ccxt id with OHLCV support (`EXCHANGE_ID=bybit`, `okx`, …). If Binance is geo-blocked for
  you, switch exchange. `MARKET_DATA_MODE=rest` polls instead of streaming.
- **PostgreSQL**: `pip install psycopg[binary]` and set `DATABASE_URL=postgresql+psycopg://user:pass@host/db`.
- **Restart safety**: open trades are rebuilt from their persisted state (`trades.state_json`) on startup.
- **Windows**: aiohttp's aiodns resolver often fails on Windows ("Could not contact DNS servers"); `app/core/net.py`
  switches it to the threaded OS resolver automatically.

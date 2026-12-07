"""REST + WebSocket endpoints."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response

from app.api.jsonutil import clean
from app.backtest.metrics import full_report
from app.config import BASE_DIR
from app.core.auth import (
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    is_authenticated,
    is_https_request,
    make_session_token,
    verify_credentials,
)

log = logging.getLogger(__name__)
router = APIRouter()
STATIC = BASE_DIR / "app" / "static"


def _ctx(request: Request):
    return request.app.state.ctx


def ok(data: Any) -> JSONResponse:
    return JSONResponse(clean(data))


def _parse_dt(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError as exc:
        raise HTTPException(400, f"invalid datetime: {v}") from exc


# ------------------------------------------------------------------ pages
@router.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@router.get("/sw.js", include_in_schema=False)
async def service_worker() -> FileResponse:
    # Served from the root so its scope covers the whole dashboard.
    return FileResponse(STATIC / "js" / "sw.js", media_type="application/javascript")


@router.post("/login", include_in_schema=False)
async def login(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(400, "invalid json") from exc
    username = str(body.get("username", ""))
    password = str(body.get("password", ""))
    if not verify_credentials(ctx.settings, username, password):
        raise HTTPException(401, "invalid credentials")
    resp = ok({"ok": True})
    if ctx.settings.auth_enabled:
        https = is_https_request(request)
        resp.set_cookie(
            key=SESSION_COOKIE,
            value=make_session_token(ctx.settings),
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="none" if https else "lax",
            secure=https,
            path="/",
        )
    return resp


@router.post("/logout", include_in_schema=False)
async def logout() -> JSONResponse:
    resp = ok({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


# ------------------------------------------------------------------ status
@router.get("/api/health")
async def health(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    return ok({"ok": True, "market_ready": bool(ctx.market and ctx.market.ready.is_set())})


@router.get("/api/status")
async def status(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    s = ctx.settings
    return ok({
        "market": ctx.market.status() if ctx.market else None,
        "validation": {"running": ctx.validator.running, **ctx.validator.progress},
        "settings": {
            "exchange": s.exchange_id,
            "symbols": s.symbols,
            "timeframes": s.timeframes,
            "account_balance": s.account_balance,
            "equity": ctx.trades.equity(),
            "risk_per_trade_pct": s.risk_per_trade_pct,
            "max_leverage": s.max_leverage,
            "taker_fee": s.taker_fee,
            "maker_fee": s.maker_fee,
            "slippage_bps": s.slippage_bps,
            "min_risk_reward": s.min_risk_reward,
            "min_confidence": s.min_confidence,
            "require_validation": s.require_validation,
            "htf_map": {tf: s.htf_for(tf) for tf in s.timeframes},
        },
        "scanner": list(ctx.signals.scanner.values()),
        "open_trades": len(ctx.trades.trades),
    })


# ------------------------------------------------------------------ market
@router.get("/api/candles")
async def candles(request: Request, symbol: str, timeframe: str, limit: int = Query(500, le=1000)) -> JSONResponse:
    ctx = _ctx(request)
    if not ctx.market:
        return ok([])
    rows = ctx.market.buffers.get((symbol, timeframe), [])[-limit:]
    return ok(rows)


# ------------------------------------------------------------------ signals
@router.get("/api/signals")
async def list_signals(request: Request, status: str | None = None, symbol: str | None = None,
                       timeframe: str | None = None, limit: int = Query(100, le=1000), offset: int = 0) -> JSONResponse:
    return ok(_ctx(request).repo.list_signals(status, symbol, timeframe, limit, offset))


@router.get("/api/signals/{signal_id}")
async def signal_detail(request: Request, signal_id: int) -> JSONResponse:
    ctx = _ctx(request)
    d = ctx.repo.signal_detail(signal_id)
    if d is None:
        raise HTTPException(404, "signal not found")
    live = ctx.trades.trades.get(signal_id)
    d["live"] = live.view() if live else None
    return ok(d)


@router.get("/api/events")
async def events(request: Request, limit: int = Query(100, le=1000)) -> JSONResponse:
    return ok(_ctx(request).repo.recent_events(limit))


# ------------------------------------------------------------------ trades
@router.get("/api/trades/active")
async def active_trades(request: Request) -> JSONResponse:
    return ok(_ctx(request).trades.views())


@router.post("/api/trades/{signal_id}/close")
async def close_trade(request: Request, signal_id: int) -> JSONResponse:
    v = await _ctx(request).trades.close_manual(signal_id)
    if v is None:
        raise HTTPException(404, "no open trade for this signal")
    return ok(v)


@router.get("/api/trades/history")
async def trade_history(request: Request, symbol: str | None = None, timeframe: str | None = None, side: str | None = None,
                        status: str | None = None, search: str | None = None, start: str | None = None,
                        end: str | None = None, limit: int = Query(200, le=5000), offset: int = 0) -> JSONResponse:
    rows, total = _ctx(request).repo.trade_history(symbol, timeframe, side, status, search, _parse_dt(start), _parse_dt(end),
                                                   limit=limit, offset=offset)
    return ok({"total": total, "rows": rows})


# ------------------------------------------------------------------ analytics
@router.get("/api/analytics")
async def analytics(request: Request, symbol: str | None = None, timeframe: str | None = None) -> JSONResponse:
    ctx = _ctx(request)
    trades = await asyncio.to_thread(ctx.repo.closed_trades, symbol, timeframe)
    report = await asyncio.to_thread(full_report, trades, ctx.settings.account_balance)
    return ok(report)


# ------------------------------------------------------------------ exports
@router.get("/api/export/trades.csv")
async def export_trades_csv(request: Request, symbol: str | None = None, timeframe: str | None = None,
                            side: str | None = None, search: str | None = None) -> Response:
    csv_text = _ctx(request).repo.trades_csv(symbol=symbol, timeframe=timeframe, side=side, search=search)
    fname = f"trades_{int(time.time())}.csv"
    return Response(csv_text, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.get("/api/export/trades.json")
async def export_trades_json(request: Request) -> Response:
    rows, _ = _ctx(request).repo.trade_history(limit=1_000_000)
    return Response(json.dumps(clean(rows), indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="trades.json"'})


@router.get("/api/export/signals.json")
async def export_signals_json(request: Request) -> Response:
    rows = _ctx(request).repo.list_signals(limit=1_000_000)
    return Response(json.dumps(clean(rows), indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="signals.json"'})


# ------------------------------------------------------------------ configs / backtests
@router.get("/api/configs")
async def configs(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    return ok({"configs": ctx.repo.get_configs(), "validation": {"running": ctx.validator.running, **ctx.validator.progress}})


@router.post("/api/configs/{config_id}/override")
async def config_override(request: Request, config_id: int) -> JSONResponse:
    """Body: {"override": true | false | null}. null returns control to the validator."""
    body = await request.json()
    ov = body.get("override")
    if ov not in (True, False, None):
        raise HTTPException(400, "override must be true, false or null")
    ctx = _ctx(request)
    c = ctx.repo.set_config_override(config_id, ov)
    if c is None:
        raise HTTPException(404, "config not found")
    ctx.signals.reload_configs()
    return ok(c)


@router.post("/api/backtest/validate")
async def run_validation(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        pass
    started = ctx.validator.start(body.get("symbols"), body.get("timeframes"))
    return ok({"started": started, "running": ctx.validator.running})


@router.get("/api/backtests")
async def backtests(request: Request, limit: int = Query(50, le=500)) -> JSONResponse:
    return ok(_ctx(request).repo.list_backtest_runs(limit))


@router.get("/api/backtests/{run_id}")
async def backtest_detail(request: Request, run_id: int) -> JSONResponse:
    r = _ctx(request).repo.get_backtest_run(run_id)
    if r is None:
        raise HTTPException(404, "backtest run not found")
    return ok(r)


# ------------------------------------------------------------------ notifications
@router.post("/api/notifications/test")
async def test_notification(request: Request) -> JSONResponse:
    """Push a synthetic event through the real WebSocket path to every dashboard."""
    ctx = _ctx(request)
    await ctx.ws.broadcast({
        "type": "trade_event",
        "test": True,
        "event": {"type": "TEST", "ts": int(time.time() * 1000), "price": None, "symbol": "TEST",
                  "message": "Test notification from the server - notifications are working."},
    })
    return ok({"sent": len(ctx.ws.clients)})


# ------------------------------------------------------------------ websocket
@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    ctx = ws.app.state.ctx
    if not is_authenticated(ctx.settings, ws):
        await ws.close(code=1008)
        return
    client = await ctx.ws.connect(ws)
    sender = asyncio.create_task(ctx.ws.sender(client))
    try:
        await ctx.ws.send(client, {
            "type": "snapshot",
            "server_time": int(time.time() * 1000),
            "market": ctx.market.status() if ctx.market else None,
            "trades": ctx.trades.views(),
            "signals": ctx.repo.list_signals(limit=50),
            "scanner": list(ctx.signals.scanner.values()),
            "validation": {"running": ctx.validator.running, **ctx.validator.progress},
            "configs": ctx.repo.get_configs(),
        })
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            action = msg.get("action")
            if action == "subscribe_chart":
                client.chart = (msg["symbol"], msg["timeframe"])
            elif action == "ping":
                await ctx.ws.send(client, {"type": "pong", "ts": int(time.time() * 1000)})
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("websocket error")
    finally:
        sender.cancel()
        ctx.ws.disconnect(ws)

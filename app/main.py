"""FastAPI application factory and runtime wiring."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.api.websocket import ConnectionManager
from app.config import BASE_DIR, Settings, get_settings
from app.core.auth import LOGIN_HTML, is_authenticated
from app.core.events import EventBus, Topic
from app.core.market_data import MarketDataService
from app.core.signal_service import SignalService, ValidationService
from app.core.trade_manager import TradeManager
from app.db.repository import Repository
from app.db.session import Database

log = logging.getLogger("app")


@dataclass
class AppContext:
    settings: Settings
    db: Database
    repo: Repository
    bus: EventBus
    ws: ConnectionManager
    market: MarketDataService | None
    trades: TradeManager
    signals: SignalService
    validator: ValidationService
    tasks: list[asyncio.Task] = field(default_factory=list)


def build_context(settings: Settings, with_market: bool = True) -> AppContext:
    db = Database(settings.database_url)
    db.create_all()
    repo = Repository(db)
    bus = EventBus()
    ws = ConnectionManager()
    market = MarketDataService(settings, bus) if with_market else None
    trades = TradeManager(settings, repo, bus, market)
    signals = SignalService(settings, repo, bus, market, trades)
    validator = ValidationService(settings, repo, bus, signals)
    ctx = AppContext(settings, db, repo, bus, ws, market, trades, signals, validator)
    _wire(ctx)
    return ctx


def _wire(ctx: AppContext) -> None:
    bus, ws = ctx.bus, ctx.ws
    ws.trade_views_provider = ctx.trades.views

    async def on_tick(p: dict[str, Any]) -> None:
        await ctx.trades.on_tick(p)
        ws.queue_price(p["symbol"], p["price"])

    async def on_candle_update(p: dict[str, Any]) -> None:
        ws.queue_candle(p["symbol"], p["timeframe"], p["candle"])

    async def on_candle_closed(p: dict[str, Any]) -> None:
        await ctx.trades.on_candle_closed(p)
        await ctx.signals.on_candle_closed(p)

    async def on_signal(p: dict[str, Any]) -> None:
        await ws.broadcast({"type": "signal", **p})

    async def on_trade_event(p: dict[str, Any]) -> None:
        await ws.broadcast({"type": "trade_event", **p})

    async def on_trade_closed(p: dict[str, Any]) -> None:
        await ws.broadcast({"type": "trade_closed", **p})

    async def on_scanner(p: dict[str, Any]) -> None:
        await ws.broadcast({"type": "scanner", **p})

    async def on_status(p: dict[str, Any]) -> None:
        await ws.broadcast({"type": "status", **p})

    async def on_validation(p: dict[str, Any]) -> None:
        await ws.broadcast({"type": "validation", **p})
        if not p.get("running"):
            await ws.broadcast({"type": "configs", "configs": ctx.repo.get_configs()})

    bus.subscribe(Topic.TICK, on_tick)
    bus.subscribe(Topic.CANDLE_UPDATE, on_candle_update)
    bus.subscribe(Topic.CANDLE_CLOSED, on_candle_closed)
    bus.subscribe(Topic.SIGNAL, on_signal)
    bus.subscribe(Topic.TRADE_EVENT, on_trade_event)
    bus.subscribe(Topic.TRADE_CLOSED, on_trade_closed)
    bus.subscribe(Topic.SCANNER, on_scanner)
    bus.subscribe(Topic.STATUS, on_status)
    bus.subscribe(Topic.VALIDATION, on_validation)


def create_app(settings: Settings | None = None, start_services: bool = True) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ctx = build_context(settings, with_market=start_services)
        app.state.ctx = ctx
        ctx.trades.restore()
        ctx.ws.start()
        if start_services and ctx.market:
            await ctx.market.start()
            if settings.auto_validate_on_startup and ctx.validator.needs_validation():
                ctx.validator.start()
            ctx.tasks.append(asyncio.create_task(ctx.validator.periodic(), name="revalidate"))
        log.info("dashboard: http://%s:%s", settings.host, settings.port)
        try:
            yield
        finally:
            for t in ctx.tasks:
                t.cancel()
            await ctx.trades.flush()
            await ctx.ws.stop()
            if ctx.market:
                await ctx.market.stop()
            ctx.db.engine.dispose()

    app = FastAPI(title="Crypto Signal Engine", version="1.0.0", lifespan=lifespan)

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        if settings.auth_enabled and request.url.path not in {"/api/health", "/login", "/logout"}:
            if not is_authenticated(settings, request):
                if request.url.path == "/":
                    return HTMLResponse(LOGIN_HTML, status_code=200)
                return JSONResponse(
                    {"detail": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Crypto Signal Engine"'},
                )
        return await call_next(request)

    app.include_router(router)
    app.mount("/static", StaticFiles(directory=BASE_DIR / "app" / "static"), name="static")
    return app


app = create_app()  # uvicorn app.main:app

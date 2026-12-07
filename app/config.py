"""Application settings loaded from environment variables / `.env`.

All runtime knobs live here so that the strategy, backtester and live engine
share one source of truth. Values are parsed once at import time via
:func:`get_settings` (cached).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# Signal timeframe -> higher timeframe used for the trend filter.
HTF_MAP: dict[str, str] = {
    "1m": "15m",
    "5m": "1h",
    "15m": "4h",
    "30m": "4h",
    "1h": "4h",
    "2h": "1d",
    "4h": "1d",
    "1d": "1w",
}

TIMEFRAME_SECONDS: dict[str, int] = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "12h": 43200,
    "1d": 86400,
    "1w": 604800,
}


def tf_seconds(timeframe: str) -> int:
    """Duration of a timeframe in seconds."""
    try:
        return TIMEFRAME_SECONDS[timeframe]
    except KeyError as exc:  # pragma: no cover - defensive
        raise ValueError(f"Unsupported timeframe: {timeframe}") from exc


def _env_list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.getenv(name, default).split(",") if x.strip()]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw not in (None, "") else default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    # --- server ---
    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8000))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    auth_username: str = field(default_factory=lambda: os.getenv("AUTH_USERNAME", ""))
    auth_password: str = field(default_factory=lambda: os.getenv("AUTH_PASSWORD", ""))

    # --- market data ---
    exchange_id: str = field(default_factory=lambda: os.getenv("EXCHANGE_ID", "binance"))
    market_data_mode: str = field(default_factory=lambda: os.getenv("MARKET_DATA_MODE", "websocket"))  # websocket | rest
    rest_poll_seconds: float = field(default_factory=lambda: _env_float("REST_POLL_SECONDS", 5.0))
    symbols: list[str] = field(default_factory=lambda: _env_list("SYMBOLS", "BTC/USDT,ETH/USDT,SOL/USDT"))
    timeframes: list[str] = field(default_factory=lambda: _env_list("TIMEFRAMES", "5m,15m,1h,4h"))
    candle_buffer_size: int = field(default_factory=lambda: _env_int("CANDLE_BUFFER_SIZE", 600))

    # --- database ---
    database_url: str = field(
        default_factory=lambda: os.getenv("DATABASE_URL", f"sqlite:///{(BASE_DIR / 'data' / 'signals.db').as_posix()}")
    )

    # --- account / risk ---
    account_balance: float = field(default_factory=lambda: _env_float("ACCOUNT_BALANCE", 10_000.0))
    risk_per_trade_pct: float = field(default_factory=lambda: _env_float("RISK_PER_TRADE_PCT", 1.0))
    max_leverage: float = field(default_factory=lambda: _env_float("MAX_LEVERAGE", 3.0))
    compound_equity: bool = field(default_factory=lambda: _env_bool("COMPOUND_EQUITY", True))

    # --- costs (fractions, e.g. 0.0005 = 0.05%) ---
    taker_fee: float = field(default_factory=lambda: _env_float("TAKER_FEE", 0.0005))
    maker_fee: float = field(default_factory=lambda: _env_float("MAKER_FEE", 0.0002))
    slippage_bps: float = field(default_factory=lambda: _env_float("SLIPPAGE_BPS", 3.0))

    # --- signal policy ---
    min_risk_reward: float = field(default_factory=lambda: _env_float("MIN_RISK_REWARD", 2.0))
    min_confidence: float = field(default_factory=lambda: _env_float("MIN_CONFIDENCE", 55.0))
    one_trade_per_symbol: bool = field(default_factory=lambda: _env_bool("ONE_TRADE_PER_SYMBOL", False))
    max_hold_bars: int = field(default_factory=lambda: _env_int("MAX_HOLD_BARS", 96))

    # --- validation gate ---
    require_validation: bool = field(default_factory=lambda: _env_bool("REQUIRE_VALIDATION", True))
    auto_validate_on_startup: bool = field(default_factory=lambda: _env_bool("AUTO_VALIDATE_ON_STARTUP", True))
    validation_min_trades: int = field(default_factory=lambda: _env_int("VALIDATION_MIN_TRADES", 20))
    validation_min_profit_factor: float = field(default_factory=lambda: _env_float("VALIDATION_MIN_PROFIT_FACTOR", 1.1))
    validation_min_t_stat: float = field(default_factory=lambda: _env_float("VALIDATION_MIN_T_STAT", 1.0))
    validation_oos_fraction: float = field(default_factory=lambda: _env_float("VALIDATION_OOS_FRACTION", 0.3))
    revalidate_hours: float = field(default_factory=lambda: _env_float("REVALIDATE_HOURS", 24.0))

    @property
    def auth_enabled(self) -> bool:
        return bool(self.auth_username and self.auth_password)

    @property
    def htf_map(self) -> dict[str, str]:
        return HTF_MAP

    def htf_for(self, timeframe: str) -> str:
        return HTF_MAP.get(timeframe, "1d")

    @property
    def all_timeframes(self) -> list[str]:
        """Signal timeframes plus every HTF they need, ordered by duration."""
        tfs = set(self.timeframes) | {self.htf_for(tf) for tf in self.timeframes}
        return sorted(tfs, key=tf_seconds)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

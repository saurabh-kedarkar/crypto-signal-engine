"""Grid search with in-sample selection and out-of-sample validation.

For each (symbol, timeframe):
1. Split history chronologically into in-sample (IS) and out-of-sample (OOS).
2. Run every parameter combination on IS only and rank by a t-stat-like score
   (``expectancy_R * sqrt(trades)``) so a lucky handful of trades can't win.
3. Re-run the IS winner on the untouched OOS segment.
4. Enable the configuration for live signalling only if it clears every gate:
   enough IS trades, IS profit factor and t-stat above thresholds, positive OOS
   expectancy with a minimum OOS sample, and positive full-sample expectancy.
"""
from __future__ import annotations

import itertools
import logging
import math
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from app.backtest.engine import BacktestConfig, BacktestResult, run_backtest
from app.core.risk import CostModel
from app.strategies.confluence import ConfluenceParams, ConfluenceStrategy

log = logging.getLogger(__name__)

DEFAULT_GRID: dict[str, list[Any]] = {
    "adx_min": [18.0, 23.0],
    "min_confidence": [55.0, 65.0],
    "tp_r": [(1.0, 2.0, 3.0), (1.5, 2.5, 4.0)],
    "vol_mult": [1.3, 1.6],
}


@dataclass
class ValidationCriteria:
    min_trades: int = 20
    min_profit_factor: float = 1.1
    min_t_stat: float = 1.0
    oos_fraction: float = 0.3
    min_oos_trades: int = 5


@dataclass
class GridRow:
    params: dict[str, Any]
    summary: dict[str, Any]
    score: float


@dataclass
class ValidationResult:
    symbol: str
    timeframe: str
    params: dict[str, Any]
    enabled: bool
    reason: str
    in_sample: dict[str, Any]
    out_of_sample: dict[str, Any]
    full: dict[str, Any]
    grid: list[GridRow] = field(default_factory=list)
    full_report: dict[str, Any] = field(default_factory=dict)
    start_time: int | None = None
    end_time: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "params": self.params,
            "enabled": self.enabled,
            "reason": self.reason,
            "in_sample": self.in_sample,
            "out_of_sample": self.out_of_sample,
            "full": self.full,
            "grid": [{"params": g.params, "summary": g.summary, "score": g.score} for g in self.grid],
        }


def expand_grid(grid: dict[str, list[Any]], base: ConfluenceParams | None = None) -> list[ConfluenceParams]:
    base_d = (base or ConfluenceParams()).to_dict()
    keys = list(grid)
    out = []
    for combo in itertools.product(*(grid[k] for k in keys)):
        d = dict(base_d)
        d.update(dict(zip(keys, combo)))
        out.append(ConfluenceParams.from_dict(d))
    return out


def _score(summary: dict[str, Any]) -> float:
    n = summary["trades"]
    if n == 0:
        return -math.inf
    return float(summary["expectancy_r"]) * math.sqrt(n)


def optimize_and_validate(
    ltf: pd.DataFrame,
    htf: pd.DataFrame | None,
    symbol: str,
    timeframe: str,
    htf_timeframe: str | None,
    bt_config: BacktestConfig,
    criteria: ValidationCriteria | None = None,
    grid: dict[str, list[Any]] | None = None,
    base_params: ConfluenceParams | None = None,
) -> ValidationResult:
    crit = criteria or ValidationCriteria()
    candidates = expand_grid(grid or DEFAULT_GRID, base_params)
    n = len(ltf)
    split = int(n * (1.0 - crit.oos_fraction))
    rows: list[GridRow] = []
    best: tuple[float, ConfluenceParams, pd.DataFrame, BacktestResult] | None = None
    min_is_trades = max(1, int(round(crit.min_trades * (1.0 - crit.oos_fraction))))

    for params in candidates:
        strat = ConfluenceStrategy(params=params, cost=bt_config.cost)
        feats = strat.prepare(ltf, htf, timeframe, htf_timeframe)
        res = run_backtest(ltf, htf, strat, symbol, timeframe, htf_timeframe, bt_config, features=feats, end_index=split)
        sc = _score(res.summary)
        if res.summary["trades"] < min_is_trades:
            sc = -math.inf
        rows.append(GridRow(params.to_dict(), _compact(res.summary), sc if math.isfinite(sc) else -999.0))
        if best is None or sc > best[0]:
            best = (sc, params, feats, res)

    assert best is not None
    _, params, feats, is_res = best
    strat = ConfluenceStrategy(params=params, cost=bt_config.cost)
    oos_res = run_backtest(ltf, htf, strat, symbol, timeframe, htf_timeframe, bt_config, features=feats, start_index=split)
    full_res = run_backtest(ltf, htf, strat, symbol, timeframe, htf_timeframe, bt_config, features=feats)

    is_s, oos_s, full_s = is_res.summary, oos_res.summary, full_res.summary
    failures = []
    if is_s["trades"] < min_is_trades:
        failures.append(f"in-sample trades {is_s['trades']} < {min_is_trades}")
    if is_s["profit_factor"] < crit.min_profit_factor:
        failures.append(f"in-sample PF {is_s['profit_factor']} < {crit.min_profit_factor}")
    if is_s["t_stat"] < crit.min_t_stat:
        failures.append(f"in-sample t-stat {is_s['t_stat']} < {crit.min_t_stat}")
    if oos_s["trades"] < crit.min_oos_trades:
        failures.append(f"out-of-sample trades {oos_s['trades']} < {crit.min_oos_trades}")
    if oos_s["expectancy_r"] <= 0:
        failures.append(f"out-of-sample expectancy {oos_s['expectancy_r']}R <= 0")
    if full_s["expectancy_r"] <= 0:
        failures.append(f"full-sample expectancy {full_s['expectancy_r']}R <= 0")
    enabled = not failures
    reason = "Positive expectancy in and out of sample" if enabled else "; ".join(failures)
    rows.sort(key=lambda r: r.score, reverse=True)
    return ValidationResult(
        symbol=symbol,
        timeframe=timeframe,
        params=params.to_dict(),
        enabled=enabled,
        reason=reason,
        in_sample=_compact(is_s),
        out_of_sample=_compact(oos_s),
        full=_compact(full_s),
        grid=rows,
        full_report=full_res.report,
        start_time=full_res.start_time,
        end_time=full_res.end_time,
    )


def _compact(s: dict[str, Any]) -> dict[str, Any]:
    keys = ("trades", "net_pnl", "win_rate", "profit_factor", "expectancy_r", "expectancy_usd", "t_stat",
            "max_drawdown_pct", "sharpe", "sortino", "return_pct", "avg_hold_hours", "total_fees")
    return {k: s.get(k) for k in keys}


def default_bt_config(settings) -> BacktestConfig:
    from app.core.trade_logic import TradeParams

    return BacktestConfig(
        initial_balance=settings.account_balance,
        risk_pct=settings.risk_per_trade_pct,
        max_leverage=settings.max_leverage,
        compound=settings.compound_equity,
        cost=CostModel(settings.taker_fee, settings.maker_fee, settings.slippage_bps),
        trade_params=TradeParams(),
        max_hold_bars=settings.max_hold_bars,
    )


def default_criteria(settings) -> ValidationCriteria:
    return ValidationCriteria(
        min_trades=settings.validation_min_trades,
        min_profit_factor=settings.validation_min_profit_factor,
        min_t_stat=settings.validation_min_t_stat,
        oos_fraction=settings.validation_oos_fraction,
    )

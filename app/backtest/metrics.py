"""Performance metrics shared by the backtester and the live analytics dashboard."""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

import numpy as np
import pandas as pd


@dataclass
class ClosedTrade:
    symbol: str
    timeframe: str
    side: str
    entry_time: int  # ms
    exit_time: int  # ms
    entry_price: float
    exit_price: float
    quantity: float
    pnl_usd: float  # net of fees
    pnl_pct: float  # net PnL / entry notional * 100
    r_multiple: float
    fees_usd: float
    confidence: float = 0.0
    exit_reason: str = ""
    mfe_usd: float = 0.0
    mae_usd: float = 0.0
    tp_hits: int = 0


def confidence_bucket(conf: float) -> str:
    if conf >= 80:
        return "80-100"
    if conf >= 70:
        return "70-79"
    if conf >= 60:
        return "60-69"
    return "<60"


def _round(x: float | None, nd: int = 4) -> float | None:
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return None
    return round(float(x), nd)


def basic_stats(trades: list[ClosedTrade]) -> dict[str, Any]:
    n = len(trades)
    pnl = np.array([t.pnl_usd for t in trades], dtype=float)
    rs = np.array([t.r_multiple for t in trades], dtype=float)
    wins = pnl[pnl > 0]
    losses = pnl[pnl <= 0]
    gross_win = float(wins.sum())
    gross_loss = float(-losses.sum())
    pf = gross_win / gross_loss if gross_loss > 0 else (math.inf if gross_win > 0 else 0.0)
    std_r = float(rs.std(ddof=1)) if n > 1 else 0.0
    t_stat = float(rs.mean() / (std_r / math.sqrt(n))) if n > 1 and std_r > 0 else 0.0
    holds = [(t.exit_time - t.entry_time) / 3_600_000 for t in trades]
    return {
        "trades": n,
        "net_pnl": _round(float(pnl.sum()) if n else 0.0, 2),
        "win_rate": _round(len(wins) / n * 100 if n else 0.0, 2),
        "profit_factor": _round(pf if math.isfinite(pf) else 999.0, 3),
        "expectancy_usd": _round(float(pnl.mean()) if n else 0.0, 2),
        "expectancy_r": _round(float(rs.mean()) if n else 0.0, 4),
        "avg_win": _round(float(wins.mean()) if len(wins) else 0.0, 2),
        "avg_loss": _round(float(losses.mean()) if len(losses) else 0.0, 2),
        "win_loss_ratio": _round(float(wins.mean() / -losses.mean()) if len(wins) and len(losses) and losses.mean() < 0 else 0.0, 3),
        "total_fees": _round(sum(t.fees_usd for t in trades), 2),
        "avg_hold_hours": _round(float(np.mean(holds)) if holds else 0.0, 2),
        "t_stat": _round(t_stat, 3),
        "best_trade": _round(float(pnl.max()) if n else 0.0, 2),
        "worst_trade": _round(float(pnl.min()) if n else 0.0, 2),
    }


def equity_curve(trades: list[ClosedTrade], initial_balance: float) -> pd.DataFrame:
    """Equity after each closed trade, ordered by exit time."""
    ts = sorted(trades, key=lambda t: t.exit_time)
    eq = initial_balance + np.cumsum([t.pnl_usd for t in ts]) if ts else np.array([])
    df = pd.DataFrame({"time": [t.exit_time for t in ts], "equity": eq})
    if len(df):
        peak = np.maximum.accumulate(np.concatenate([[initial_balance], df["equity"].to_numpy()]))[1:]
        df["drawdown_usd"] = df["equity"] - peak
        df["drawdown_pct"] = df["drawdown_usd"] / peak * 100.0
    else:
        df["drawdown_usd"] = []
        df["drawdown_pct"] = []
    return df


def risk_ratios(trades: list[ClosedTrade], initial_balance: float) -> dict[str, Any]:
    """Max drawdown plus Sharpe/Sortino on daily equity returns (annualised with 365 days)."""
    curve = equity_curve(trades, initial_balance)
    if curve.empty:
        return {"max_drawdown_usd": 0.0, "max_drawdown_pct": 0.0, "sharpe": None, "sortino": None, "return_pct": 0.0}
    max_dd_usd = float(curve["drawdown_usd"].min())
    max_dd_pct = float(curve["drawdown_pct"].min())
    s = pd.Series(curve["equity"].to_numpy(), index=pd.to_datetime(curve["time"], unit="ms", utc=True))
    start = pd.Timestamp(min(t.entry_time for t in trades), unit="ms", tz="UTC").normalize()
    daily = s.groupby(s.index.normalize()).last()
    idx = pd.date_range(start, daily.index.max(), freq="D")
    daily = daily.reindex(idx).ffill().fillna(initial_balance)
    daily = pd.concat([pd.Series([initial_balance], index=[idx[0] - pd.Timedelta(days=1)]), daily])
    rets = daily.pct_change().dropna()
    sharpe = sortino = None
    if len(rets) >= 2 and rets.std(ddof=1) > 0:
        sharpe = float(rets.mean() / rets.std(ddof=1) * math.sqrt(365))
        downside = rets[rets < 0]
        dd = math.sqrt(float((downside**2).sum()) / len(rets)) if len(downside) else 0.0
        sortino = float(rets.mean() / dd * math.sqrt(365)) if dd > 0 else None
    return {
        "max_drawdown_usd": _round(max_dd_usd, 2),
        "max_drawdown_pct": _round(max_dd_pct, 3),
        "sharpe": _round(sharpe, 3),
        "sortino": _round(sortino, 3),
        "return_pct": _round((float(curve["equity"].iloc[-1]) / initial_balance - 1) * 100.0, 3),
    }


def period_pnl(trades: list[ClosedTrade], freq: str) -> list[dict[str, Any]]:
    """PnL grouped by exit day (``freq='D'``) or month (``freq='M'``)."""
    if not trades:
        return []
    df = pd.DataFrame({"time": pd.to_datetime([t.exit_time for t in trades], unit="ms", utc=True), "pnl": [t.pnl_usd for t in trades]})
    key = df["time"].dt.strftime("%Y-%m-%d" if freq == "D" else "%Y-%m")
    g = df.groupby(key)["pnl"].agg(["sum", "count"]).reset_index()
    return [{"period": r.iloc[0], "pnl": round(float(r["sum"]), 2), "trades": int(r["count"])} for _, r in g.iterrows()]


def breakdown(trades: list[ClosedTrade], key) -> list[dict[str, Any]]:
    groups: dict[str, list[ClosedTrade]] = defaultdict(list)
    for t in trades:
        groups[key(t)].append(t)
    out = []
    for k, ts in sorted(groups.items()):
        st = basic_stats(ts)
        out.append({"key": k, **{x: st[x] for x in ("trades", "net_pnl", "win_rate", "profit_factor", "expectancy_r", "avg_hold_hours")}})
    return out


def full_report(trades: Iterable[ClosedTrade], initial_balance: float) -> dict[str, Any]:
    trades = sorted(trades, key=lambda t: t.exit_time)
    curve = equity_curve(trades, initial_balance)
    return {
        "summary": {**basic_stats(trades), **risk_ratios(trades, initial_balance), "initial_balance": initial_balance},
        "equity_curve": [
            {"time": int(r.time), "equity": round(float(r.equity), 2), "drawdown_usd": round(float(r.drawdown_usd), 2),
             "drawdown_pct": round(float(r.drawdown_pct), 3)}
            for r in curve.itertuples()
        ],
        "daily_pnl": period_pnl(trades, "D"),
        "monthly_pnl": period_pnl(trades, "M"),
        "by_symbol": breakdown(trades, lambda t: t.symbol),
        "by_timeframe": breakdown(trades, lambda t: t.timeframe),
        "by_side": breakdown(trades, lambda t: t.side),
        "by_confidence": breakdown(trades, lambda t: confidence_bucket(t.confidence)),
        "by_exit_reason": breakdown(trades, lambda t: t.exit_reason or "?"),
    }

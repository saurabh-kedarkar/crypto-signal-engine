"""Command-line backtesting / validation.

Examples::

    python -m app.backtest.cli backtest --symbol BTC/USDT --timeframe 1h
    python -m app.backtest.cli validate                      # all configured pairs, stores results in the DB
    python -m app.backtest.cli validate --symbols ETH/USDT --timeframes 15m,1h --no-save
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import time
from dataclasses import asdict
from pathlib import Path

from app.api.jsonutil import clean
from app.backtest.data_loader import load_pair, make_exchange
from app.backtest.engine import run_backtest
from app.backtest.optimizer import default_bt_config, default_criteria, optimize_and_validate
from app.config import BASE_DIR, get_settings
from app.strategies.confluence import ConfluenceParams, ConfluenceStrategy

OUT_DIR = BASE_DIR / "data" / "backtests"


def _print_summary(title: str, s: dict) -> None:
    keys = ["trades", "net_pnl", "return_pct", "win_rate", "profit_factor", "expectancy_r", "t_stat",
            "max_drawdown_pct", "sharpe", "sortino", "avg_hold_hours", "total_fees"]
    print(f"\n== {title}")
    for k in keys:
        if k in s:
            print(f"   {k:<18} {s[k]}")


async def cmd_backtest(a: argparse.Namespace) -> None:
    st = get_settings()
    htf_tf = st.htf_for(a.timeframe)
    ex = make_exchange(st.exchange_id)
    try:
        ltf, htf = await load_pair(ex, a.symbol, a.timeframe, htf_tf, a.days)
    finally:
        await ex.close()
    params = ConfluenceParams.from_dict(json.loads(a.params) if a.params else None)
    cfg = default_bt_config(st)
    strat = ConfluenceStrategy(params=params, cost=cfg.cost)
    res = run_backtest(ltf, htf, strat, a.symbol, a.timeframe, htf_tf, cfg)
    _print_summary(f"{a.symbol} {a.timeframe} ({len(ltf)} bars)", res.summary)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = OUT_DIR / f"bt_{a.symbol.replace('/', '-')}_{a.timeframe}_{int(time.time())}"
    Path(f"{stem}.json").write_text(json.dumps(clean({"params": params.to_dict(), "report": res.report}), indent=2))
    with open(f"{stem}_trades.csv", "w", newline="") as fh:
        rows = [asdict(t) for t in res.trades]
        if rows:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    print(f"\nSaved {stem}.json and {stem}_trades.csv")


async def cmd_validate(a: argparse.Namespace) -> None:
    st = get_settings()
    symbols = a.symbols.split(",") if a.symbols else st.symbols
    tfs = a.timeframes.split(",") if a.timeframes else st.timeframes
    cfg, crit = default_bt_config(st), default_criteria(st)
    repo = None
    if not a.no_save:
        from app.db.repository import Repository
        from app.db.session import Database

        db = Database(st.database_url)
        db.create_all()
        repo = Repository(db)
    ex = make_exchange(st.exchange_id)
    results = []
    try:
        for sym in symbols:
            for tf in tfs:
                htf_tf = st.htf_for(tf)
                ltf, htf = await load_pair(ex, sym, tf, htf_tf)
                base = ConfluenceParams(min_confidence=st.min_confidence, min_rr=st.min_risk_reward)
                r = optimize_and_validate(ltf, htf, sym, tf, htf_tf, cfg, crit, None, base)
                results.append(r.as_dict())
                flag = "ENABLED " if r.enabled else "disabled"
                print(f"{sym:<10} {tf:<4} {flag} IS {r.in_sample['trades']:>3}tr {r.in_sample['expectancy_r']:+.3f}R | "
                      f"OOS {r.out_of_sample['trades']:>3}tr {r.out_of_sample['expectancy_r']:+.3f}R | {r.reason}")
                if repo:
                    repo.save_backtest_run(r)
                    repo.upsert_config(sym, tf, "confluence_v1", r.params, r.enabled, r.reason, r.in_sample, r.out_of_sample, r.full)
    finally:
        await ex.close()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"validation_{int(time.time())}.json"
    path.write_text(json.dumps(clean(results), indent=2))
    print(f"\nSaved {path}")


def main() -> None:
    p = argparse.ArgumentParser(description="Backtest / validate the confluence strategy")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backtest", help="single backtest with given params")
    b.add_argument("--symbol", default="BTC/USDT")
    b.add_argument("--timeframe", default="1h")
    b.add_argument("--days", type=int, default=None)
    b.add_argument("--params", default=None, help='JSON overrides, e.g. \'{"adx_min": 25}\'')
    v = sub.add_parser("validate", help="grid search + out-of-sample validation")
    v.add_argument("--symbols", default=None)
    v.add_argument("--timeframes", default=None)
    v.add_argument("--no-save", action="store_true", help="do not write results to the database")
    a = p.parse_args()
    asyncio.run(cmd_backtest(a) if a.cmd == "backtest" else cmd_validate(a))


if __name__ == "__main__":
    main()

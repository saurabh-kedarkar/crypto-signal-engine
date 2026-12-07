from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def make_ohlcv(closes: list[float] | np.ndarray, start_ms: int = 1_700_000_000_000, step_ms: int = 900_000,
               spread: float = 0.002, volume: float = 100.0) -> pd.DataFrame:
    closes = np.asarray(closes, dtype=float)
    opens = np.concatenate([[closes[0]], closes[:-1]])
    highs = np.maximum(opens, closes) * (1 + spread)
    lows = np.minimum(opens, closes) * (1 - spread)
    return pd.DataFrame({
        "time": start_ms + np.arange(len(closes)) * step_ms,
        "open": opens, "high": highs, "low": lows, "close": closes,
        "volume": np.full(len(closes), volume),
    })


@pytest.fixture
def trending_df() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    n = 900
    drift = np.linspace(0, 0.6, n)
    noise = np.cumsum(rng.normal(0, 0.004, n))
    closes = 100 * np.exp(drift + noise)
    df = make_ohlcv(closes)
    df["volume"] = rng.uniform(50, 150, n)
    return df


@pytest.fixture
def repo(tmp_path):
    from app.db.repository import Repository
    from app.db.session import Database

    db = Database(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    db.create_all()
    return Repository(db)

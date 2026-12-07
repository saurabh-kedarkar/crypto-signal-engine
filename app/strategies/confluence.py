"""Multi-confluence trend-pullback strategy.

A signal requires *all three* confluence categories to pass their gate, a
confirming trigger candle, a structure-based stop that fits inside the ATR
envelope, room to the first target, a fee-aware reward:risk above the minimum,
and a confidence score above the threshold.

Categories (max points):
  1. TREND (30)              - HTF close/EMA50/EMA200 stack, ADX strength, DI alignment, LTF EMA stack
  2. MOMENTUM (35)           - RSI pullback-and-reclaim, MACD histogram shift, RSI divergence
  3. VOLATILITY_VOLUME (35)  - volume spike, VWAP side, Bollinger squeeze/expansion, ATR regime
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any

import numpy as np
import pandas as pd

from app.config import tf_seconds
from app.core import indicators as ind
from app.core.risk import CostModel, Side
from app.strategies.base import Reason, SignalCandidate, Strategy


@dataclass
class ConfluenceParams:
    # trend
    ema_fast: int = 50
    ema_slow: int = 200
    adx_len: int = 14
    adx_min: float = 20.0
    adx_strong: float = 35.0
    # momentum
    rsi_len: int = 14
    rsi_pullback_long: float = 45.0
    rsi_pullback_short: float = 55.0
    rsi_overbought: float = 70.0
    rsi_oversold: float = 30.0
    pullback_lookback: int = 6
    momentum_recent_bars: int = 3  # a momentum trigger within the last N bars counts
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    div_window: int = 10
    # volatility / volume
    atr_len: int = 14
    bb_len: int = 20
    bb_mult: float = 2.0
    squeeze_lookback: int = 100
    squeeze_quantile: float = 0.2
    squeeze_recent: int = 6
    vol_len: int = 20
    vol_mult: float = 1.5
    min_atr_pct: float = 0.08
    max_atr_pct: float = 6.0
    # risk structure
    swing_lookback: int = 8
    sl_atr_buffer: float = 0.3
    min_sl_atr: float = 0.8
    max_sl_atr: float = 3.5
    tp_r: tuple[float, float, float] = (1.0, 2.0, 3.0)
    structure_lookback: int = 50
    min_room_r: float = 0.5  # nearest opposing swing level must be >= this many R away
    # filters
    min_confidence: float = 55.0
    min_rr: float = 2.0
    require_trigger_candle: bool = True
    allow_long: bool = True
    allow_short: bool = True

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["tp_r"] = list(self.tp_r)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "ConfluenceParams":
        if not d:
            return cls()
        known = {f.name for f in fields(cls)}
        clean = {k: v for k, v in d.items() if k in known}
        if "tp_r" in clean:
            clean["tp_r"] = tuple(float(x) for x in clean["tp_r"])
        return cls(**clean)


def _f(x: pd.Series) -> np.ndarray:
    return x.to_numpy(dtype="float64", na_value=np.nan)


def _b(x: pd.Series | np.ndarray) -> np.ndarray:
    if isinstance(x, pd.Series):
        return x.fillna(False).to_numpy(dtype=bool)
    return np.nan_to_num(x, nan=0).astype(bool)


@dataclass
class ConfluenceStrategy(Strategy):
    params: ConfluenceParams = field(default_factory=ConfluenceParams)
    cost: CostModel = field(default_factory=CostModel)
    name: str = "confluence_v1"

    @property
    def warmup_bars(self) -> int:
        p = self.params
        return max(p.ema_slow, p.squeeze_lookback + p.bb_len, p.structure_lookback, p.macd_slow + p.macd_signal) + 5

    # ------------------------------------------------------------------ features
    def prepare(
        self,
        df: pd.DataFrame,
        htf_df: pd.DataFrame | None,
        timeframe: str,
        htf_timeframe: str | None,
    ) -> pd.DataFrame:
        p = self.params
        f = df[["time", "open", "high", "low", "close", "volume"]].copy().reset_index(drop=True)
        o, h, l, c, v = f["open"], f["high"], f["low"], f["close"], f["volume"]

        f["ema_fast"] = ind.ema(c, p.ema_fast)
        f["ema_slow"] = ind.ema(c, p.ema_slow)
        f = pd.concat([f, ind.adx(h, l, c, p.adx_len)], axis=1)
        f["rsi"] = ind.rsi(c, p.rsi_len)
        f = pd.concat([f, ind.macd(c, p.macd_fast, p.macd_slow, p.macd_signal)], axis=1)
        f["atr"] = ind.atr(h, l, c, p.atr_len)
        f["atr_pct"] = f["atr"] / c * 100.0
        f = pd.concat([f, ind.bollinger(c, p.bb_len, p.bb_mult)], axis=1)
        f["vol_sma"] = ind.sma(v, p.vol_len)
        f["vol_ratio"] = v / f["vol_sma"].replace(0.0, np.nan)
        f["vwap"] = ind.session_vwap(f) if tf_seconds(timeframe) < 14400 else ind.rolling_vwap(f, 50)
        f["swing_low"] = ind.swing_low(l, p.swing_lookback)
        f["swing_high"] = ind.swing_high(h, p.swing_lookback)
        f["res_level"] = h.shift(1).rolling(p.structure_lookback, min_periods=p.structure_lookback).max()
        f["sup_level"] = l.shift(1).rolling(p.structure_lookback, min_periods=p.structure_lookback).min()
        f["bull_div"] = ind.bullish_divergence(l, f["rsi"], p.div_window).rolling(3, min_periods=1).max().astype(bool)
        f["bear_div"] = ind.bearish_divergence(h, f["rsi"], p.div_window).rolling(3, min_periods=1).max().astype(bool)

        # --- HTF trend, merged without look-ahead (an HTF candle is usable only after it closes)
        if htf_df is not None and len(htf_df) >= p.ema_slow and htf_timeframe:
            hf = htf_df[["time", "close"]].copy()
            hf["htf_ema_fast"] = ind.ema(hf["close"], p.ema_fast)
            hf["htf_ema_slow"] = ind.ema(hf["close"], p.ema_slow)
            hf = hf.rename(columns={"close": "htf_close"})
            hf["avail_time"] = hf["time"] + tf_seconds(htf_timeframe) * 1000
            hf = hf.drop(columns=["time"]).sort_values("avail_time")
            f["decision_time"] = f["time"] + tf_seconds(timeframe) * 1000
            merged = pd.merge_asof(
                f[["decision_time"]].astype("int64"),
                hf.astype({"avail_time": "int64"}),
                left_on="decision_time",
                right_on="avail_time",
                direction="backward",
            )
            for col in ("htf_close", "htf_ema_fast", "htf_ema_slow"):
                f[col] = merged[col].to_numpy()
            f = f.drop(columns=["decision_time"])
        else:
            f["htf_close"] = c
            f["htf_ema_fast"] = f["ema_fast"]
            f["htf_ema_slow"] = f["ema_slow"]

        self._score(f)
        return f

    def _score(self, f: pd.DataFrame) -> None:
        p = self.params
        c, o = f["close"], f["open"]
        adx_ok = f["adx"] >= p.adx_min
        adx_pts = ((f["adx"] - p.adx_min) / max(p.adx_strong - p.adx_min, 1e-9)).clip(0, 1) * 10.0

        # squeeze: bandwidth in the lowest quantile of its recent history, within the last N bars
        bw_q = f["bb_width"].rolling(p.squeeze_lookback, min_periods=p.squeeze_lookback).quantile(p.squeeze_quantile)
        squeeze = (f["bb_width"] <= bw_q).astype(float).rolling(p.squeeze_recent, min_periods=1).max().astype(bool)
        expanding = f["bb_width"] > f["bb_width"].shift(1)
        atr_ok = (f["atr_pct"] >= p.min_atr_pct) & (f["atr_pct"] <= p.max_atr_pct)
        vol_spike = f["vol_ratio"] >= p.vol_mult
        vol_pts = np.where(vol_spike, 10.0 + ((f["vol_ratio"] - p.vol_mult) / max(p.vol_mult, 1e-9)).clip(0, 1) * 5.0, 0.0)
        hist, hist1, hist2 = f["macd_hist"], f["macd_hist"].shift(1), f["macd_hist"].shift(2)
        rsi, rsi1 = f["rsi"], f["rsi"].shift(1)
        rsi_min = rsi.rolling(p.pullback_lookback, min_periods=1).min()
        rsi_max = rsi.rolling(p.pullback_lookback, min_periods=1).max()

        for side in ("long", "short"):
            s = 1.0 if side == "long" else -1.0
            if side == "long":
                htf = (f["htf_close"] > f["htf_ema_fast"]) & (f["htf_ema_fast"] > f["htf_ema_slow"])
                ltf = f["ema_fast"] > f["ema_slow"]
                di = f["plus_di"] > f["minus_di"]
                rsi_pb = (rsi_min <= p.rsi_pullback_long) & (rsi > rsi1) & (rsi < p.rsi_overbought)
                macd_shift = ((hist > hist1) & (hist1 <= hist2)) | ((hist > 0) & (hist1 <= 0))
                div = f["bull_div"]
                not_extreme = rsi < p.rsi_overbought
                vwap_side = c > f["vwap"]
                bb_side = (c > f["bb_mid"]) & expanding
                trigger = c > o
            else:
                htf = (f["htf_close"] < f["htf_ema_fast"]) & (f["htf_ema_fast"] < f["htf_ema_slow"])
                ltf = f["ema_fast"] < f["ema_slow"]
                di = f["minus_di"] > f["plus_di"]
                rsi_pb = (rsi_max >= p.rsi_pullback_short) & (rsi < rsi1) & (rsi > p.rsi_oversold)
                macd_shift = ((hist < hist1) & (hist1 >= hist2)) | ((hist < 0) & (hist1 >= 0))
                div = f["bear_div"]
                not_extreme = rsi > p.rsi_oversold
                vwap_side = c < f["vwap"]
                bb_side = (c < f["bb_mid"]) & expanding
                trigger = c < o

            recent = max(int(p.momentum_recent_bars), 1)
            macd_shift = macd_shift.astype(float).rolling(recent, min_periods=1).max().astype(bool)
            rsi_pb = rsi_pb & rsi.notna()
            trend_pts = htf.astype(float) * 15.0 + ltf.astype(float) * 5.0 + np.where(adx_ok & di, adx_pts, 0.0)
            mom_pts = rsi_pb.astype(float) * 15.0 + macd_shift.astype(float) * 12.0 + div.astype(float) * 8.0
            bb_pts = np.where(bb_side, np.where(squeeze, 10.0, 6.0), 0.0)
            vv_pts = vol_pts + vwap_side.astype(float) * 8.0 + bb_pts + atr_ok.astype(float) * 2.0
            conf = (trend_pts + mom_pts + vv_pts).clip(0, 100)

            trend_gate = htf & adx_ok & di
            mom_gate = not_extreme & (rsi_pb | macd_shift | div)
            vv_hits = vol_spike.astype(int) + vwap_side.astype(int) + bb_side.astype(int)
            vv_gate = atr_ok & (vv_hits >= 2)

            # --- structure stop, targets, room and fee-aware R:R
            atr_v = f["atr"]
            if side == "long":
                sl_struct = f["swing_low"] - p.sl_atr_buffer * atr_v
                dist = c - sl_struct
            else:
                sl_struct = f["swing_high"] + p.sl_atr_buffer * atr_v
                dist = sl_struct - c
            dist = np.maximum(dist, p.min_sl_atr * atr_v)
            sl_ok = (dist <= p.max_sl_atr * atr_v) & (dist > 0)
            sl = c - s * dist
            tp1 = c + s * p.tp_r[0] * dist
            tp2 = c + s * p.tp_r[1] * dist
            tp3 = c + s * p.tp_r[2] * dist
            level = f["res_level"] if side == "long" else f["sup_level"]
            room_r = ((level - c) * s / dist).where((level - c) * s > 0, np.inf)
            room_ok = room_r >= p.min_room_r

            cm = self.cost
            entry_cost = c * (cm.taker_fee + cm.slippage)
            risk = dist + entry_cost + sl * (cm.taker_fee + cm.slippage)
            reward3 = (tp3 - c) * s - entry_cost - tp3 * cm.maker_fee
            rr = reward3 / risk
            rr_ok = rr >= p.min_rr

            allowed = p.allow_long if side == "long" else p.allow_short
            trig_ok = trigger if p.require_trigger_candle else pd.Series(True, index=f.index)
            ok = (
                trend_gate & mom_gate & vv_gate & trig_ok & sl_ok & room_ok & rr_ok & (conf >= p.min_confidence)
            ) & bool(allowed)

            f[f"{side}_signal"] = _b(ok)
            f[f"{side}_conf"] = conf
            f[f"{side}_trend_pts"] = trend_pts
            f[f"{side}_mom_pts"] = mom_pts
            f[f"{side}_vv_pts"] = vv_pts
            f[f"{side}_htf"] = _b(htf)
            f[f"{side}_ltf"] = _b(ltf)
            f[f"{side}_di"] = _b(di)
            f[f"{side}_rsi_pb"] = _b(rsi_pb)
            f[f"{side}_macd"] = _b(macd_shift)
            f[f"{side}_div"] = _b(div)
            f[f"{side}_vwap"] = _b(vwap_side)
            f[f"{side}_bb"] = _b(bb_side)
            f[f"{side}_sl"] = sl
            f[f"{side}_tp1"] = tp1
            f[f"{side}_tp2"] = tp2
            f[f"{side}_tp3"] = tp3
            f[f"{side}_rr"] = rr
            f[f"{side}_room_r"] = room_r
            f[f"{side}_sl_ok"] = _b(sl_ok)
            f[f"{side}_trigger"] = _b(trigger)
        f["squeeze"] = _b(squeeze)
        f["vol_spike"] = _b(vol_spike)
        f["atr_ok"] = _b(atr_ok)
        f["adx_ok"] = _b(adx_ok)

    # ------------------------------------------------------------------ signals
    def signal_at(self, features: pd.DataFrame, i: int, symbol: str, timeframe: str) -> SignalCandidate | None:
        if i < self.warmup_bars or i >= len(features):
            return None
        row = features.iloc[i]
        for side in ("long", "short"):
            if bool(row[f"{side}_signal"]):
                return self._build(row, side, symbol, timeframe)
        return None

    def _build(self, row: pd.Series, side: str, symbol: str, timeframe: str) -> SignalCandidate:
        p = self.params
        sd = Side.LONG if side == "long" else Side.SHORT
        up = side == "long"
        word = "above" if up else "below"
        reasons = [
            Reason("TREND", "HTF trend", bool(row[f"{side}_htf"]), 15.0 * row[f"{side}_htf"],
                   f"HTF close {row['htf_close']:.6g} {word} EMA{p.ema_fast} {row['htf_ema_fast']:.6g} {word} EMA{p.ema_slow} {row['htf_ema_slow']:.6g}"),
            Reason("TREND", "LTF EMA stack", bool(row[f"{side}_ltf"]), 5.0 * row[f"{side}_ltf"],
                   f"EMA{p.ema_fast} {row['ema_fast']:.6g} vs EMA{p.ema_slow} {row['ema_slow']:.6g}"),
            Reason("TREND", "ADX strength", bool(row["adx_ok"] and row[f"{side}_di"]),
                   float(row[f"{side}_trend_pts"] - 15.0 * row[f"{side}_htf"] - 5.0 * row[f"{side}_ltf"]),
                   f"ADX {row['adx']:.1f} (min {p.adx_min:g}); +DI {row['plus_di']:.1f} / -DI {row['minus_di']:.1f}"),
            Reason("MOMENTUM", "RSI pullback reclaim", bool(row[f"{side}_rsi_pb"]), 15.0 * row[f"{side}_rsi_pb"],
                   f"RSI {row['rsi']:.1f} turning {'up from' if up else 'down from'} pullback zone "
                   f"({'<=' if up else '>='}{p.rsi_pullback_long if up else p.rsi_pullback_short:g})"),
            Reason("MOMENTUM", "MACD histogram shift", bool(row[f"{side}_macd"]), 12.0 * row[f"{side}_macd"],
                   f"MACD hist {row['macd_hist']:.4g} {'rising' if up else 'falling'}"),
            Reason("MOMENTUM", "RSI divergence", bool(row[f"{side}_div"]), 8.0 * row[f"{side}_div"],
                   f"{'Bullish' if up else 'Bearish'} RSI divergence in last {p.div_window} bars"),
            Reason("VOLATILITY_VOLUME", "Volume spike", bool(row["vol_spike"]),
                   0.0 if not row["vol_spike"] else 10.0 + min(max((row["vol_ratio"] - p.vol_mult) / p.vol_mult, 0), 1) * 5.0,
                   f"Volume {row['vol_ratio']:.2f}x its {p.vol_len}-bar average (need {p.vol_mult:g}x)"),
            Reason("VOLATILITY_VOLUME", "VWAP side", bool(row[f"{side}_vwap"]), 8.0 * row[f"{side}_vwap"],
                   f"Close {row['close']:.6g} {word} VWAP {row['vwap']:.6g}"),
            Reason("VOLATILITY_VOLUME", "Bollinger expansion", bool(row[f"{side}_bb"]),
                   (10.0 if row["squeeze"] else 6.0) * row[f"{side}_bb"],
                   f"{'Breakout from squeeze' if row['squeeze'] else 'Band expansion'}; BB width {row['bb_width']*100:.2f}%"),
            Reason("VOLATILITY_VOLUME", "ATR regime", bool(row["atr_ok"]), 2.0 * row["atr_ok"],
                   f"ATR {row['atr']:.6g} ({row['atr_pct']:.2f}% of price)"),
            Reason("RISK", "Structure stop", bool(row[f"{side}_sl_ok"]), 0.0,
                   f"SL {row[f'{side}_sl']:.6g} beyond swing {'low' if up else 'high'} "
                   f"{row['swing_low' if up else 'swing_high']:.6g} with {p.sl_atr_buffer:g} ATR buffer"),
            Reason("RISK", "Room to target", True, 0.0,
                   "Clear path (breakout)" if not np.isfinite(row[f"{side}_room_r"])
                   else f"Nearest opposing level {row[f'{side}_room_r']:.2f}R away"),
            Reason("RISK", "Reward:Risk", True, 0.0, f"Fee-aware R:R to TP3 = {row[f'{side}_rr']:.2f} (min {p.min_rr:g})"),
        ]
        snapshot_cols = [
            "open", "high", "low", "close", "volume", "ema_fast", "ema_slow", "htf_close", "htf_ema_fast", "htf_ema_slow",
            "adx", "plus_di", "minus_di", "rsi", "macd", "macd_signal", "macd_hist", "atr", "atr_pct", "bb_mid",
            "bb_upper", "bb_lower", "bb_width", "vol_ratio", "vwap", "swing_low", "swing_high",
        ]
        indicators = {k: (float(row[k]) if pd.notna(row[k]) else None) for k in snapshot_cols}
        return SignalCandidate(
            symbol=symbol,
            timeframe=timeframe,
            side=sd,
            candle_time=int(row["time"]),
            entry_price=float(row["close"]),
            sl_price=float(row[f"{side}_sl"]),
            tp1=float(row[f"{side}_tp1"]),
            tp2=float(row[f"{side}_tp2"]),
            tp3=float(row[f"{side}_tp3"]),
            atr=float(row["atr"]),
            risk_reward=float(row[f"{side}_rr"]),
            confidence=float(row[f"{side}_conf"]),
            reasons=reasons,
            indicators=indicators,  # type: ignore[arg-type]
            strategy=self.name,
        )

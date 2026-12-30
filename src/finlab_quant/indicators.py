"""Deterministic technical indicators: NumPy/pandas only, no LLM and no look-ahead.

Written here rather than imported because ``ta`` has had no release since 2023 and
``pandas-ta`` ships only betas. Conventions match TA-Lib (SMA-seeded EMA and Wilder
smoothing); ADX/DI warm up slightly differently and converge within a few dozen bars.
The value at bar *t* depends only on bars up to *t*.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

import numpy as np
import numpy.typing as npt
import pandas as pd

from .schemas import Sector, SignalStrength, TechnicalReport
from .sectors import SECTOR_PROFILES

Array = npt.NDArray[np.float64]
BAR_COLUMNS = ("open", "high", "low", "close", "volume")
MIN_BARS = 80  # Ichimoku needs 52 bars plus a 26-bar displacement.
# Size of the average signal at which a lean counts as weak, and as strong.
WEAK_SIGNAL, STRONG_SIGNAL = 0.2, 0.5


class InsufficientDataError(ValueError):
    """Too few or malformed bars to compute the profile."""


@dataclass(frozen=True, slots=True)
class Bars:
    high: Array
    low: Array
    close: Array
    volume: Array
    session: npt.NDArray[np.int64]

    @classmethod
    def from_frame(cls, frame: pd.DataFrame) -> Bars:
        """Validate an OHLCV frame indexed by timezone-aware IST bar-start times."""
        if len(frame) < MIN_BARS:
            raise InsufficientDataError(f"need {MIN_BARS} bars, got {len(frame)}")
        index = frame.index
        if not isinstance(index, pd.DatetimeIndex) or index.tz is None:
            raise InsufficientDataError("bars need a timezone-aware DatetimeIndex")
        if not index.is_monotonic_increasing or index.has_duplicates:
            raise InsufficientDataError("bar timestamps must be unique and increasing")
        data = {c: frame[c].to_numpy(dtype=np.float64) for c in BAR_COLUMNS}
        prices = np.column_stack([data[c] for c in ("open", "high", "low", "close")])
        if (
            not np.isfinite(prices).all()
            or (prices <= 0).any()
            or (data["high"] < data["low"]).any()
        ):
            raise InsufficientDataError("bars contain non-finite, non-positive or inverted prices")
        if not np.isfinite(data["volume"]).all() or (data["volume"] < 0).any():
            raise InsufficientDataError("bars contain invalid volume")
        session = np.asarray(index.year * 10_000 + index.month * 100 + index.day, dtype=np.int64)
        return cls(
            data["high"],
            data["low"],
            data["close"],
            data["volume"],
            session,
        )


# --------------------------------------------------------------------------- series functions


def _seeded_ewm(values: Array, length: int, alpha: float) -> Array:
    """Recursive smoothing seeded with the mean of the first ``length`` valid values."""
    out = np.full(values.shape, np.nan)
    valid = np.flatnonzero(~np.isnan(values))
    if valid.size < length:
        return out
    seed_at = valid[0] + length - 1
    seeded = values[seed_at:].copy()
    seeded[0] = values[valid[0] : seed_at + 1].mean()
    out[seed_at:] = pd.Series(seeded).ewm(alpha=alpha, adjust=False).mean().to_numpy()
    return out


def ema(values: Array, length: int) -> Array:
    return _seeded_ewm(values, length, 2.0 / (length + 1))


def wilder(values: Array, length: int) -> Array:
    return _seeded_ewm(values, length, 1.0 / length)


def rolling_max(values: Array, length: int) -> Array:
    return np.asarray(pd.Series(values).rolling(length).max(), dtype=np.float64)


def rolling_min(values: Array, length: int) -> Array:
    return np.asarray(pd.Series(values).rolling(length).min(), dtype=np.float64)


def _ratio(numerator: Array, denominator: Array, fallback: float) -> Array:
    """Element-wise division where a zero denominator yields ``fallback`` (NaN stays NaN)."""
    out = np.where(np.isnan(denominator), np.nan, fallback)
    np.divide(numerator, denominator, out=out, where=denominator != 0)
    return out


def rsi(close: Array, length: int = 14) -> Array:
    change = np.diff(close, prepend=np.nan)
    gain = wilder(np.where(np.isnan(change), np.nan, np.maximum(change, 0)), length)
    loss = wilder(np.where(np.isnan(change), np.nan, np.maximum(-change, 0)), length)
    return 100.0 * _ratio(gain, gain + loss, 0.5)


def macd(close: Array, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[Array, Array]:
    """Returns (macd line, signal line)."""
    # TA-Lib seeds the fast EMA so that both averages start on the same bar.
    line = ema(close[slow - fast :], fast)
    fast_ema = np.concatenate([np.full(slow - fast, np.nan), line])
    line = fast_ema - ema(close, slow)
    return line, ema(line, signal)


def true_range(high: Array, low: Array, close: Array) -> Array:
    previous = np.concatenate([[np.nan], close[:-1]])
    spread: Array = np.maximum(high, previous) - np.minimum(low, previous)
    return spread


def atr(high: Array, low: Array, close: Array, length: int = 14) -> Array:
    return wilder(true_range(high, low, close), length)


def adx(high: Array, low: Array, close: Array, length: int = 14) -> tuple[Array, Array, Array]:
    """Returns (adx, +DI, -DI)."""
    up, down = np.diff(high, prepend=np.nan), -np.diff(low, prepend=np.nan)
    first = np.isnan(up)
    plus_dm = np.where(first, np.nan, np.where((up > down) & (up > 0), up, 0.0))
    minus_dm = np.where(first, np.nan, np.where((down > up) & (down > 0), down, 0.0))
    smoothed_range = wilder(true_range(high, low, close), length)
    plus_di = 100.0 * _ratio(wilder(plus_dm, length), smoothed_range, 0.0)
    minus_di = 100.0 * _ratio(wilder(minus_dm, length), smoothed_range, 0.0)
    dx = 100.0 * _ratio(np.abs(plus_di - minus_di), plus_di + minus_di, 0.0)
    return wilder(dx, length), plus_di, minus_di


def bollinger(close: Array, length: int = 20, width: float = 2.0) -> tuple[Array, Array, Array]:
    """Returns (lower, middle, upper) with population standard deviation."""
    window = pd.Series(close).rolling(length)
    middle = np.asarray(window.mean(), dtype=np.float64)
    band = width * np.asarray(window.std(ddof=0), dtype=np.float64)
    return middle - band, middle, middle + band


def obv(close: Array, volume: Array) -> Array:
    signed = np.sign(np.diff(close, prepend=close[0])) * volume
    signed[0] = volume[0]
    return np.asarray(np.cumsum(signed), dtype=np.float64)


def _session_sum(values: Array, session: npt.NDArray[np.int64]) -> Array:
    return np.asarray(pd.Series(values).groupby(session).cumsum(), dtype=np.float64)


def vwap(bars: Bars) -> Array:
    """Volume-weighted average price, restarting each session."""
    typical = (bars.high + bars.low + bars.close) / 3.0
    turnover = _session_sum(typical * bars.volume, bars.session)
    traded = _session_sum(bars.volume, bars.session)
    return np.where(traded == 0, typical, _ratio(turnover, traded, 0.0))


def supertrend(
    high: Array, low: Array, close: Array, length: int = 10, multiplier: float = 3.0
) -> tuple[Array, Array, Array]:
    """Returns (line, direction +1/-1, atr)."""
    average_range = atr(high, low, close, length)
    middle = (high + low) / 2.0
    upper = (middle + multiplier * average_range).tolist()
    lower = (middle - multiplier * average_range).tolist()
    closes = close.tolist()
    size = len(closes)
    line, direction = np.full(size, np.nan), np.full(size, np.nan)
    trend = 1
    for i in range(length, size):  # path-dependent, so not vectorisable
        if i > length:
            if not (upper[i] < upper[i - 1] or closes[i - 1] > upper[i - 1]):
                upper[i] = upper[i - 1]
            if not (lower[i] > lower[i - 1] or closes[i - 1] < lower[i - 1]):
                lower[i] = lower[i - 1]
            if trend == 1 and closes[i] < lower[i]:
                trend = -1
            elif trend == -1 and closes[i] > upper[i]:
                trend = 1
        else:
            trend = 1 if closes[i] >= middle[i] else -1
        line[i] = lower[i] if trend == 1 else upper[i]
        direction[i] = trend
    return line, direction, average_range


def ichimoku(high: Array, low: Array) -> tuple[Array, Array, Array, Array]:
    """Returns (tenkan, kijun, span A, span B), with spans as plotted *at* each bar.

    The spans at bar t were computed 26 bars earlier. The Chikou span is left out: it plots
    today's close in the past, which leaks the future into any backtest that reads it.
    """

    def midpoint(length: int) -> Array:
        return (rolling_max(high, length) + rolling_min(low, length)) / 2.0

    tenkan, kijun = midpoint(9), midpoint(26)
    span_a = pd.Series((tenkan + kijun) / 2.0).shift(26).to_numpy()
    span_b = pd.Series(midpoint(52)).shift(26).to_numpy()
    return tenkan, kijun, span_a, span_b


# --------------------------------------------------------------------------- profile engine


@dataclass(frozen=True, slots=True)
class Reading:
    """Latest values plus a scale-free directional signal; None when non-directional."""

    values: dict[str, float]
    signal: float | None


def _clip(value: float) -> float:
    return float(np.clip(value, -1.0, 1.0))


def composite(signals: Collection[float]) -> float:
    """Plain average of the directional signals, -1..+1."""
    return _clip(sum(signals) / len(signals))


def signal_strength(signals: Collection[float]) -> SignalStrength:
    """The average signal as a percentage with a Strong, Weak or Neutral label."""
    score = composite(signals)
    size = round(abs(score), 9)  # so that an average of exactly 0.2 is not read as 0.1999...
    percent = round(size * 100)
    agreeing = int(sum(value * score > 0 for value in signals))  # signals may be NumPy floats
    direction: Literal["Bullish", "Bearish", "Neutral"] = "Neutral"
    label: Literal["Strong", "Weak", "Neutral"] = "Neutral"
    # Rounding must not lift the number into the band above its label.
    if size < WEAK_SIGNAL:
        percent = min(percent, round(WEAK_SIGNAL * 100) - 1)
        text = f"Neutral, {percent}%"
    else:
        direction = "Bullish" if score > 0 else "Bearish"
        label = "Strong" if size >= STRONG_SIGNAL else "Weak"
        if label == "Weak":
            percent = min(percent, round(STRONG_SIGNAL * 100) - 1)
        text = (
            f"{label} {direction.lower()}, {percent}%, "
            f"{agreeing} of {len(signals)} indicators agree"
        )
    return SignalStrength(
        direction=direction,
        label=label,
        percent=percent,
        agreeing=agreeing,
        total=len(signals),
        text=text,
    )


def _read_vwap(b: Bars) -> Reading:
    level = vwap(b)[-1]
    return Reading({"VWAP": level}, _clip((b.close[-1] / level - 1.0) / 0.01))


def _read_bbands(b: Bars) -> Reading:
    lower, middle, upper = (series[-1] for series in bollinger(b.close))
    percent_b = (b.close[-1] - lower) / (upper - lower) if upper > lower else 0.5
    return Reading(
        {"BB_LOWER": lower, "BB_MIDDLE": middle, "BB_UPPER": upper, "BB_PERCENT_B": percent_b},
        _clip(2.0 * percent_b - 1.0),
    )


def _read_atr(b: Bars) -> Reading:
    return Reading({"ATR_14": atr(b.high, b.low, b.close)[-1]}, None)


def _read_obv(b: Bars) -> Reading:
    series = obv(b.close, b.volume)
    recent = series[-20:]
    deviation = recent.std()
    zscore = (recent[-1] - recent.mean()) / deviation if deviation > 0 else 0.0
    return Reading({"OBV": series[-1], "OBV_ZSCORE_20": zscore}, _clip(zscore / 2.0))


def _read_ema(b: Bars) -> Reading:
    fast, mid, slow = (ema(b.close, n)[-1] for n in (9, 21, 50))
    return Reading(
        {"EMA_9": fast, "EMA_21": mid, "EMA_50": slow},
        float((np.sign(fast - mid) + np.sign(mid - slow)) / 2.0),
    )


def _read_macd(b: Bars) -> Reading:
    line, signal = (series[-1] for series in macd(b.close))
    scale = abs(line) + abs(signal)
    return Reading(
        {"MACD": line, "MACD_SIGNAL": signal, "MACD_HIST": line - signal},
        _clip(2.0 * (line - signal) / scale) if scale > 0 else 0.0,
    )


def _read_rsi(b: Bars) -> Reading:
    value = rsi(b.close)[-1]
    # Momentum counts until it is exhausted: beyond 80/20 the edge is treated as spent.
    return Reading({"RSI_14": value}, 0.0 if value > 80 or value < 20 else _clip((value - 50) / 20))


def _read_adx(b: Bars) -> Reading:
    strength, plus, minus = (series[-1] for series in adx(b.high, b.low, b.close))
    trending = float(np.sign(plus - minus)) * min(strength / 40.0, 1.0) if strength >= 20 else 0.0
    return Reading(
        {
            "ADX_14": strength,
            "PLUS_DI_14": plus,
            "MINUS_DI_14": minus,
            "ADX_ATR_14": atr(b.high, b.low, b.close)[-1],
        },
        trending,
    )


def _read_supertrend(b: Bars) -> Reading:
    line, direction, average_range = supertrend(b.high, b.low, b.close)
    return Reading(
        {"SUPERTREND": line[-1], "SUPERTREND_ATR_10": average_range[-1]}, float(direction[-1])
    )


def _read_ichimoku(b: Bars) -> Reading:
    tenkan, kijun, span_a, span_b = (series[-1] for series in ichimoku(b.high, b.low))
    price, top, bottom = b.close[-1], max(span_a, span_b), min(span_a, span_b)
    cloud = 1.0 if price > top else -1.0 if price < bottom else 0.0
    return Reading(
        {
            "ICHIMOKU_TENKAN": tenkan,
            "ICHIMOKU_KIJUN": kijun,
            "ICHIMOKU_SPAN_A": span_a,
            "ICHIMOKU_SPAN_B": span_b,
        },
        0.5 * cloud + 0.5 * float(np.sign(tenkan - kijun)),
    )


def _read_donchian(b: Bars) -> Reading:
    # The channel excludes the current bar; otherwise price could never break out of it.
    upper = rolling_max(b.high[:-1], 20)[-1]
    lower = rolling_min(b.low[:-1], 20)[-1]
    position = 2.0 * (b.close[-1] - lower) / (upper - lower) - 1.0 if upper > lower else 0.0
    signal = _clip(position) if abs(position) > 1 else 0.5 * position
    return Reading({"DONCHIAN_UPPER_20": upper, "DONCHIAN_LOWER_20": lower}, signal)


INDICATORS: Mapping[str, Callable[[Bars], Reading]] = MappingProxyType(
    {
        "VWAP": _read_vwap,
        "BBANDS": _read_bbands,
        "ATR": _read_atr,
        "OBV": _read_obv,
        "EMA": _read_ema,
        "MACD": _read_macd,
        "RSI": _read_rsi,
        "ADX": _read_adx,
        "SUPERTREND": _read_supertrend,
        "ICHIMOKU": _read_ichimoku,
        "DONCHIAN": _read_donchian,
    }
)
assert all(name in INDICATORS for p in SECTOR_PROFILES.values() for name in p.indicators)


def compute_profile(ticker: str, sector: Sector, frame: pd.DataFrame) -> TechnicalReport:
    """Run only the indicators registered for ``sector`` on point-in-time bars."""
    profile = SECTOR_PROFILES[sector]
    bars = Bars.from_frame(frame)
    readings = {name: INDICATORS[name](bars) for name in profile.indicators}
    values = {k: float(v) for reading in readings.values() for k, v in reading.values.items()}
    signals = {name: r.signal for name, r in readings.items() if r.signal is not None}
    volatility = values[profile.volatility_key]
    if not all(np.isfinite(v) for v in values.values()) or volatility <= 0:
        raise InsufficientDataError(f"{ticker}: indicators are undefined on these bars")
    return TechnicalReport(
        ticker=ticker,
        sector=sector,
        algo_strategy=profile.algo_strategy,
        bar_count=len(frame),
        last_close=float(bars.close[-1]),
        values=values,
        signals=signals,
        composite_score=composite(signals.values()),
        volatility=volatility,
        bars_hash=_hash_bars(frame),
    )


def _hash_bars(frame: pd.DataFrame) -> str:
    """Fingerprint of the exact input, for the audit trail."""
    digest = hashlib.sha256(pd.DatetimeIndex(frame.index).as_unit("ns").asi8.tobytes())
    digest.update(frame[list(BAR_COLUMNS)].to_numpy(dtype=np.float64).tobytes())
    return digest.hexdigest()

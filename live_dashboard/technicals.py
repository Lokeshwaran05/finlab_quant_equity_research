"""Daily-bar technicals and the price levels of a buy setup.

The history server's prices are not adjusted for splits and bonuses, so they are adjusted here.
When that cannot be done safely there are no technicals, rather than wrong ones.

Without the history server, Tickertape's daily closes stand in. They have no open, high or low,
so each bar is its close: the average range is then the close-to-close move, a little smaller
than the true one, and the technicals say they come from closes only. Tickertape sends at most
200 points a reply, so the closes before its latest 200 are asked for by date range.

Three checks are added to every sector's indicators, and join the average signal, so they raise
or lower the bullish percentage:

- the 200-day simple moving average: a close 5% above it is a full +1, 5% below a full -1. A
  stock closing below it also gets no buy setup (see ``below_long_average``). With fewer than
  200 sessions there is no such average; the summary says so and the others decide;
- volume: the share of the last 20 sessions' volume traded on up days less that on down days,
  so buying on heavy volume counts for more than a rise on thin trading;
- momentum: the return over the last 63 sessions, about three months; 15% is a full +1.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import numpy as np
import pandas as pd

from finlab_quant.config import Settings
from finlab_quant.indicators import (
    BAR_COLUMNS,
    INDICATORS,
    Bars,
    InsufficientDataError,
    Reading,
    atr,
    composite,
    signal_strength,
)
from finlab_quant.market_calendar import IST
from finlab_quant.market_data import nse_tick_size
from finlab_quant.risk import compute_bounds
from finlab_quant.schemas import InstrumentSnapshot, Sector
from finlab_quant.sectors import SECTOR_PROFILES

from .mcp_tools import TICKERTAPE_CHART, ToolError, Tools
from .models import BuyStatus, Technicals, TradeLevels, Trend
from .tickertape import chart_points, sid_of

SMA_LENGTH = 200
SMA_FULL_SIGNAL = 0.05  # a close 5% above (below) the average is a full +1 (-1)
MIN_SESSIONS = SMA_LENGTH + 10
MAX_CHUNKS = 12
MAX_AGE = timedelta(days=7)
MAX_DAILY_MOVE = 0.40  # a larger one-day move is taken to be an unadjusted corporate action
SERIES = ("EQ", "BE")
# Actions filed as "OTHER" that leave the price series comparable. Anything else is refused.
HARMLESS_ACTIONS = ("annual general meeting", "agm", "egm", "buy back", "buyback", "interest")
CLOSES_ONLY = "closes_only"  # a flag in a frame's attrs: bars built from daily closes alone
CLOSES_NOTE = "from Tickertape daily closes"
SMA_KEY = f"SMA_{SMA_LENGTH}"
VOLUME_SESSIONS = 20
MOMENTUM_SESSIONS = 63  # about three months
MOMENTUM_FULL_SIGNAL = 0.15
EARLIER_DAYS = 280  # a range this long comes back as daily closes; a short one comes hourly

SECTOR_KEYS: dict[str, Sector] = {
    "Information Technology": "NIFTY_IT",
    "Healthcare": "NIFTY_PHARMA",
    "Fast Moving Consumer Goods": "NIFTY_FMCG",
    "Automobile and Auto Components": "NIFTY_AUTO",
    "Oil, Gas & Consumable Fuels": "NIFTY_ENERGY",
    "Power": "NIFTY_ENERGY",
    "Financial Services": "NIFTY_BANK",
}


async def daily_bars(tools: Tools, symbol: str, as_of: datetime) -> pd.DataFrame:
    """Adjusted daily bars of the sessions before ``as_of``'s date, indexed by IST date."""
    today = as_of.astimezone(IST).date()
    from_history = tools.available("history") or not tools.available("tickertape")
    frame = await (_history if from_history else _tickertape_closes)(tools, symbol, today)
    if today - frame.index[-1].date() > MAX_AGE:
        raise ToolError(f"price history is stale: it ends on {frame.index[-1].date()}")
    if from_history:
        await _adjust(tools, symbol, frame, today)
    jumps = (frame["close"].pct_change().abs() > MAX_DAILY_MOVE).to_numpy()
    if jumps.any():
        day = frame.index[jumps][0].date()
        raise ToolError(f"unexplained price jump on {day}: possibly an unadjusted split")
    return frame


async def _history(tools: Tools, symbol: str, today: date) -> pd.DataFrame:
    rows: dict[date, dict[str, Any]] = {}
    end = today - timedelta(days=1)
    for _ in range(MAX_CHUNKS):
        reply = await tools.call(
            "history",
            "get_stock_history",
            {"symbol": symbol, "months": 3, "endDate": end.isoformat()},
        )
        try:
            for bar in reply["data"]:
                day = date.fromisoformat(bar["date"])
                if day >= today or bar["series"] not in SERIES or bar["symbol"] != symbol:
                    continue
                if day not in rows or bar["series"] == "EQ":
                    rows[day] = {column: float(bar[column]) for column in BAR_COLUMNS}
            following = reply.get("next_end_date")
            earlier = date.fromisoformat(following) if following else None
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ToolError("price history is malformed") from None
        if len(rows) >= MIN_SESSIONS or not reply["data"] or earlier is None or earlier >= end:
            break
        end = earlier
    if not rows:
        raise ToolError("no price history")
    days = sorted(rows)
    index = pd.DatetimeIndex([pd.Timestamp(day, tz=IST) for day in days])
    return pd.DataFrame([rows[day] for day in days], index=index, columns=list(BAR_COLUMNS))


async def _tickertape_closes(tools: Tools, symbol: str, today: date) -> pd.DataFrame:
    """A year of Tickertape's daily closes, each a bar whose open, high and low equal it."""
    sid = await sid_of(tools, symbol)
    reply = await tools.call(
        "tickertape",
        TICKERTAPE_CHART,
        {"type": "historical", "historical": {"sids": [sid], "duration": "1y"}},
    )
    rows = _daily_closes(reply, sid, today)
    if rows and len(rows) < MIN_SESSIONS:
        oldest = datetime.combine(min(rows), time(), tzinfo=UTC)
        earlier = await tools.call(
            "tickertape",
            TICKERTAPE_CHART,
            {
                "type": "historical",
                "historical": {
                    "sids": [sid],
                    "start": _millis(oldest - timedelta(days=EARLIER_DAYS)),
                    "end": _millis(oldest),
                },
            },
        )
        rows = {**_daily_closes(earlier, sid, today), **rows}
    if not rows:
        raise ToolError("no price history")
    days = sorted(rows)
    index = pd.DatetimeIndex([pd.Timestamp(day, tz=IST) for day in days])
    bars = [(c, c, c, c, v) for c, v in (rows[day] for day in days)]
    frame = pd.DataFrame(bars, index=index, columns=list(BAR_COLUMNS))
    frame.attrs[CLOSES_ONLY] = True
    return frame


def _daily_closes(reply: Any, sid: str, today: date) -> dict[date, tuple[float, float]]:
    """Close and volume by session. Daily points are stamped at midnight UTC; others are not
    closes, so they are left out."""
    return {
        when.date(): (close, traded)
        for when, close, traded in chart_points(reply, sid)
        if when.timetz() == time(tzinfo=UTC) and when.date() < today
    }


def _millis(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


async def _adjust(tools: Tools, symbol: str, frame: pd.DataFrame, today: date) -> None:
    """Apply split and bonus factors, in place, to the bars before each ex-date."""
    first = frame.index[0].date()
    try:
        reply = await tools.call(
            "history",
            "get_corporate_actions",
            {"symbol": symbol, "fromDate": first.isoformat(), "toDate": today.isoformat()},
        )
    except ToolError:
        raise ToolError("corporate actions could not be fetched") from None
    if not isinstance(reply, dict) or "error" in reply or "warning" in reply:
        raise ToolError("the list of corporate actions is incomplete")
    try:
        actions = [
            (
                date.fromisoformat(a["exDate"]),
                str(a["actionType"]).upper(),
                str(a["purpose"]).lower(),
                float(a["adjustmentFactor"]),
            )
            for a in reply["actions"]
        ]
    except (KeyError, TypeError, ValueError):
        raise ToolError("corporate actions are malformed") from None
    for ex_date, kind, purpose, factor in actions:
        if not first < ex_date <= today or kind == "DIVIDEND":
            continue
        if kind == "OTHER" and purpose.startswith(HARMLESS_ACTIONS):
            continue
        if kind not in ("SPLIT", "BONUS") or not (math.isfinite(factor) and factor > 0):
            raise ToolError(f"a corporate action on {ex_date} cannot be adjusted for")
        if factor == 1.0:
            raise ToolError(f"the {kind.lower()} on {ex_date} has no adjustment factor")
        before = frame.index < pd.Timestamp(ex_date, tz=IST)
        frame.loc[before, ["open", "high", "low", "close"]] *= factor
        frame.loc[before, "volume"] /= factor


def _indicator_names(sector: str | None) -> tuple[str, ...]:
    key = SECTOR_KEYS.get(sector or "")
    if key is None:
        return ("EMA", "MACD", "RSI", "ADX")
    # VWAP restarts every session, so it says nothing on daily bars.
    names = [n for n in SECTOR_PROFILES[key].indicators if n != "VWAP"]
    return (*names, *(n for n in ("EMA", "RSI") if n not in names))


def _long_average(close: np.ndarray) -> Reading | None:
    """The close against its 200-day simple average; None with fewer sessions than that."""
    if len(close) < SMA_LENGTH:
        return None
    level = float(np.mean(close[-SMA_LENGTH:]))
    signal = float(np.clip((close[-1] / level - 1.0) / SMA_FULL_SIGNAL, -1.0, 1.0))
    return Reading({SMA_KEY: level}, signal)


def _volume_balance(close: np.ndarray, volume: np.ndarray) -> Reading:
    """Volume on up days less volume on down days, as a share of the last 20 sessions' volume."""
    moves = np.diff(close[-(VOLUME_SESSIONS + 1) :])
    traded = volume[-VOLUME_SESSIONS:]
    total = float(traded.sum())
    balance = float((np.sign(moves) * traded).sum()) / total if total > 0 else 0.0
    return Reading({"VOLUME_BALANCE_20": balance}, float(np.clip(balance, -1.0, 1.0)))


def _momentum(close: np.ndarray) -> Reading:
    """The return over the last 63 sessions."""
    change = float(close[-1] / close[-(MOMENTUM_SESSIONS + 1)] - 1.0)
    signal = float(np.clip(change / MOMENTUM_FULL_SIGNAL, -1.0, 1.0))
    return Reading({"MOMENTUM_63": change}, signal)


def below_long_average(technicals: Technicals) -> bool:
    """Whether the last close is under its 200-day average; False when there is none."""
    level = technicals.values.get(SMA_KEY)
    return level is not None and technicals.last_close < level


def _phrase(name: str, reading: Reading) -> str | None:
    signal, values = reading.signal, reading.values
    if signal is None:
        return None
    sign = 1 if signal > 0 else -1 if signal < 0 else 0
    if name == "VOLUME":
        balance = values["VOLUME_BALANCE_20"]
        if round(abs(balance), 2) == 0:
            return "volume even between up and down days"
        side = "up" if balance > 0 else "down"
        return f"volume {abs(balance):.0%} weighted to {side} days"
    if name == "MOMENTUM":
        return f"3-month return {values['MOMENTUM_63']:+.1%}"
    if name == "RSI":
        value = values["RSI_14"]
        note = " (overbought)" if value > 80 else " (oversold)" if value < 20 else ""
        return f"RSI {value:.0f}{note}"
    if name == "ADX":
        trend = {1: "trending up", -1: "trending down", 0: "no clear trend"}[sign]
        return f"ADX {values['ADX_14']:.0f}, {trend}"
    words = {
        "EMA": ("EMA rising", "EMA mixed", "EMA falling"),
        "MACD": ("MACD positive", "MACD flat", "MACD negative"),
        "BBANDS": ("upper Bollinger half", "mid Bollinger band", "lower Bollinger half"),
        "OBV": ("volume flow rising", "volume flow flat", "volume flow falling"),
        "SUPERTREND": ("Supertrend up", "Supertrend flat", "Supertrend down"),
        "ICHIMOKU": ("Ichimoku positive", "Ichimoku mixed", "Ichimoku negative"),
        "DONCHIAN": ("upper 20-day range", "mid 20-day range", "lower 20-day range"),
    }
    return words[name][1 - sign]


def read_technicals(bars: pd.DataFrame, sector: str | None) -> Technicals:
    """Raises ``InsufficientDataError`` when the bars are too few or give no defined values."""
    data = Bars.from_frame(bars)
    readings = {name: INDICATORS[name](data) for name in _indicator_names(sector)}
    values = {k: float(v) for r in readings.values() for k, v in r.values.items()}
    readings["VOLUME"] = _volume_balance(data.close, data.volume)
    readings["MOMENTUM"] = _momentum(data.close)
    values.update({**readings["VOLUME"].values, **readings["MOMENTUM"].values})
    long_average = _long_average(data.close)
    if long_average is not None:  # it joins the signals, so it moves the percentage
        readings["SMA200"] = long_average
        values.update(long_average.values)
    average_range = float(atr(data.high, data.low, data.close, 14)[-1])
    if not np.isfinite([*values.values(), average_range]).all() or average_range <= 0:
        raise InsufficientDataError("indicators are undefined on these bars")
    signals = [r.signal for r in readings.values() if r.signal is not None]
    strength = signal_strength(signals)
    trend: Trend = strength.direction
    phrases = [p for name, r in readings.items() if name != "SMA200" and (p := _phrase(name, r))]
    if long_average is None:
        phrases.append(f"no 200-day average: under {SMA_LENGTH} sessions")
    else:
        gap = data.close[-1] / long_average.values[SMA_KEY] - 1.0
        phrases.append(f"{abs(gap):.1%} {'above' if gap >= 0 else 'below'} the 200-day average")
    note = f" ({CLOSES_NOTE})" if bars.attrs.get(CLOSES_ONLY) else ""
    return Technicals(
        trend=trend,
        score=composite(signals),
        summary=f"{trend}: {', '.join(phrases)}{note}",
        atr=average_range,
        last_close=float(data.close[-1]),
        last_session=bars.index[-1].date().isoformat(),
        values=values,
        strength=strength,
    )


def trade_levels(anchor_close: float, atr: float, settings: Settings) -> TradeLevels | None:
    """Buy zone, stop and target around the last completed daily close."""
    # compute_bounds wants a snapshot; only the price and tick size affect the result. The
    # circuit limits are not used by it.
    snapshot = InstrumentSnapshot(
        ticker="NSE:SCAN",
        last_price=anchor_close,
        previous_close=anchor_close,
        lower_circuit=anchor_close,
        upper_circuit=anchor_close,
        tick_size=nse_tick_size(anchor_close),
        as_of=datetime.now(IST),
    )
    try:
        bounds = compute_bounds("BUY", snapshot, atr, settings)
    except ValueError:  # it rejects a negative stop: the range is too wide for the price
        return None
    if bounds.stop_loss <= 0:
        return None
    low, high = bounds.entry_zone
    return TradeLevels(
        buy_low=low,
        buy_high=high,
        target=bounds.target_price,
        stop=bounds.stop_loss,
        quantity=bounds.quantity,
    )


def buy_status(price: float, levels: TradeLevels) -> BuyStatus:
    if price <= levels.stop:
        return "Setup failed"
    if price < levels.buy_low:
        return "Below buy zone"
    return "In buy zone" if price <= levels.buy_high else "Wait for pullback"

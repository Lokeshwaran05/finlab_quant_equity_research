"""Rule-based trading strategies: when to buy, where the stop is and when to sell. No LLM.

They are for testing (see ``strategy_test``). Nothing here is connected to the agents or to orders.
Every rule buys first, because shares bought in the cash market cannot be sold short overnight.
A decision on bar *t* uses only what was known by then. When one bar touches both the stop and
the target, the stop is taken to have come first.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

import numpy as np
import numpy.typing as npt
import pandas as pd

from .indicators import Array, atr, ema, rolling_max, rolling_min, supertrend

Flags = npt.NDArray[np.bool_]
Counts = npt.NDArray[np.int64]
WARM_UP = 60  # bars before the first trade, so that every average has settled


@dataclass(frozen=True, slots=True)
class DailyBars:
    """One share's daily bars, adjusted for splits, oldest first."""

    open: Array
    high: Array
    low: Array
    close: Array
    volume: Array
    may_enter: Flags  # decided from earlier days only
    price_reset: Flags  # the day a split or bonus took effect
    month_day: Counts  # 1 on the first trading day of the month
    days_left: Counts  # trading days left in the month, 0 on the last; -1 if not known

    def __len__(self) -> int:
        return len(self.close)


@dataclass(frozen=True, slots=True)
class Trade:
    """Bought at bar ``entry`` and sold at bar ``exit``, both positions in the bars given."""

    entry: int
    exit: int
    entry_price: float
    exit_price: float
    reason: str


def _ride(
    bars: DailyBars, entry: int, stop: float, leave: Flags, limit: int | None = None
) -> Trade | None:
    """Buy at the open of ``entry``. Sell at the stop, or at the open after ``leave`` or ``limit``.

    None if the share only traded at one price that day: a locked share cannot be bought.
    """
    if not bars.may_enter[entry] or bars.high[entry] <= bars.low[entry]:
        return None
    price, last = float(bars.open[entry]), len(bars) - 1
    if stop >= price:
        return None
    for day in range(entry, len(bars)):
        if bars.open[day] <= stop:  # it opened below the stop
            return Trade(entry, day, price, float(bars.open[day]), "stop")
        if bars.low[day] <= stop:
            return Trade(entry, day, price, stop, "stop")
        if day < last and (leave[day] or (limit is not None and day - entry + 1 >= limit)):
            return Trade(entry, day + 1, price, float(bars.open[day + 1]), "rule")
    return Trade(entry, last, price, float(bars.close[last]), "data ended")


def _follow(
    bars: DailyBars, buy: Flags, leave: Flags, stop_atr: float, limit: int | None = None
) -> list[Trade]:
    """One position at a time: buy at the open after each ``buy`` close."""
    trades: list[Trade] = []
    unit = atr(bars.high, bars.low, bars.close)
    free = WARM_UP
    for day in np.flatnonzero(buy).tolist():
        if day < free or day + 1 >= len(bars):
            continue
        stop = float(bars.open[day + 1] - stop_atr * unit[day])
        trade = _ride(bars, day + 1, stop, leave, limit)
        if trade is not None:
            trades.append(trade)
            free = trade.exit
    return trades


def _before(values: Array) -> Array:
    """Each bar gets the value of the bar before it."""
    return np.concatenate(([np.nan], values[:-1]))


def range_breakout(bars: DailyBars) -> list[Trade]:
    """Close above the highest high of the 20 days before. Leave below the 10-day low."""
    if len(bars) <= WARM_UP:
        return []
    buy = bars.close > _before(rolling_max(bars.high, 20))
    leave = bars.close < _before(rolling_min(bars.low, 10))
    return _follow(bars, buy, leave, stop_atr=2.0, limit=60)


def supertrend_flip(bars: DailyBars) -> list[Trade]:
    """SuperTrend (10, 3) turns up. Leave when it turns down."""
    if len(bars) <= WARM_UP:
        return []
    up = supertrend(bars.high, bars.low, bars.close)[1] > 0
    turned = up & ~np.concatenate(([True], up[:-1]))
    return _follow(bars, turned, ~up, stop_atr=3.0)


def ema_ribbon(bars: DailyBars) -> list[Trade]:
    """EMA 9 above 21 above 50, newly in that order. Leave when 9 falls below 21."""
    if len(bars) <= WARM_UP:
        return []
    fast, middle, slow = (ema(bars.close, length) for length in (9, 21, 50))
    stacked = (fast > middle) & (middle > slow)
    fresh = stacked & ~np.concatenate(([True], stacked[:-1]))
    return _follow(bars, fresh, fast < middle, stop_atr=3.0)


def turn_of_month(bars: DailyBars) -> list[Trade]:
    """Buy at the close of the month's second-last trading day, sell at the close of the third."""
    trades = []
    for entry in np.flatnonzero(bars.days_left == 1).tolist():
        end = entry + 4  # the last day of the month and three days of the next
        whole = end < len(bars) and bars.month_day[end] == 3
        if entry >= WARM_UP and whole and bars.may_enter[entry]:
            price, sold = float(bars.close[entry]), float(bars.close[end])
            trades.append(Trade(entry, end, price, sold, "rule"))
    return trades


def snap_back(bars: DailyBars) -> list[Trade]:
    """Buy an open 0.5 to 1.5 ATR below yesterday's close, aiming for that close the same day.

    The stop is as far below the open as the target is above it. Otherwise sell at the close.
    """
    if len(bars) <= WARM_UP:
        return []
    unit, trades = atr(bars.high, bars.low, bars.close), []
    for day in range(WARM_UP, len(bars)):
        price, target = float(bars.open[day]), float(bars.close[day - 1])
        gap = target - price
        if not 0.5 * unit[day - 1] <= gap <= 1.5 * unit[day - 1]:
            continue
        if not bars.may_enter[day] or bars.price_reset[day] or bars.high[day] <= bars.low[day]:
            continue
        trades.append(_same_day(bars, day, price, stop=price - gap, target=target))
    return trades


def morning_breakout(bars: DailyBars) -> list[Trade]:
    """Buy once the price is 0.5 ATR above the open. Sell at the close, or 1 ATR lower.

    A stand-in for the opening-range breakout, for when only daily bars exist. A daily bar does
    not say whether its low came before the purchase, so such days count as stopped out.
    """
    if len(bars) <= WARM_UP:
        return []
    unit, trades = atr(bars.high, bars.low, bars.close), []
    for day in range(WARM_UP, len(bars)):
        price = float(bars.open[day] + 0.5 * unit[day - 1])
        if bars.may_enter[day] and bars.high[day] >= price:
            trades.append(_same_day(bars, day, price, stop=price - float(unit[day - 1])))
    return trades


def _same_day(
    bars: DailyBars, day: int, price: float, *, stop: float, target: float = np.inf
) -> Trade:
    if bars.low[day] <= stop:
        return Trade(day, day, price, stop, "stop")
    if bars.high[day] >= target:
        return Trade(day, day, price, target, "target")
    return Trade(day, day, price, float(bars.close[day]), "close")


DAILY_STRATEGIES: Mapping[str, Callable[[DailyBars], list[Trade]]] = MappingProxyType(
    {
        "Range breakout": range_breakout,
        "Turn of the month": turn_of_month,
        "Snap back": snap_back,
        "Morning breakout (daily stand-in)": morning_breakout,
        "SuperTrend": supertrend_flip,
        "EMA ribbon": ema_ribbon,
    }
)


# --------------------------------------------------------------------------- 15-minute bars


def _sessions(frame: pd.DataFrame) -> list[tuple[int, pd.DataFrame]]:
    """Each trading day's bars, with the position of its first bar in ``frame``."""
    days = pd.DatetimeIndex(frame.index).normalize()
    starts = np.flatnonzero(np.concatenate(([True], days[1:] != days[:-1])))
    ends = [*starts[1:], len(frame)]
    return [(int(a), frame.iloc[a:b]) for a, b in zip(starts, ends, strict=True)]


def _clock(session: pd.DataFrame) -> npt.NDArray[np.int64]:
    index = pd.DatetimeIndex(session.index)
    return np.asarray(index.hour * 100 + index.minute, dtype=np.int64)


def opening_range_breakout(frame: pd.DataFrame) -> list[Trade]:
    """First 15-minute close above the 9:15-9:45 high, before 13:00. Buy at the next open.

    The stop is the low of that first half hour. Otherwise sell at the day's last close.
    """
    trades = []
    for start, session in _sessions(frame):
        clock = _clock(session)
        o, h, low, c = (session[k].to_numpy(float) for k in ("open", "high", "low", "close"))
        if len(session) < 4 or list(clock[:2]) != [915, 930]:
            continue
        top, stop = h[:2].max(), float(low[:2].min())
        signals = np.flatnonzero((c > top) & (clock >= 945) & (clock < 1300)).tolist()
        if not signals or signals[0] + 1 >= len(session):
            continue
        entry = signals[0] + 1
        price = float(o[entry])
        if price <= stop:
            continue
        trade = Trade(start + entry, start + len(session) - 1, price, float(c[-1]), "close")
        for bar in range(entry, len(session)):
            if low[bar] <= stop:
                sold = min(stop, float(o[bar]))
                trade = Trade(start + entry, start + bar, price, sold, "stop")
                break
        trades.append(trade)
    return trades


def late_day_momentum(frame: pd.DataFrame) -> list[Trade]:
    """Up at least 1% on yesterday's close at 14:45: buy then, sell at the day's last close."""
    trades: list[Trade] = []
    yesterday = np.nan
    for start, session in _sessions(frame):
        clock = _clock(session)
        close = session["close"].to_numpy(float)
        at = np.flatnonzero(clock == 1445).tolist()
        if at and at[0] > 0 and close[at[0] - 1] >= 1.01 * yesterday:
            price = float(session["open"].iloc[at[0]])
            end = start + len(session) - 1
            trades.append(Trade(start + at[0], end, price, float(close[-1]), "close"))
        yesterday = close[-1]
    return trades


INTRADAY_STRATEGIES: Mapping[str, Callable[[pd.DataFrame], list[Trade]]] = MappingProxyType(
    {"Opening range breakout": opening_range_breakout, "Late-day momentum": late_day_momentum}
)

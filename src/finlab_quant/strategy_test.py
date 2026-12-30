"""How the strategies would have done on NSE prices, after costs. Not a forecast, and no orders.

Each trade is compared with the average share on the same list over the same time, because in a
rising market almost any rule that buys looks good. Turn of the month buys the whole list, so it is
compared with holding the list for as many ordinary days instead. Trades of one month move
together, so the likely range of an average comes from whole months, not from single trades.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .indicators import Array
from .market_data import read_timed_csv
from .nse_history import Universe
from .strategies import DAILY_STRATEGIES, INTRADAY_STRATEGIES, Trade

# Percent of the trade value for a purchase and its sale of about INR 1 lakh at a discount broker.
# Held overnight: securities transaction tax 0.1% twice, stamp duty, exchange fees, GST and the
# depository's charge. Same day: brokerage twice, transaction tax 0.025%, and the rest.
OVERNIGHT_COST, SAME_DAY_COST = 0.24, 0.085
SLIPPAGE = 0.05  # percent lost on each side by not getting the exact price
SLOTS = 10  # positions the example account can hold at once, a tenth of the money in each
AT_CLOSE = frozenset({"Turn of the month"})  # bought at the close; the others during the day
COMBINATION = ("Range breakout", "Turn of the month", "Snap back")
COLUMNS = [
    "strategy", "share", "entry_day", "exit_day", "entry_price", "exit_price", "reason",
    "net", "market", "turnover",
]  # fmt: skip


@dataclass(frozen=True, slots=True)
class Summary:
    """Percentages of the money in a trade, after costs."""

    trades: int
    won: float
    average_win: float
    average_loss: float
    average: float
    low: float  # the average is likely between these two (about 95%)
    high: float
    against_market: float
    against_low: float
    against_high: float
    first_half: float
    second_half: float
    against_halves: tuple[float, float]


@dataclass(frozen=True, slots=True)
class Account:
    """An example account: at most ten positions, each a tenth of its value when bought."""

    yearly: float  # percent, compounded
    worst_fall: float  # percent below an earlier high, valued at every day's close
    taken: int
    value: pd.Series[float]  # 1.0 at the start


def net_result(trade: Trade) -> float:
    cost = SAME_DAY_COST if trade.entry == trade.exit else OVERNIGHT_COST
    return (trade.exit_price / trade.entry_price - 1.0) * 100.0 - cost - 2 * SLIPPAGE


def run_daily(universe: Universe) -> pd.DataFrame:
    """Every trade of every daily strategy, one row each."""
    opens, closes = market_level(universe)
    first = int(np.flatnonzero(np.diff(closes) != 0)[0]) if len(closes) > 1 else 0
    growth = np.log(closes[-1] / closes[first]) / max(len(closes) - 1 - first, 1)  # a usual day
    rows = []
    for share, bars in universe.shares.items():
        at, turnover = universe.positions[share], universe.turnover[share]
        for name, rule in DAILY_STRATEGIES.items():
            for t in rule(bars):
                entry, sold = int(at[t.entry]), int(at[t.exit])
                if name in AT_CLOSE:
                    market = float(np.expm1(growth * (sold - entry)))
                else:
                    # Sold at an open only when a rule said so the evening before.
                    end = opens[sold] if t.reason == "rule" else closes[sold]
                    market = float(end / opens[entry] - 1.0)
                rows.append(
                    (name, share, universe.days[entry], universe.days[sold], t.entry_price,
                     t.exit_price, t.reason, net_result(t), market * 100.0,
                     turnover[t.entry])
                )  # fmt: skip
    return pd.DataFrame(rows, columns=COLUMNS)


def market_level(universe: Universe) -> tuple[Array, Array]:
    """The average listed share, as an index at every day's open and close."""
    size = len(universe.days)
    night, day, count = np.zeros(size), np.zeros(size), np.zeros(size)
    for share, bars in universe.shares.items():
        if len(bars) < 2:
            continue
        use = bars.may_enter[1:]
        at = universe.positions[share][1:][use]
        night[at] += (bars.open[1:] / bars.close[:-1] - 1.0)[use]
        day[at] += (bars.close[1:] / bars.open[1:] - 1.0)[use]
        count[at] += 1
    count = np.maximum(count, 1)
    closes = np.cumprod((1 + night / count) * (1 + day / count))
    opens = np.concatenate(([1.0], closes[:-1])) * (1 + night / count)
    return opens, closes


def run_intraday(folder: Path) -> pd.DataFrame:
    """The 15-minute strategies on ``NSE_*.csv`` files as BACKTEST mode uses them.

    There is no market comparison: the files hold only the shares someone chose to save.
    """
    rows = []
    for path in sorted(folder.glob("NSE_*.csv")):
        if path.name.endswith(".ticks.csv"):
            continue
        frame = read_timed_csv(path)
        days = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
        for name, rule in INTRADAY_STRATEGIES.items():
            for t in rule(frame):
                net = (t.exit_price / t.entry_price - 1.0) * 100.0 - SAME_DAY_COST - 2 * SLIPPAGE
                rows.append(
                    (name, path.stem[4:], days[t.entry], days[t.exit], t.entry_price,
                     t.exit_price, t.reason, net, np.nan, 0.0)
                )  # fmt: skip
    return pd.DataFrame(rows, columns=COLUMNS)


def summarise(trades: pd.DataFrame) -> Summary:
    net = trades["net"].to_numpy(float)
    months = trades["entry_day"].dt.strftime("%Y-%m").to_numpy()
    won = net > 0
    middle = trades["entry_day"].min() + (trades["entry_day"].max() - trades["entry_day"].min()) / 2
    early = (trades["entry_day"] < middle).to_numpy()
    average, low, high = likely_range(net, months)
    beyond = net - trades["market"].to_numpy(float)
    against = likely_range(beyond, months)
    return Summary(
        trades=len(net),
        won=float(won.mean() * 100),
        average_win=_mean(net[won]),
        average_loss=_mean(net[~won]),
        average=average,
        low=low,
        high=high,
        against_market=against[0],
        against_low=against[1],
        against_high=against[2],
        first_half=_mean(net[early]),
        second_half=_mean(net[~early]),
        against_halves=(_mean(beyond[early]), _mean(beyond[~early])),
    )


def _mean(values: Array) -> float:
    return float(values.mean()) if len(values) else float("nan")


def likely_range(values: Array, months: Sequence[str] | np.ndarray) -> tuple[float, float, float]:
    """The average and about 95% limits, treating each month as one observation."""
    average = float(values.mean())
    sums = pd.Series(values - average).groupby(np.asarray(months)).sum().to_numpy()
    if len(sums) < 2:
        return average, float("nan"), float("nan")
    error = float(np.sqrt((sums**2).sum() * len(sums) / (len(sums) - 1)) / len(values))
    return average, average - 2 * error, average + 2 * error


def account(trades: pd.DataFrame, universe: Universe, days: pd.DatetimeIndex) -> Account:
    """Follow the signals with ``SLOTS`` positions, the most traded shares first."""
    order = trades.sort_values(["entry_day", "turnover"], ascending=[True, False], kind="stable")
    busy: list[tuple[int, str]] = []
    change = np.zeros(len(days))
    offset = universe.days.get_loc(days[0])
    taken = 0
    value, valued = 1.0, 0  # the account after the first ``valued`` days
    for share, entry, sold, price, net in zip(
        order["share"],
        days.get_indexer(pd.DatetimeIndex(order["entry_day"])).tolist(),
        days.get_indexer(pd.DatetimeIndex(order["exit_day"])).tolist(),
        order["entry_price"], order["net"], strict=True,
    ):  # fmt: skip
        busy = [held for held in busy if held[0] >= entry]
        if len(busy) >= SLOTS or any(name == share for _, name in busy):
            continue
        busy.append((sold, share))
        taken += 1
        value += float(change[valued:entry].sum())
        valued = entry
        # What the position is worth at each close, then the result after costs.
        at = universe.positions[share] - offset
        held_at = (at >= entry) & (at < sold)
        path = np.append(universe.shares[share].close[held_at] / price - 1.0, net / 100.0)
        moves = np.diff(path, prepend=0.0) * max(value, 0.0) / SLOTS
        change[np.append(at[held_at], sold)] += moves
    return _measure(pd.Series(1.0 + np.cumsum(change), index=days), taken)


def market_account(universe: Universe, days: pd.DatetimeIndex) -> Account:
    """Always holding the average listed share, before costs."""
    closes = pd.Series(market_level(universe)[1], index=universe.days)[days]
    return _measure(closes / closes.iloc[0], 0)


def _measure(value: pd.Series[float], taken: int) -> Account:
    years = max((value.index[-1] - value.index[0]).days / 365.25, 1e-9)
    end = max(float(value.iloc[-1]), 0.0)
    peak = np.maximum(value.cummax(), 1.0)
    return Account(
        yearly=(end ** (1 / years) - 1) * 100,
        worst_fall=float((value / peak - 1).min() * 100),
        taken=taken,
        value=value,
    )


def combined(trades: pd.DataFrame, names: Sequence[str] = COMBINATION) -> pd.DataFrame:
    return trades[trades["strategy"].isin(names)]


def verdict(summary: Summary) -> str:
    """A plain reading that luck alone would rarely give, or an admission that it might."""
    if summary.trades < 100:
        return "too few trades"
    if summary.high < 0:
        return "loses money"
    if summary.low <= 0:
        return "not proven"
    if summary.first_half <= 0 or summary.second_half <= 0:
        return "only in one half"
    if not summary.against_low > 0:  # "not >", so that a missing comparison is no success
        return "no better than the market"
    if not min(summary.against_halves) > 0:
        return "beat the market in one half"
    return "held up"


def by_strategy(trades: pd.DataFrame) -> Mapping[str, pd.DataFrame]:
    return {str(name): rows for name, rows in trades.groupby("strategy", sort=False)}

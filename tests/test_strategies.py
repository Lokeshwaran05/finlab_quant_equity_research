"""Each strategy on bars built by hand, so the expected trade is known in advance."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from finlab_quant.market_calendar import IST
from finlab_quant.strategies import (
    DAILY_STRATEGIES,
    INTRADAY_STRATEGIES,
    DailyBars,
    Trade,
    late_day_momentum,
    morning_breakout,
    opening_range_breakout,
    range_breakout,
    snap_back,
    turn_of_month,
)


def flat(size: int = 100, price: float = 100.0) -> DailyBars:
    """A quiet share: every day opens and closes at ``price`` and moves 0.9 up and 1.1 down."""
    level = np.full(size, price)
    days_left = np.array([19 - i % 20 for i in range(size)])
    return DailyBars(
        open=level.copy(),
        high=level + 0.9,
        low=level - 1.1,
        close=level.copy(),
        volume=np.full(size, 1_000.0),
        may_enter=np.ones(size, dtype=bool),
        price_reset=np.zeros(size, dtype=bool),
        month_day=np.array([i % 20 + 1 for i in range(size)]),
        days_left=days_left,
    )


def put(bars: DailyBars, day: int, o: float, h: float, low: float, c: float) -> None:
    bars.open[day], bars.high[day], bars.low[day], bars.close[day] = o, h, low, c


def wandering(size: int = 400, seed: int = 7) -> DailyBars:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0005, 0.02, size)))
    opens = np.concatenate(([100.0], close[:-1])) * np.exp(rng.normal(0, 0.012, size))
    high = np.maximum(opens, close) * (1 + rng.uniform(0.001, 0.02, size))
    low = np.minimum(opens, close) * (1 - rng.uniform(0.001, 0.02, size))
    return replace(flat(size), open=opens, high=high, low=low, close=close)


def test_quiet_share_gives_only_calendar_trades() -> None:
    found = {name: len(rule(flat())) for name, rule in DAILY_STRATEGIES.items()}
    assert found.pop("Turn of the month") == 1  # bar 78; the one at 98 has no exit yet
    assert set(found.values()) == {0}


def test_range_breakout_buys_the_next_open_and_leaves_below_the_ten_day_low() -> None:
    bars = flat()
    for day in range(70, 80):
        put(bars, day, 110, 111, 109, 110)
    put(bars, 71, 112, 113, 111, 112)
    put(bars, 80, 109, 109.5, 108.4, 108.5)  # closes below the lows of the ten days before
    put(bars, 81, 108, 109, 107, 108)
    # The ATR is just over 2 when it buys at 112, so the stop at about 107 is never reached.
    assert range_breakout(bars)[0] == Trade(71, 81, 112.0, 108.0, "rule")


def test_range_breakout_stop_and_a_gap_through_the_stop() -> None:
    bars = flat()
    put(bars, 70, 100, 102, 99, 101.5)
    put(bars, 71, 101, 102, 80, 100)
    touched = range_breakout(bars)[0]
    assert touched.reason == "stop"
    assert touched.entry == touched.exit == 71
    assert 96 < touched.exit_price < 97.5  # 2 ATR of just over 2 below 101

    bars = flat()
    put(bars, 70, 100, 102, 99, 101.5)
    put(bars, 72, 90, 91, 89, 90)
    gapped = range_breakout(bars)[0]
    assert (gapped.exit, gapped.exit_price, gapped.reason) == (72, 90.0, "stop")


def test_locked_share_cannot_be_bought() -> None:
    bars = flat()
    put(bars, 70, 100, 102, 99, 101.5)
    put(bars, 71, 105, 105, 105, 105)
    assert 71 not in [t.entry for t in range_breakout(bars)]


def test_turn_of_month_holds_four_sessions_close_to_close() -> None:
    bars = flat()
    bars.close[78], bars.close[82] = 100, 104
    assert turn_of_month(bars) == [Trade(78, 82, 100.0, 104.0, "rule")]


def test_snap_back_target_stop_and_close() -> None:
    bars = flat()
    put(bars, 70, 98, 100.5, 97.5, 100)  # opens 2 lower, gets back to 100
    put(bars, 75, 98, 100.5, 95.5, 100)  # touches both, so the stop counts
    put(bars, 80, 98, 99, 97, 98.5)  # neither
    put(bars, 85, 90, 101, 89, 100)  # too far below to count
    trades = snap_back(bars)
    assert [(t.entry, t.exit_price, t.reason) for t in trades if t.entry < 81] == [
        (70, 100.0, "target"),
        (75, 96.0, "stop"),
        (80, 98.5, "close"),
    ]
    assert 85 not in [t.entry for t in trades]


def test_snap_back_ignores_the_day_of_a_split() -> None:
    bars = flat()
    put(bars, 70, 98, 100.5, 97.5, 100)
    bars.price_reset[70] = True
    assert snap_back(bars) == []


def test_morning_breakout_assumes_the_worst_order() -> None:
    bars = flat()
    put(bars, 70, 100, 105, 99.5, 104)
    put(bars, 80, 100, 105, 98, 104)
    good, bad = [t for t in morning_breakout(bars) if t.entry in (70, 80)]
    assert (good.entry_price, good.exit_price, good.reason) == (101.0, 104.0, "close")
    assert bad.reason == "stop"
    assert bad.exit_price < bad.entry_price


@pytest.mark.parametrize("name", DAILY_STRATEGIES)
def test_shares_outside_the_list_are_never_bought(name: str) -> None:
    bars = wandering()
    assert DAILY_STRATEGIES[name](bars)
    assert DAILY_STRATEGIES[name](replace(bars, may_enter=np.zeros(len(bars), dtype=bool))) == []


@pytest.mark.parametrize("name", DAILY_STRATEGIES)
def test_daily_rules_do_not_look_ahead(name: str) -> None:
    """Cutting off the future must not change any trade that was already over."""
    bars = wandering()
    everything = DAILY_STRATEGIES[name](bars)
    for size in range(120, 400, 13):
        cut = DailyBars(*(getattr(bars, f)[:size] for f in DailyBars.__slots__))
        finished = [t for t in DAILY_STRATEGIES[name](cut) if t.reason != "data ended"]
        assert finished == [t for t in everything if t.exit < size and t.reason != "data ended"]


@pytest.mark.parametrize("name", DAILY_STRATEGIES)
def test_trades_happen_at_prices_that_were_traded(name: str) -> None:
    for seed in range(5):
        bars = wandering(seed=seed)
        for t in DAILY_STRATEGIES[name](bars):
            assert bars.low[t.entry] <= t.entry_price <= bars.high[t.entry]
            assert bars.low[t.exit] <= t.exit_price <= bars.high[t.exit]
            assert t.entry <= t.exit


@pytest.mark.parametrize("name", DAILY_STRATEGIES)
def test_short_histories_are_fine(name: str) -> None:
    for size in (1, 5, 60, 61, 62):
        DAILY_STRATEGIES[name](flat(size))


# --------------------------------------------------------------------------- 15-minute bars


def quarter_hours(days: int = 2) -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [
            stamp
            for day in range(days)
            for stamp in pd.date_range(
                pd.Timestamp(2026, 12, 28 + day, 9, 15, tz=IST), periods=25, freq="15min"
            )
        ]
    )
    level = np.full(len(index), 100.0)
    return pd.DataFrame(
        {"open": level, "high": level + 1, "low": level - 1, "close": level, "volume": 1.0},
        index=index,
    )


def test_opening_range_breakout_to_the_close_and_to_the_stop() -> None:
    frame = quarter_hours()
    frame.iloc[4, [1, 3]] = 102, 101.5  # day one: 10:15 closes above the range
    frame.iloc[5:25, 2] = 100
    frame.iloc[5, 0] = 101.5
    frame.iloc[24, [1, 3]] = 104, 103
    frame.iloc[29, [1, 3]] = 102, 101.5  # day two: the same, then it falls
    frame.iloc[30, 0] = 101.5
    assert opening_range_breakout(frame) == [
        Trade(5, 24, 101.5, 103.0, "close"),
        Trade(30, 30, 101.5, 99.0, "stop"),  # the 9:15-9:45 low is touched at once
    ]


def test_opening_range_breakout_after_one_pm_is_too_late() -> None:
    frame = quarter_hours(1)
    frame.iloc[15, [1, 3]] = 102, 101.5  # the 13:00 bar
    assert opening_range_breakout(frame) == []


def test_late_day_momentum_needs_a_one_percent_gain() -> None:
    frame = quarter_hours()
    frame.iloc[25 + 21, 3] = 101.5  # the 14:30 bar of day two
    frame.iloc[25 + 22, 0] = 101.6
    frame.iloc[49, 3] = 102
    assert late_day_momentum(frame) == [Trade(47, 49, 101.6, 102.0, "close")]
    frame.iloc[25 + 21, 3] = 100.9
    assert late_day_momentum(frame) == []


@pytest.mark.parametrize("name", INTRADAY_STRATEGIES)
def test_intraday_rules_do_not_look_ahead(name: str) -> None:
    rng = np.random.default_rng(3)
    frame = quarter_hours(3)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0008, 0.004, len(frame))))
    frame["close"], frame["open"] = close, np.concatenate(([100.0], close[:-1]))
    frame["high"] = frame[["open", "close"]].max(axis=1) + 0.1
    frame["low"] = frame[["open", "close"]].min(axis=1) - 0.1
    everything = INTRADAY_STRATEGIES[name](frame)
    whole_days = INTRADAY_STRATEGIES[name](frame.iloc[:50])
    assert whole_days == [t for t in everything if t.exit < 50]

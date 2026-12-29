"""NSE/BSE cash-market session rules, in IST."""

from __future__ import annotations

import json
from datetime import date, datetime, time
from importlib import resources
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(IST)


class CalendarUnavailableError(LookupError):
    """No holiday list is loaded for the requested year."""


class MarketCalendar:
    def __init__(
        self,
        *,
        open_time: time = time(9, 15),
        close_time: time = time(15, 30),
        holidays: dict[int, frozenset[date]] | None = None,
    ) -> None:
        self.open_time = open_time
        self.close_time = close_time
        self._holidays = holidays if holidays is not None else _bundled_holidays()

    def is_trading_day(self, day: date) -> bool:
        """Raises rather than guesses when the year's holiday list is missing."""
        if day.weekday() >= 5:
            return False
        if day.year not in self._holidays:
            raise CalendarUnavailableError(
                f"no NSE holiday list for {day.year}; update data/nse_holidays.json"
            )
        return day not in self._holidays[day.year]

    def is_open(self, moment: datetime) -> bool:
        local = moment.astimezone(IST)
        return (
            self.is_trading_day(local.date()) and self.open_time <= local.time() < self.close_time
        )


def _bundled_holidays() -> dict[int, frozenset[date]]:
    raw = resources.files("finlab_quant").joinpath("data/nse_holidays.json").read_text("utf-8")
    return {
        int(year): frozenset(date.fromisoformat(d) for d in days)
        for year, days in json.loads(raw)["holidays"].items()
    }

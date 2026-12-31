"""Live prices: where each came from, how old it is, and whether it is fresh enough to use.

NSE's quote is tried first, then Tickertape's. During market hours a quote must be from today and
at most five minutes old, or it is refused and the next source is tried; with none left the row
says "Data incomplete" rather than show an old price as current. Outside market hours the last
trade of the latest session is used and labelled as such, and buy statuses are not computed
from it. At scan time each price is compared with the other source when both are connected.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from finlab_quant.market_calendar import IST, CalendarUnavailableError, MarketCalendar

from .mcp_tools import Server, ToolError, Tools
from .models import QuoteSource
from .tickertape import tickertape_quote, tickertape_quotes

MAX_QUOTE_AGE = timedelta(minutes=5)  # during market hours
MAX_CLOSED_AGE = timedelta(days=5)  # outside them: the latest session, across a long weekend
CLOCK_SLACK = timedelta(minutes=1)  # a quote this far ahead of our clock is still accepted
CROSS_CHECK_GAP = 0.01
DEFAULT_CALENDAR = MarketCalendar()
SERVERS: dict[QuoteSource, Server] = {"NSE": "live", "Tickertape": "tickertape"}


@dataclass(frozen=True, slots=True)
class Quote:
    price: float
    at: datetime  # the trade's own time, in IST
    source: QuoteSource
    market_open: bool  # whether the market was open when it was fetched

    @property
    def stamp(self) -> str:
        """IST without an offset, as NSE writes it."""
        return self.at.strftime("%Y-%m-%d %H:%M:%S")

    def fields(self, now: datetime) -> dict[str, Any]:
        """What a scan row records about this price."""
        return {
            "price": self.price,
            "price_time": self.stamp,
            "price_source": self.source,
            "price_age_seconds": max(0, round((now - self.at).total_seconds())),
            "market_closed": not self.market_open,
        }


def session_open(now: datetime, calendar: MarketCalendar | None = None) -> bool:
    try:
        return (calendar or DEFAULT_CALENDAR).is_open(now)
    except CalendarUnavailableError:
        return False


async def live_quote(
    tools: Tools, symbol: str, now: datetime, calendar: MarketCalendar | None = None
) -> Quote:
    """The freshest usable quote, from NSE, else Tickertape. Raises when neither has one."""
    market_open = getattr(tools, "replay", False) or session_open(now, calendar)
    refused = []
    for source, server in SERVERS.items():
        if not tools.available(server):
            continue
        try:
            return await _quote(tools, source, symbol, now, market_open)
        except ToolError as exc:
            refused.append(f"{source}: {exc}")
    if not refused:
        raise ToolError("neither the live MCP server nor Tickertape is connected")
    raise ToolError("; ".join(refused))


async def live_quotes(
    tools: Tools, symbols: Sequence[str], now: datetime, calendar: MarketCalendar | None = None
) -> dict[str, Quote | str]:
    """Like ``live_quote`` for many stocks: NSE one by one, then Tickertape in one call for the
    rest. Each symbol gets a quote, or the reason it has none."""
    market_open = getattr(tools, "replay", False) or session_open(now, calendar)
    out: dict[str, Quote | str] = {}
    refused: dict[str, list[str]] = {s: [] for s in symbols}
    if tools.available("live"):
        tried = await asyncio.gather(
            *(_quote(tools, "NSE", s, now, market_open) for s in symbols), return_exceptions=True
        )
        for symbol, answer in zip(symbols, tried, strict=True):
            if isinstance(answer, Quote):
                out[symbol] = answer
            elif isinstance(answer, ToolError):
                refused[symbol].append(f"NSE: {answer}")
            else:
                raise answer
    rest = [s for s in symbols if s not in out]
    if rest and tools.available("tickertape"):
        try:
            prices = await tickertape_quotes(tools, rest)
        except ToolError as exc:
            prices = dict.fromkeys(rest, str(exc))
        for symbol in rest:
            got = prices.get(symbol, "no quote")
            if isinstance(got, str):
                refused[symbol].append(f"Tickertape: {got}")
                continue
            try:
                _check_fresh(got[1], now, market_open)
            except ToolError as exc:
                refused[symbol].append(f"Tickertape: {exc}")
                continue
            out[symbol] = Quote(
                price=got[0], at=got[1], source="Tickertape", market_open=market_open
            )
    for symbol in symbols:
        if symbol not in out:
            out[symbol] = "; ".join(refused[symbol]) or (
                "neither the live MCP server nor Tickertape is connected"
            )
    return out


async def cross_check(tools: Tools, symbol: str, quote: Quote, now: datetime) -> str | None:
    """A note when the other source's fresh price differs by more than 1%; None otherwise."""
    other: QuoteSource = "Tickertape" if quote.source == "NSE" else "NSE"
    try:
        second = await _quote(tools, other, symbol, now, quote.market_open)
    except ToolError:
        return None  # not connected, or no fresh price: nothing to compare
    gap = second.price / quote.price - 1.0
    if abs(gap) <= CROSS_CHECK_GAP:
        return None
    return f"{other} shows ₹{second.price:,.2f}, {abs(gap):.1%} {'above' if gap > 0 else 'below'}"


async def _quote(
    tools: Tools, source: QuoteSource, symbol: str, now: datetime, market_open: bool
) -> Quote:
    if not tools.available(SERVERS[source]):
        raise ToolError("not connected")
    price, at = await (
        _nse_quote(tools, symbol) if source == "NSE" else tickertape_quote(tools, symbol)
    )
    _check_fresh(at, now, market_open)
    return Quote(price=price, at=at, source=source, market_open=market_open)


def _check_fresh(at: datetime, now: datetime, market_open: bool) -> None:
    age = now - at
    if age < -CLOCK_SLACK:
        raise ToolError(f"the quote is timed {at:%H:%M}, ahead of the clock")
    if market_open:
        if at.astimezone(IST).date() != now.astimezone(IST).date():
            raise ToolError(f"the quote is from {at:%d %b}, not today")
        if age > MAX_QUOTE_AGE:
            raise ToolError(f"the quote is {round(age.total_seconds() / 60)} min old")
    elif age > MAX_CLOSED_AGE:
        raise ToolError(f"the quote is from {at:%d %b}")


async def _nse_quote(tools: Tools, symbol: str) -> tuple[float, datetime]:
    reply = await tools.call("live", "cm_get_stock_quote", {"symbol": symbol})
    try:
        stock = reply["stock"]
        price = float(stock["lastTradedPrice"])
        if stock["symbol"] != symbol or not (math.isfinite(price) and price > 0):
            raise ToolError("the quote has no usable price")
        stamp = datetime.fromisoformat(str(stock["latestTimestamp"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ToolError("the quote is malformed or has no time") from None
    return price, stamp if stamp.tzinfo else stamp.replace(tzinfo=IST)

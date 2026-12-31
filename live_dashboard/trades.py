"""Buy setups followed as paper trades on the day of their scan. No order is ever placed.

A trade starts only when a person presses Buy on a scan row: a scan never starts one by itself.
It moves only on live prices stamped after that. Exits are booked at the signal's own target and
stop, or at the live price when a person presses Exit. Days the dashboard missed are settled from
the daily bar: NSE's, or without the history server, one made from the prices Tickertape recorded
that day.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST, CalendarUnavailableError, MarketCalendar

from .mcp_tools import ToolError, Tools, open_tools
from .models import Emit, ExitReason, PaperTrade, ScanResult, TradeStatus
from .quotes import live_quote
from .store import ScanStore
from .technicals import SERIES
from .tickertape import day_prices

log = logging.getLogger(__name__)

UNSETTLED: tuple[TradeStatus, ...] = ("Waiting", "Open")
CLOSED: tuple[TradeStatus, ...] = ("Target hit", "Stop hit", "Closed at close", "Exited")
# A price this close to the end of the session stands for the close.
CLOSE_TOLERANCE = timedelta(minutes=5)
# Longer than the slowest check (SCAN_TRACK_SECONDS is at most 15 minutes) plus a missed one.
WATCH_GAP = timedelta(minutes=20)
PAST_RETRY = timedelta(minutes=15)  # between tries for a daily bar of an earlier day


# --------------------------------------------------------------------------- recording


class TradeRefused(ValueError):
    """Why a row cannot be followed as a paper trade; shown to the person as it is."""


def trade_from(result: ScanResult, symbol: str, started_at: datetime) -> PaperTrade:
    """A waiting trade for one row of today's live scan, started now by a person."""
    if result.mode != "live":
        raise TradeRefused("sample scans are not followed as paper trades")
    day = result.as_of.astimezone(IST).date()
    if started_at.astimezone(IST).date() != day:
        raise TradeRefused("buy levels hold only on the day of their scan; run a new scan")
    row = next((r for r in result.rows if r.symbol == symbol), None)
    if row is None:
        raise TradeRefused(f"{symbol} is not in the latest live scan")
    if row.levels is None or row.levels.quantity <= 0:
        raise TradeRefused(f"{symbol} has no buy setup in this scan")
    return PaperTrade(
        id=f"{day.isoformat()}:{row.symbol}",
        mode="live",
        symbol=row.symbol,
        name=row.name,
        sector=row.sector,
        kind=row.kind,
        signal_summary=row.catalyst.summary,
        scan_run_id=result.run_id,
        scan_date=day,
        # Only prices after the click count: the trade did not exist before it.
        scanned_at=started_at,
        levels=row.levels,
        quantity=row.levels.quantity,
    )


# --------------------------------------------------------------------------- storage


class TradeBook:
    """The live trades, in the dashboard's database."""

    def __init__(self, settings: Settings) -> None:
        self._store = ScanStore(settings)

    def load(self) -> list[PaperTrade]:
        return self._store.trades()

    async def add(self, trades: Iterable[PaperTrade]) -> int:
        """Keeps the first trade per symbol and scan date. Returns how many were new."""
        return self._store.add_trades(trades)

    async def update(self, changed: Iterable[PaperTrade]) -> None:
        self._store.update_trades(changed, UNSETTLED)


# --------------------------------------------------------------------------- transitions


@dataclass(frozen=True, slots=True)
class Session:
    opens: time = time(9, 15)
    closes: time = time(15, 30)

    def start(self, day: date) -> datetime:
        return datetime.combine(day, self.opens, IST)

    def end(self, day: date) -> datetime:
        return datetime.combine(day, self.closes, IST)


def _money(value: float) -> float:
    return round(value, 2)


def close_trade(
    trade: PaperTrade,
    status: TradeStatus,
    reason: ExitReason,
    price: float,
    at: datetime,
    cost_bps_per_side: float,
) -> PaperTrade:
    """Book the exit of an open trade, with its P&L and charges."""
    if trade.entry_price is None:
        raise ValueError(f"{trade.id} was never entered")
    gross = _money((price - trade.entry_price) * trade.quantity)
    notional = (trade.entry_price + price) * trade.quantity
    charges = _money(cost_bps_per_side / 10_000 * notional)
    return trade.model_copy(
        update={
            "status": status,
            "exit_reason": reason,
            "exit_price": price,
            "exit_time": at,
            "gross_pnl": gross,
            "charges": charges,
            "net_pnl": _money(gross - charges),
        }
    )


def apply_price(
    trade: PaperTrade, price: float, at: datetime, session: Session, cost_bps: float
) -> PaperTrade:
    """Move a trade on one live price. Prices from before the scan or outside the day's session
    change nothing."""
    day = trade.scan_date
    if (
        trade.status not in UNSETTLED
        or at <= trade.scanned_at
        or not session.start(day) <= at <= session.end(day)
        or (trade.entry_time is not None and at < trade.entry_time)
        or (trade.last_seen is not None and at < trade.last_seen)
    ):
        return trade
    update: dict[str, Any] = {"last_seen": at, "last_price": price}
    gap = trade.last_seen is not None and at - trade.last_seen > WATCH_GAP
    if trade.entry_time is not None and gap:
        update["watch_gap"] = True
    seen = trade.model_copy(update=update)
    levels = trade.levels
    if trade.status == "Waiting":
        if price <= levels.stop:
            return seen.model_copy(update={"status": "Not entered"})
        if levels.buy_low <= price <= levels.buy_high:
            return seen.model_copy(
                update={"status": "Open", "entry_price": price, "entry_time": at}
            )
        return seen
    if price >= levels.target:
        return close_trade(seen, "Target hit", "target", levels.target, at, cost_bps)
    if price <= levels.stop:
        return close_trade(seen, "Stop hit", "stop", levels.stop, at, cost_bps)
    return seen


def exit_now(
    trade: PaperTrade, price: float, at: datetime, session: Session, cost_bps: float
) -> PaperTrade:
    """Close an open trade because a person asked to, at the newest price known. If that price
    already reached the target or the stop, the trade ends there as it would have by itself."""
    moved = apply_price(trade, price, at, session, cost_bps)
    if moved.status != "Open":
        return moved
    if moved.last_seen is not None and moved.last_price is not None:
        price, at = moved.last_price, moved.last_seen  # never a price older than one seen before
    return close_trade(moved, "Exited", "person", price, at, cost_bps)


@dataclass(frozen=True, slots=True)
class DayBar:
    high: float
    low: float
    close: float


def settle_past(
    trade: PaperTrade, bar: DayBar | None, session: Session, cost_bps: float
) -> PaperTrade:
    """A trade of an earlier day. Without the day's bar an open trade stays open."""
    end = session.end(trade.scan_date)
    if trade.status == "Waiting":
        status: TradeStatus = "Not tracked" if trade.scanned_at < end else "Not entered"
        return trade.model_copy(update={"status": status})
    if trade.status != "Open" or bar is None:
        return trade
    # If prices were watched up to the close, neither level was reached: the bar's high and low
    # may come from before the entry. Otherwise the bar is all there is.
    watched = (
        not trade.watch_gap
        and trade.last_seen is not None
        and trade.last_seen >= end - CLOSE_TOLERANCE
    )
    if not watched:
        # With both levels inside one bar the order is unknown: count the stop.
        if bar.low <= trade.levels.stop:
            return close_trade(trade, "Stop hit", "stop", trade.levels.stop, end, cost_bps)
        if bar.high >= trade.levels.target:
            return close_trade(trade, "Target hit", "target", trade.levels.target, end, cost_bps)
    return close_trade(trade, "Closed at close", "close", bar.close, end, cost_bps)


# --------------------------------------------------------------------------- market data


def quote_time(stamp: str | None) -> datetime | None:
    """The quote's own timestamp. The server writes IST without an offset."""
    try:
        at = datetime.fromisoformat(stamp or "")
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=IST)


async def day_bar(tools: Tools, symbol: str, day: date) -> DayBar | None:
    """The daily bar of ``day``, or None if the history server does not have it yet."""
    reply = await tools.call(
        "history",
        "get_stock_history",
        {"symbol": symbol, "months": 1, "endDate": day.isoformat()},
    )
    found: dict[str, Any] = {}
    try:
        for row in reply["data"]:
            if (
                row["date"] == day.isoformat()
                and row["symbol"] == symbol
                and row["series"] in SERIES
                and (not found or row["series"] == "EQ")
            ):
                found = row
        if not found:
            return None
        high, low, close = (float(found[name]) for name in ("high", "low", "close"))
    except (KeyError, TypeError, ValueError):
        raise ToolError("the daily bar is malformed") from None
    if not all(math.isfinite(v) and v > 0 for v in (high, low, close)) or not low <= close <= high:
        raise ToolError("the daily bar has no usable prices")
    return DayBar(high, low, close)


async def tickertape_bar(tools: Tools, symbol: str, day: date, today: date) -> DayBar | None:
    """The day's high, low and close from Tickertape's recorded prices, for use without the
    history server. Its points are minute or hour closes, so the range can be a little narrow."""
    prices = await day_prices(tools, symbol, day, today)
    if not prices:
        return None
    return DayBar(max(prices), min(prices), prices[-1])


# --------------------------------------------------------------------------- tracker

Connect = Callable[[Settings, Emit], AbstractAsyncContextManager[Tools]]


def _discard(*_: Any, **__: Any) -> None:
    """Tracking is not part of a run, so its tool calls are not shown."""


class Tracker:
    """One ``tick`` moves every unsettled trade as far as the data at that moment allows."""

    def __init__(
        self,
        settings: Settings,
        book: TradeBook,
        *,
        connect: Connect = open_tools,
        calendar: MarketCalendar | None = None,
    ) -> None:
        self.settings, self.book = settings, book
        self.last_check: datetime | None = None
        self._connect = connect
        self._calendar = calendar or MarketCalendar(
            open_time=settings.market_open, close_time=settings.market_close
        )
        self._session = Session(settings.market_open, settings.market_close)
        self._past_tried: datetime | None = None

    def market_open(self, now: datetime) -> bool:
        try:
            return self._calendar.is_open(now)
        except CalendarUnavailableError:
            return False

    async def exit(self, tools: Tools, trade: PaperTrade, now: datetime) -> PaperTrade:
        """End one trade now because a person asked to. Returns it as saved: if a check settled it
        in the meantime, that result stands."""
        if trade.status == "Waiting":
            ended = trade.model_copy(update={"status": "Cancelled"})
        else:
            if trade.scan_date != now.astimezone(IST).date() or not self.market_open(now):
                raise TradeRefused(
                    "the market is closed: this trade is settled by itself at its day's prices"
                )
            try:
                quote = await live_quote(tools, trade.symbol, now, self._calendar)
            except ToolError as exc:
                log.warning("paper trades: no live price for %s: %s", trade.symbol, exc)
                raise TradeRefused("there is no live price right now: try again shortly") from None
            if quote.at is None:
                raise TradeRefused("there is no live price right now: try again shortly")
            cost = self.settings.sim_cost_bps_per_side
            ended = exit_now(trade, quote.price, quote.at, self._session, cost)
        await self.book.update([ended])
        return next(t for t in self.book.load() if t.id == trade.id)

    def can_trade(self, trade: PaperTrade) -> bool:
        """False if no session is left after the scan."""
        try:
            trading_day = self._calendar.is_trading_day(trade.scan_date)
        except CalendarUnavailableError as exc:
            log.warning("paper trades: %s", exc)
            return True
        return trading_day and trade.scanned_at < self._session.end(trade.scan_date)

    async def tick(self, now: datetime) -> None:
        now = now.astimezone(IST)
        today = now.date()
        cost = self.settings.sim_cost_bps_per_side
        changed: dict[str, PaperTrade] = {}
        quoting: list[PaperTrade] = []
        past: list[PaperTrade] = []
        for trade in self.book.load():
            if trade.status not in UNSETTLED:
                continue
            if trade.scan_date < today:
                if trade.status == "Waiting":
                    changed[trade.id] = settle_past(trade, None, self._session, cost)
                else:
                    past.append(trade)
                continue
            over = now >= self._session.end(today) or not self.can_trade(trade)
            if over and trade.status == "Waiting":
                changed[trade.id] = trade.model_copy(update={"status": "Not entered"})
            elif over or self.market_open(now):
                quoting.append(trade)

        if past and self._past_tried and now - self._past_tried < PAST_RETRY:
            past = []
        if quoting or past:
            closing = now >= self._session.end(today)
            unused: dict[str, Any] = {}
            if not quoting:  # live prices are not needed; Tickertape gives bars without history
                unused["nse_live_mcp_url"] = None
                if self.settings.nse_mcp_url is not None:
                    unused["tickertape_mcp_url"] = None
            if not (past or closing):
                unused["nse_mcp_url"] = None
            async with self._connect(self.settings.model_copy(update=unused), _discard) as tools:
                for trade in quoting:
                    changed[trade.id] = await self._follow(tools, trade, closing, now)
                if past:
                    self._past_tried = now
                    for trade in past:
                        bar = await self._bar(tools, trade, today)
                        changed[trade.id] = settle_past(trade, bar, self._session, cost)
            self.last_check = now
        if changed:
            await self.book.update(changed.values())

    async def _follow(
        self, tools: Tools, trade: PaperTrade, closing: bool, now: datetime
    ) -> PaperTrade:
        """A trade of today: apply the live price, and after the close, book the close. A stale
        price is refused by ``live_quote``, so it never moves a trade."""
        cost = self.settings.sim_cost_bps_per_side
        today = now.astimezone(IST).date()
        price, at = None, None
        try:
            quote = await live_quote(tools, trade.symbol, now, self._calendar)
            price, at = quote.price, quote.at
        except ToolError as exc:
            log.warning("paper trades: no live price for %s: %s", trade.symbol, exc)
        if price is not None and at is not None:
            trade = apply_price(trade, price, at, self._session, cost)
        if not closing or trade.status != "Open":
            return trade
        end = self._session.end(trade.scan_date)
        bar = await self._bar(tools, trade, today)
        if bar is not None:
            # A gap in watching means a level may have been passed: judge it as a missed day.
            return settle_past(trade, bar, self._session, cost)
        if trade.watch_gap:
            return trade  # only the day's bar can settle it: try again
        if (
            price is not None
            and at is not None
            and at.date() == trade.scan_date
            and at >= end - CLOSE_TOLERANCE
            and at > trade.scanned_at
        ):
            return close_trade(trade, "Closed at close", "close", price, end, cost)
        return trade  # no closing price yet: try again

    async def _bar(self, tools: Tools, trade: PaperTrade, today: date) -> DayBar | None:
        try:
            if tools.available("history"):
                return await day_bar(tools, trade.symbol, trade.scan_date)
            if tools.available("tickertape"):
                return await tickertape_bar(tools, trade.symbol, trade.scan_date, today)
            return None
        except ToolError as exc:
            log.warning("paper trades: no daily bar for %s: %s", trade.symbol, exc)
            return None

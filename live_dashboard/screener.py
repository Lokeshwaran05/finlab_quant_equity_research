"""Agent 2: the numbers behind each stock with news. Fixed rules only, no LLM."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable
from datetime import date, datetime, timedelta
from typing import TypeVar

from finlab_quant.config import Settings
from finlab_quant.indicators import InsufficientDataError
from finlab_quant.market_calendar import IST, MarketCalendar

from .fundamentals import judge, read_fundamentals
from .mcp_tools import ToolError, Tools
from .models import (
    BuyStatus,
    Catalyst,
    Check,
    Emit,
    Fundamentals,
    FundamentalView,
    Quality,
    ScanRow,
    SetupCheck,
    Technicals,
    TrackedStock,
    TradeLevels,
)
from .quotes import Quote, cross_check, live_quote
from .technicals import (
    below_long_average,
    buy_status,
    daily_bars,
    read_technicals,
    trade_levels,
)

T = TypeVar("T")

MAX_VALUATION_AGE = timedelta(days=7)
TICKERTAPE_SECTOR = "Tickertape sector average"
BROAD_INDEX = "Nifty 500"  # used when no sector index is close; the row shows which was used
KIND_INDEX = {
    "BANK": "Nifty Bank",
    "NBFC": "Nifty NBFC",
    "OTHER_FINANCIAL": "Nifty Financial Services Ex-Bank",
}
SECTOR_INDEX = {
    "Automobile and Auto Components": "Nifty Auto",
    "Capital Goods": "Nifty Capital Goods",
    "Chemicals": "Nifty Chemicals",
    "Construction": "Nifty Construction",
    "Construction Materials": "Nifty Cement",
    "Consumer Durables": "Nifty Consumer Durables",
    "Consumer Services": "Nifty Consumer Services",
    "Fast Moving Consumer Goods": "Nifty FMCG",
    "Healthcare": "Nifty Healthcare Index",
    "Information Technology": "Nifty IT",
    "Media, Entertainment & Publication": "Nifty Media",
    "Metals & Mining": "Nifty Metal",
    "Oil, Gas & Consumable Fuels": "Nifty Oil & Gas",
    "Power": "Nifty Power",
    "Realty": "Nifty Realty",
    "Services": "Nifty Commercial & Transport Services",
    "Telecommunication": "Nifty Telecommunications",
}


async def _sector_pe(tools: Tools, index: str, as_of: datetime) -> float:
    """The index P/E of the last session before the scan date."""
    cutoff = as_of.astimezone(IST).date() - timedelta(days=1)
    reply = await tools.call(
        "history",
        "get_index_valuation",
        {"indexName": index, "months": 1, "date": cutoff.isoformat()},
    )
    try:
        day = date.fromisoformat(reply["date"])
        pe = float(reply["pe"]["current"])
    except (KeyError, TypeError, ValueError):
        raise ToolError("the index valuation is malformed") from None
    if not timedelta(0) <= cutoff - day <= MAX_VALUATION_AGE:
        raise ToolError(f"the index valuation is from {day}")
    if not (math.isfinite(pe) and pe > 0):
        raise ToolError("the index has no usable P/E")
    return pe


async def _no_value() -> None:
    return None


async def _technicals(tools: Tools, stock: TrackedStock, as_of: datetime) -> Technicals:
    return read_technicals(await daily_bars(tools, stock.symbol, as_of), stock.sector)


async def _attempt(work: Awaitable[T], what: str, symbol: str, emit: Emit) -> T | None:
    try:
        return await work
    except Exception as exc:  # one missing input must not lose the rest of the row
        safe = isinstance(exc, ToolError | InsufficientDataError)
        reason = str(exc) if safe else type(exc).__name__
        emit("agent2", f"{symbol}: no {what}: {reason}", level="warning")
        return None


def _telling(view: FundamentalView, lead: Quality | None) -> list[Check]:
    """Up to three checks that best explain the row, always with any promoter pledge."""
    if lead is None:  # mixed: show both sides
        good = [c for c in view.checks if c.quality == "good"][:2]
        bad = [c for c in view.checks if c.quality == "bad"][:2]
        picked = good + bad
    else:
        picked = [c for c in view.checks if c.quality == lead]
    picked = (picked or list(view.checks))[:3]
    picked += [c for c in view.checks if c.metric == "Promoter pledge" and c not in picked]
    return picked


def _why(stock: TrackedStock, catalyst: Catalyst, view: FundamentalView) -> str:
    positive = catalyst.signal == "Positive"
    news = catalyst.summary.strip().rstrip(".")
    lead: Quality | None = None
    if view.verdict == "Incomplete":
        prefix = "Good news:" if positive else "Bad news:"
    elif view.verdict == "Good" and positive:
        prefix, lead = "Good:", "good"
    elif view.verdict == "Weak" or (not positive and view.verdict != "Good"):
        prefix, lead = "Bad:", "bad"
    else:
        prefix = "Mixed:"
    facts = "; ".join(c.text for c in _telling(view, lead))
    if view.verdict == "Incomplete":
        unjudged = f"fundamentals not fully judged, missing {', '.join(view.missing)}"
        facts = f"{unjudged}; {facts}" if facts else unjudged
    if stock.kind in ("BANK", "NBFC"):
        note = f"debt/equity is not used for {'a bank' if stock.kind == 'BANK' else 'an NBFC'}"
        facts = f"{facts}; {note}" if facts else note
    text = f"{prefix} {news}."
    return f"{text} {facts[0].upper()}{facts[1:]}." if facts else text


def _exception_note(stock: TrackedStock) -> str | None:
    if stock.kind in ("BANK", "NBFC"):
        name = "a bank" if stock.kind == "BANK" else "an NBFC"
        return f"{stock.symbol} is {name}: GNPA and NIM used, debt/equity skipped"
    if stock.kind == "OTHER_FINANCIAL":
        return f"{stock.symbol} is a financial company: ROCE and debt/equity skipped"
    return None


async def run_agent2(
    stock: TrackedStock,
    catalyst: Catalyst,
    tools: Tools,
    settings: Settings,
    as_of: datetime,
    emit: Emit,
) -> ScanRow:
    symbol = stock.symbol
    if note := _exception_note(stock):
        emit("agent2", note)
    index = KIND_INDEX.get(stock.kind) or SECTOR_INDEX.get(stock.sector or "", BROAD_INDEX)
    # Without the history server, Tickertape's sector average stands in for the index P/E.
    nse_valuation = tools.available("history") or not tools.available("tickertape")
    quote, technicals, fundamentals, sector_pe = await asyncio.gather(
        _attempt(live_quote(tools, symbol, as_of, _calendar(settings)), "live price", symbol, emit),
        _attempt(_technicals(tools, stock, as_of), "technicals", symbol, emit),
        _attempt(read_fundamentals(tools, symbol, settings), "fundamentals", symbol, emit),
        _attempt(_sector_pe(tools, index, as_of), "sector P/E", symbol, emit)
        if nse_valuation
        else _no_value(),
    )
    fundamentals = fundamentals or Fundamentals()
    sector_index: str | None = index
    if sector_pe is None and not nse_valuation:
        average = fundamentals.sector_pe
        sector_pe = average if average is not None and average > 0 else None
        sector_index = TICKERTAPE_SECTOR if sector_pe is not None else None
        if sector_pe is None:
            emit("agent2", f"{symbol}: no sector P/E: Tickertape gave none", level="warning")
    view = judge(stock.kind, fundamentals, sector_pe)
    price = quote.price if quote else None
    note = await cross_check(tools, symbol, quote, as_of) if quote else None
    if note:
        emit("agent2", f"{symbol}: prices disagree: {note}", level="warning")

    levels: TradeLevels | None = None
    status: BuyStatus = "No buy setup"
    checks = _setup_checks(catalyst, view, technicals)
    failed = [c.name for c in checks if c.result == "Failed"]
    if failed:
        emit("agent2", f"{symbol}: no buy setup: failed {', '.join(failed)}")
    else:
        if view.verdict == "Incomplete" or quote is None or technicals is None:
            status = "Data incomplete"
        elif levels := trade_levels(technicals.last_close, technicals.atr, settings):
            status = buy_status_for(quote, levels)
    checks.append(_levels_check(failed, status, price, levels))

    emit(
        "agent2",
        f"{symbol}: fundamentals {view.verdict}, {status}",
        {"symbol": symbol, "buy_status": status, **view.model_dump(mode="json")},
    )
    return ScanRow(
        symbol=symbol,
        name=stock.name,
        sector=stock.sector,
        kind=stock.kind,
        catalyst=catalyst,
        **(quote.fields(as_of) if quote else {}),
        price_note=note,
        buy_status=status,
        levels=levels,
        fundamentals=fundamentals,
        sector_pe=sector_pe,
        sector_index=sector_index,
        technicals=technicals,
        view=view,
        why=_why(stock, catalyst, view),
        peers=stock.peers,
        setup_checks=tuple(checks),
    )


def _setup_checks(
    catalyst: Catalyst, view: FundamentalView, technicals: Technicals | None
) -> list[SetupCheck]:
    """The conditions of a buy setup, in the order they are applied. Any failure rules it out."""
    news = SetupCheck(
        name="News",
        result="Failed" if catalyst.signal == "Negative" else "Passed",
        detail=f"{catalyst.signal} catalyst",
    )
    if view.verdict == "Incomplete":
        missing = f": missing {', '.join(view.missing)}" if view.missing else ""
        numbers = SetupCheck(
            name="Fundamentals", result="Not checked", detail=f"Incomplete{missing}"
        )
    else:
        numbers = SetupCheck(
            name="Fundamentals",
            result="Passed" if view.verdict == "Good" else "Failed",
            detail=view.verdict,
        )
    if technicals is None:
        no_history = "no usable price history"
        trend = SetupCheck(name="Technicals", result="Not checked", detail=no_history)
        average = SetupCheck(name="200-day average", result="Not checked", detail=no_history)
        return [news, numbers, trend, average]
    strength = technicals.strength.text if technicals.strength else technicals.trend
    trend = SetupCheck(
        name="Technicals",
        result="Passed" if technicals.trend == "Bullish" else "Failed",
        detail=strength,
    )
    level = technicals.values.get("SMA_200")
    if level is None:
        average = SetupCheck(
            name="200-day average", result="Not checked", detail="under 200 sessions of history"
        )
    else:
        gap = technicals.last_close / level - 1.0
        average = SetupCheck(
            name="200-day average",
            result="Failed" if below_long_average(technicals) else "Passed",
            detail=f"close {abs(gap):.1%} {'below' if gap < 0 else 'above'} it",
        )
    return [news, numbers, trend, average]


def _levels_check(
    failed: list[str], status: BuyStatus, price: float | None, levels: TradeLevels | None
) -> SetupCheck:
    """Whether buy, target and stop prices could be set: only tried when nothing failed."""
    name = "Price levels"
    if failed:
        return SetupCheck(name=name, result="Not checked", detail="a check above failed")
    if price is None:
        return SetupCheck(name=name, result="Not checked", detail="no live price")
    if status == "Data incomplete":
        return SetupCheck(name=name, result="Not checked", detail="a check above has no data")
    if levels is None:
        return SetupCheck(name=name, result="Failed", detail="the stop would not be above zero")
    return SetupCheck(name=name, result="Passed", detail="buy zone, target and stop set")


async def refresh_status(row: ScanRow, tools: Tools, now: datetime, scanned_on: date) -> ScanRow:
    """Re-price a row with a buy setup. Its levels hold only for the day of the scan."""
    if row.levels is None:
        return row
    if now.astimezone(IST).date() != scanned_on:
        return row.model_copy(update={"buy_status": "Expired"})
    try:
        quote = await live_quote(tools, row.symbol, now)
    except ToolError as exc:  # keep the old price and its time, but claim nothing about it
        note = f"re-price failed at {now.astimezone(IST):%H:%M}: {exc}"
        return row.model_copy(update={"buy_status": "Data incomplete", "price_note": note})
    update = {
        **quote.fields(now),
        "price_note": None,
        "buy_status": buy_status_for(quote, row.levels),
    }
    return row.model_copy(update=update)


def buy_status_for(quote: Quote, levels: TradeLevels) -> BuyStatus:
    """A closed market's last trade gives no live buy status."""
    return buy_status(quote.price, levels) if quote.market_open else "Market closed"


def _calendar(settings: Settings) -> MarketCalendar:
    return MarketCalendar(open_time=settings.market_open, close_time=settings.market_close)

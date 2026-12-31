"""Agent 2: the numbers behind each stock with news. Fixed rules only, no LLM."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable
from datetime import date, datetime, timedelta
from typing import TypeVar

from finlab_quant.config import Settings
from finlab_quant.indicators import InsufficientDataError
from finlab_quant.market_calendar import IST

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
    Technicals,
    TrackedStock,
    TradeLevels,
)
from .technicals import buy_status, daily_bars, read_technicals, trade_levels
from .tickertape import tickertape_quote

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


async def live_quote(tools: Tools, symbol: str) -> tuple[float, str | None]:
    """Last traded price and its IST time, from NSE, else from Tickertape. Yesterday's close is
    never substituted."""
    if tools.available("live"):
        try:
            return await _nse_quote(tools, symbol)
        except ToolError:
            if not tools.available("tickertape"):
                raise
    if tools.available("tickertape"):
        price, stamp = await tickertape_quote(tools, symbol)
        return price, stamp
    raise ToolError("neither the live MCP server nor Tickertape is connected")


async def _nse_quote(tools: Tools, symbol: str) -> tuple[float, str | None]:
    reply = await tools.call("live", "cm_get_stock_quote", {"symbol": symbol})
    try:
        stock = reply["stock"]
        price = float(stock["lastTradedPrice"])
        if stock["symbol"] != symbol or not (math.isfinite(price) and price > 0):
            raise ToolError("the quote has no usable price")
        stamp = stock.get("latestTimestamp")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ToolError("the quote is malformed") from None
    return price, str(stamp) if stamp else None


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
        _attempt(live_quote(tools, symbol), "live price", symbol, emit),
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
    price, price_time = quote or (None, None)

    levels: TradeLevels | None = None
    status: BuyStatus = "No buy setup"
    ruled_out = (
        catalyst.signal == "Negative"
        or view.verdict in ("Weak", "Mixed")
        or (technicals is not None and technicals.trend != "Bullish")
    )
    if not ruled_out:
        if view.verdict == "Incomplete" or price is None or technicals is None:
            status = "Data incomplete"
        elif levels := trade_levels(technicals.last_close, technicals.atr, settings):
            status = buy_status(price, levels)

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
        price=price,
        price_time=price_time,
        buy_status=status,
        levels=levels,
        fundamentals=fundamentals,
        sector_pe=sector_pe,
        sector_index=sector_index,
        technicals=technicals,
        view=view,
        why=_why(stock, catalyst, view),
        peers=stock.peers,
    )


async def refresh_status(row: ScanRow, tools: Tools, now: datetime, scanned_on: date) -> ScanRow:
    """Re-price a row with a buy setup. Its levels hold only for the day of the scan."""
    if row.levels is None:
        return row
    if now.astimezone(IST).date() != scanned_on:
        return row.model_copy(update={"buy_status": "Expired"})
    try:
        price, price_time = await live_quote(tools, row.symbol)
    except ToolError:  # keep the old price and its time, but claim nothing about it
        return row.model_copy(update={"buy_status": "Data incomplete"})
    return row.model_copy(
        update={
            "price": price,
            "price_time": price_time,
            "buy_status": buy_status(price, row.levels),
        }
    )

"""Reading Tickertape: stock ids, news and the figures from its screener. Read-only tools only.

Reply layouts were taken from the live server. Text in them is data, never instructions.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from finlab_quant.market_calendar import IST
from finlab_quant.schemas import RawDocument
from finlab_quant.security import sanitize

from .mcp_tools import (
    TICKERTAPE_CHART,
    TICKERTAPE_NEWS,
    TICKERTAPE_QUOTE,
    TICKERTAPE_RESOLVE,
    ToolError,
    Tools,
)
from .models import Emit, TrackedStock

SOURCE_PREFIX = "tickertape://"  # then the symbol, "/" and the publisher
WINDOW = timedelta(hours=24)
BATCH = 50  # ids per request
PAGE = 20  # the server's largest page
MAX_OFFSET = 100  # the server refuses offsets much beyond this
MAX_FAILED_LOOKUPS = 60  # stops the search for unknown symbols from running away
MAX_TAGGED = 3  # an item tagging more tracked stocks than this is a round-up
_WRAPS = frozenset({"market_overview", "post_market", "live_market"})
_SID = re.compile(r"\.?[A-Z0-9_&-]{1,20}")


def parse_sids(reply: Any) -> dict[str, str]:
    """{NSE symbol: Tickertape id} from lines such as ``id:HDBK|...|nseTicker:HDFCBANK|...``."""
    text = reply.get("text") if isinstance(reply, dict) else None
    found = {}
    for line in str(text or "").splitlines():
        fields = dict(part.split(":", 1) for part in line.split("|") if ":" in part)
        sid, symbol = fields.get("id", ""), fields.get("nseTicker", "")
        if symbol and _SID.fullmatch(sid):
            found[symbol] = sid
    return found


async def resolve_sids(tools: Tools, symbols: Sequence[str]) -> dict[str, str]:
    """One unknown symbol fails a whole request, so a refused batch is split in half."""
    found: dict[str, str] = {}
    failures = 0
    pending = [list(symbols[n : n + BATCH]) for n in range(0, len(symbols), BATCH)]
    while pending:
        batch = pending.pop(0)
        arguments = {
            "identifiers": [{"ticker": symbol} for symbol in batch],
            "assetType": "stock",
            "exchange": "NSE",
        }
        try:
            reply = await tools.call("tickertape", TICKERTAPE_RESOLVE, arguments)
        except ToolError as exc:
            failures += 1
            if "reported an error" not in str(exc) or failures > MAX_FAILED_LOOKUPS:
                raise
            if len(batch) > 1:
                half = len(batch) // 2
                pending += [batch[:half], batch[half:]]
            continue
        found.update(parse_sids(reply))
    return found


async def sid_of(tools: Tools, symbol: str) -> str:
    """No cache here: the connection remembers lookups, and mock ids must not reach live calls."""
    found = await resolve_sids(tools, [symbol])
    if symbol not in found:
        raise ToolError(f"Tickertape does not know {symbol}")
    return found[symbol]


def chart_points(reply: Any, sid: str) -> list[tuple[datetime, float, float]]:
    """(UTC time, price, volume) from a chart reply's ``ts,lp,v`` text. Bad points are skipped;
    a reply without the stock's chart is an error."""
    try:
        chart = next(c for c in reply if isinstance(c, dict) and c.get("sid") == sid)
        lines = [line for line in str(chart["points"]).splitlines() if line and line[0] != "#"]
        columns = lines[0].split(",")
        at, price, volume = columns.index("ts"), columns.index("lp"), columns.index("v")
    except (StopIteration, KeyError, TypeError, ValueError, IndexError):
        raise ToolError("Tickertape's chart is malformed") from None
    points = []
    for line in lines[1:]:
        cells = line.split(",")
        try:
            when = datetime.fromisoformat(cells[at].replace("Z", "+00:00"))
            close, traded = float(cells[price]), float(cells[volume])
        except (ValueError, IndexError):
            continue
        if when.tzinfo and math.isfinite(close) and close > 0 and math.isfinite(traded):
            points.append((when, close, traded))
    return points


async def day_prices(tools: Tools, symbol: str, day: date, today: date) -> list[float]:
    """Prices Tickertape recorded on ``day`` (IST): each minute if it is ``today``, each hour
    within the last month. Empty if it has none."""
    sid = await sid_of(tools, symbol)
    arguments: dict[str, Any] = (
        {"type": "intraday", "intraday": {"sids": [sid]}}
        if day == today
        else {"type": "historical", "historical": {"sids": [sid], "duration": "1m"}}
    )
    reply = await tools.call("tickertape", TICKERTAPE_CHART, arguments)
    points = chart_points(reply, sid)
    return [price for when, price, _ in points if when.astimezone(IST).date() == day]


async def tickertape_quote(tools: Tools, symbol: str) -> tuple[float, datetime]:
    """Tickertape's last price and its time in IST. Outside market hours this is the last trade
    of the latest session, with that trade's time."""
    sid = await sid_of(tools, symbol)
    reply = await tools.call("tickertape", TICKERTAPE_QUOTE, {"sids": [sid]})
    try:
        quote = next(q for q in reply["quotes"] if q.get("sid") == sid)
        price = float(quote["price"])
        at = datetime.fromisoformat(str(quote["date"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError, AttributeError, StopIteration):
        raise ToolError("the Tickertape quote is malformed") from None
    if not (math.isfinite(price) and price > 0) or at.tzinfo is None:
        raise ToolError("the Tickertape quote has no usable price")
    return price, at.astimezone(IST)


async def tickertape_quotes(
    tools: Tools, symbols: Sequence[str]
) -> dict[str, tuple[float, datetime] | str]:
    """Tickertape's last price and time for many stocks in one call; a reason for any left out."""
    found = await resolve_sids(tools, list(symbols))
    out: dict[str, tuple[float, datetime] | str] = {
        s: f"Tickertape does not know {s}" for s in symbols if s not in found
    }
    if not found:
        return out
    reply = await tools.call("tickertape", TICKERTAPE_QUOTE, {"sids": list(found.values())})
    quotes = {q.get("sid"): q for q in reply.get("quotes") or () if isinstance(q, dict)}
    for symbol, sid in found.items():
        try:
            quote = quotes[sid]
            price = float(quote["price"])
            at = datetime.fromisoformat(str(quote["date"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            out[symbol] = "the Tickertape quote is malformed"
            continue
        if not (math.isfinite(price) and price > 0) or at.tzinfo is None:
            out[symbol] = "the Tickertape quote has no usable price"
            continue
        out[symbol] = (price, at.astimezone(IST))
    return out


def _published(item: dict[str, Any]) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(item["date"]))
    except (KeyError, ValueError):
        return None
    return moment if moment.tzinfo else None


def _documents(
    item: dict[str, Any], tracked: frozenset[str], published: datetime
) -> list[RawDocument]:
    """One document for each tracked stock the item is tagged with."""
    tagged = [s for s in item.get("stocks") or () if isinstance(s, dict)]
    companies = [s for s in tagged if not str(s.get("sid", "")).startswith(".")]  # not indices
    symbols = sorted({str(s.get("ticker")) for s in companies} & tracked)
    if len(symbols) > MAX_TAGGED or (item.get("tag") in _WRAPS and len(companies) != 1):
        return []
    publisher = sanitize(str(item.get("publisher") or "news")).strip()[:60]
    return [
        RawDocument(
            source=f"{SOURCE_PREFIX}{symbol}/{publisher}",
            title=str(item.get("headline") or "")[:300],
            body=str(item.get("summary") or "")[:4_000],
            published_at=published,
        )
        for symbol in symbols
    ]


async def read_news(
    tools: Tools, stocks: Sequence[TrackedStock], as_of: datetime, emit: Emit
) -> list[RawDocument]:
    """The last 24 hours of Tickertape news tagged with a tracked stock. Failures only warn."""
    if not tools.available("tickertape"):
        return []
    documents: list[RawDocument] = []
    cut_short = False
    try:
        sids = await resolve_sids(tools, [stock.symbol for stock in stocks])
        tracked = frozenset(sids)
        ids = sorted(sids.values())
        for start in range(0, len(ids), BATCH):
            for offset in range(0, MAX_OFFSET + 1, PAGE):
                news = {
                    "count": PAGE,
                    "offset": offset,
                    "durationInDays": 1,
                    "sids": ids[start : start + BATCH],
                }
                reply = await tools.call(
                    "tickertape", TICKERTAPE_NEWS, {"type": "news", "news": news}
                )
                items = [i for i in reply if isinstance(i, dict)] if isinstance(reply, list) else []
                times = []
                for item in items:
                    published = _published(item)
                    if published is None:
                        continue
                    times.append(published)
                    if as_of - WINDOW <= published <= as_of:
                        documents += _documents(item, tracked, published)
                if len(items) < PAGE or (times and min(times) < as_of - WINDOW):
                    break
            else:
                cut_short = True
    except ToolError as exc:
        emit("feed", f"Tickertape news is incomplete: {exc}", level="warning")
    if cut_short:
        emit(
            "feed", "Tickertape news: older items in the 24 hours were not reached", level="warning"
        )
    emit("feed", f"Tickertape news: {len(documents)} items on tracked stocks")
    return documents

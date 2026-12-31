"""Mock mode: made-up filings, news and figures in the real formats, through the real code."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from finlab_quant.config import Settings
from finlab_quant.llm import ScreeningContext
from finlab_quant.schemas import RawDocument, ScreenerOutput

from .catalysts import SAMPLE_NEWS_SOURCE, SAMPLE_PIB_SOURCE, SubjectRules
from .fundamentals import SCREENER_FIELDS
from .mcp_tools import (
    TICKERTAPE_NEWS,
    TICKERTAPE_RESOLVE,
    TICKERTAPE_SCREEN,
    Server,
    ToolError,
    Tools,
    call_subject,
)
from .models import Emit, TrackedStock
from .pipeline import Sources

STOCKS = (
    TrackedStock(symbol="INFY", name="Infosys Limited", sector="Information Technology",
                 peers=("TCS", "WIPRO")),
    TrackedStock(symbol="TCS", name="Tata Consultancy Services Limited",
                 sector="Information Technology", peers=("INFY", "WIPRO")),
    TrackedStock(symbol="WIPRO", name="Wipro Limited", sector="Information Technology",
                 peers=("INFY", "TCS")),
    TrackedStock(symbol="HDFCBANK", name="HDFC Bank Limited", sector="Financial Services",
                 kind="BANK", peers=("BAJFINANCE",)),
    TrackedStock(symbol="BAJFINANCE", name="Bajaj Finance Limited", sector="Financial Services",
                 kind="NBFC", peers=("HDFCBANK",)),
    TrackedStock(symbol="SUNPHARMA", name="Sun Pharmaceutical Industries Limited",
                 sector="Healthcare"),
    TrackedStock(symbol="TATASTEEL", name="Tata Steel Limited", sector="Metals & Mining"),
    TrackedStock(symbol="MARUTI", name="Maruti Suzuki India Limited",
                 sector="Automobile and Auto Components", peers=("HEROMOTOCO",)),
    TrackedStock(symbol="HEROMOTOCO", name="Hero MotoCorp Limited",
                 sector="Automobile and Auto Components", peers=("MARUTI",)),
)  # fmt: skip

# Symbol, hours before the scan, subject, text.
_FILINGS = (
    ("INFY", 5, "Bagging/Receiving of orders/contracts",
     "has informed the Exchange regarding receipt of a large order from a new client"),
    ("HDFCBANK", 3, "Action(s) taken or orders passed",
     "has informed the Exchange about a penalty order passed by the regulator"),
    ("BAJFINANCE", 7, "Credit Rating",
     "has informed the Exchange about an upgrade of its credit rating"),
    ("SUNPHARMA", 9, "Press Release",
     "has informed the Exchange regarding final approval from the US FDA for a product"),
    ("TATASTEEL", 11, "Capacity addition",
     "has informed the Exchange about capacity addition at its plant"),
    ("TCS", 2, "Trading Window", "has informed the Exchange about Closure of Trading Window"),
    ("WIPRO", 30, "Bagging/Receiving of orders/contracts",
     "has informed the Exchange regarding receipt of an order, more than 24 hours ago"),
)  # fmt: skip
# Made-up news. Source, hours before the scan, headline, summary.
_NEWS = (
    (SAMPLE_NEWS_SOURCE, 4, "Maruti Suzuki launches a new electric SUV",
     "Sample story: the car maker unveiled the model today."),
    (SAMPLE_NEWS_SOURCE, 6, "Tata Consultancy Services gets a whistleblower complaint",
     "Sample story: the company says it is looking into the allegation."),
    (SAMPLE_PIB_SOURCE, 8, "Cabinet approves PLI scheme for automobile and auto components", ""),
)  # fmt: skip
# Last close, daily drift, and today's price against the last close.
_PRICES = {
    "INFY": (1_500.0, 0.0030, 1.000),
    "HDFCBANK": (800.0, -0.0025, 0.990),
    "BAJFINANCE": (900.0, 0.0030, 1.001),
    "SUNPHARMA": (1_700.0, 0.0030, 1.002),
    "TATASTEEL": (150.0, 0.0030, 1.025),
    "WIPRO": (250.0, 0.0030, 1.000),
    "TCS": (3_000.0, -0.0025, 0.995),
    "MARUTI": (12_000.0, 0.0030, 1.000),
    "HEROMOTOCO": (5_000.0, 0.0010, 1.000),
}
_FUNDAMENTALS: dict[str, dict[str, float]] = {
    "INFY": {"pe": 17.5, "roce": 38.0, "debt_to_equity": 0.1, "roe": 30.0, "promoter_pledge": 0.0},
    # Tickertape gives no GNPA or NIM, so banks and NBFCs stay "Incomplete", as they do live.
    "HDFCBANK": {"pe": 17.0, "roe": 9.0, "debt_to_equity": 6.5},
    "BAJFINANCE": {"pe": 17.0, "roe": 19.0, "debt_to_equity": 3.8},
    "SUNPHARMA": {},  # shows what a missing answer looks like
    "TATASTEEL": {"pe": 11.0, "roce": 16.0, "debt_to_equity": 0.8, "roe": 15.5},
    # The news stocks show the other verdicts: good numbers, mixed ones and weak ones.
    "TCS": {"pe": 24.0, "roce": 55.0, "debt_to_equity": 0.1, "roe": 45.0, "promoter_pledge": 0.0},
    "WIPRO": {"pe": 19.0, "roce": 13.0, "debt_to_equity": 0.9, "roe": 12.0},
    "MARUTI": {"pe": 26.0, "roce": 21.0, "debt_to_equity": 0.0, "roe": 16.0},
    "HEROMOTOCO": {"pe": 38.0, "roce": 8.0, "debt_to_equity": 1.8, "roe": 9.0},
}
_SECTOR_PE = {
    "Nifty IT": 20.0,
    "Nifty Bank": 14.0,
    "Nifty NBFC": 18.0,
    "Nifty Healthcare Index": 40.0,
    "Nifty Metal": 13.0,
    "Nifty Auto": 24.0,
}


def _news(now: datetime) -> list[RawDocument]:
    return [
        RawDocument(
            source=source, title=title, body=body, published_at=now - timedelta(hours=hours)
        )
        for source, hours, title, body in _NEWS
    ]


def _tickertape_news(now: datetime) -> list[dict[str, Any]]:
    """One made-up item in the layout of ``in_market_news_read``."""
    published = (now - timedelta(hours=1)).astimezone(UTC)
    return [
        {
            "headline": "Wipro board approves a share buyback",
            "summary": "<p>Sample story: Wipro Limited's board approved a buyback of shares.</p>",
            "date": published.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "publisher": "Sample data",
            "tag": "corporate",
            "stocks": [{"sid": "S-WIPRO", "ticker": "WIPRO"}],
        }
    ]


def _filings(now: datetime) -> list[RawDocument]:
    names = {stock.symbol: stock.name for stock in STOCKS}
    return [
        RawDocument(
            source="sample",
            title=names[symbol],
            body=f"{names[symbol]} {text} |SUBJECT: {subject}",
            published_at=now - timedelta(hours=hours),
        )
        for symbol, hours, subject, text in _FILINGS
    ]


def _history(symbol: str, today: date) -> list[dict[str, Any]]:
    """Seeded daily bars that end the day before ``today`` at the sample's last close."""
    last, drift, _ = _PRICES[symbol]
    days = pd.bdate_range(end=today - timedelta(days=1), periods=260)
    rng = np.random.default_rng(sum(map(ord, symbol)))
    noise = rng.normal(0, 0.005, len(days))
    path = np.exp(np.cumsum(drift + noise - noise.mean()))
    close = last * path / path[-1]
    start = np.concatenate([[close[0]], close[:-1]])
    reach = 1 + np.abs(rng.normal(0, 0.006, (2, len(days))))
    high, low = np.maximum(start, close) * reach[0], np.minimum(start, close) / reach[1]
    return [
        {
            "symbol": symbol,
            "series": "EQ",
            "open": round(float(start[n]), 2),
            "high": round(float(high[n]), 2),
            "low": round(float(low[n]), 2),
            "close": round(float(close[n]), 2),
            "volume": int(rng.integers(1_000_000, 5_000_000)),
            "date": day.date().isoformat(),
        }
        for n, day in enumerate(days)
    ]


class MockTools:
    replay = True  # sample prices are treated as live whatever the time of day

    def __init__(self, now: datetime, emit: Emit, delay: float) -> None:
        self._now, self._emit, self._delay = now, emit, delay

    def available(self, server: Server) -> bool:
        return True

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        await asyncio.sleep(self._delay)
        try:
            reply = self._reply(tool, arguments)
        except KeyError:
            raise ToolError(f"{tool} has no sample data") from None
        shown = reply
        if isinstance(reply, dict) and isinstance(reply.get("data"), list):
            shown = {**reply, "data": reply["data"][:3], "items": len(reply["data"])}
        self._emit(
            "mcp",
            f"{tool}({call_subject(arguments)}) → ok (sample)",
            {"server": server, "tool": tool, "arguments": arguments, "reply": shown},
        )
        return reply

    def _reply(self, tool: str, arguments: dict[str, Any]) -> Any:
        symbol = arguments.get("symbol", "")
        if tool == TICKERTAPE_NEWS:
            return _tickertape_news(self._now)
        if tool == TICKERTAPE_RESOLVE:
            lines = (
                f"id:S-{t}|exchange:NSE|nseTicker:{t}|assetType:stock"
                for t in (i["ticker"] for i in arguments["identifiers"])
            )
            return {"text": "\n".join(lines)}
        if tool == TICKERTAPE_SCREEN:
            sid = arguments["sids"][0]
            figures = _FUNDAMENTALS[sid.removeprefix("S-")]
            metrics = {SCREENER_FIELDS[name]: value for name, value in figures.items()}
            return {"results": [{"sid": sid, "metrics": metrics}]}
        if tool == "cm_get_stock_quote":
            last, _, move = _PRICES[symbol]
            quote = {
                "symbol": symbol,
                "lastTradedPrice": round(last * move, 2),
                "preClosePrice": last,
                "latestTimestamp": f"{self._now:%Y-%m-%d %H:%M:%S}",
            }
            return {"updatedAt": self._now.isoformat(), "stock": quote}
        if tool == "get_stock_history":
            end = date.fromisoformat(arguments["endDate"])
            start = end - timedelta(days=30 * int(arguments["months"]))
            rows = _history(symbol, self._now.date())
            chunk = [r for r in rows if start < date.fromisoformat(r["date"]) <= end]
            return {"symbol": symbol, "data": chunk, "next_end_date": start.isoformat()}
        if tool == "get_corporate_actions":
            return {"symbol": symbol, "count": 0, "actions": []}
        if tool == "get_index_valuation":
            name = arguments["indexName"]
            return {"index": name, "date": arguments["date"], "pe": {"current": _SECTOR_PE[name]}}
        raise KeyError(tool)


class _SlowRules(SubjectRules):
    """The same rules with a short pause, so the live log can be followed."""

    def __init__(self, delay: float) -> None:
        super().__init__()
        self._delay = delay

    async def screen(self, context: ScreeningContext) -> ScreenerOutput:
        await asyncio.sleep(self._delay)
        return await super().screen(context)


def mock_sources(settings: Settings, now: datetime, *, delay: float = 0.02) -> Sources:
    async def documents(at: datetime, emit: Emit) -> Sequence[RawDocument]:
        await asyncio.sleep(delay)
        filings = [*_filings(at), *_news(at)]
        emit("feed", f"Sample filings and news: {len(filings)} items")
        return filings

    @asynccontextmanager
    async def tools(emit: Emit) -> AsyncGenerator[Tools]:
        yield MockTools(now, emit, delay)

    return Sources(
        settings=settings,
        tracked=lambda _index, _today: STOCKS,
        documents=documents,
        gap=lambda _at: None,
        screener=_SlowRules(delay),
        open_tools=tools,
    )

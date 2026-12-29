"""Market breadth and index trend from the NSE history MCP server.

Uses the last session *before* the decision date in every mode: today's end-of-day figures do
not exist yet, and reading them in a backtest would be look-ahead bias. Only numbers are taken
from the server, so none of its text can reach the LLM.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Any, Protocol, TypeVar

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, Field

from .config import Settings
from .schemas import MarketContext, Sector

BENCHMARK = "Nifty 50"
SECTOR_INDEX: dict[Sector, str] = {
    "NIFTY_BANK": "Nifty Bank",
    "NIFTY_IT": "Nifty IT",
    "NIFTY_PHARMA": "Nifty Pharma",
    "NIFTY_FMCG": "Nifty FMCG",
    "NIFTY_ENERGY": "Nifty Energy",
    "NIFTY_AUTO": "Nifty Auto",
}
TREND_SESSIONS = 20
FULL_TREND_MOVE = 0.03  # 3% away from the 20-session average counts as a full-strength trend
MAX_AGE = timedelta(days=7)
MAX_REPLY_CHARS = 200_000


class MarketContextError(RuntimeError):
    """The server's answer is missing, malformed, stale or from the wrong day."""


class MarketContextSource(Protocol):
    async def fetch(self, sectors: Iterable[Sector], as_of: datetime) -> MarketContext: ...


class _Reply(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)


class _Breadth(_Reply):
    date: date
    advances: int = Field(ge=0)
    declines: int = Field(ge=0)


class _IndexDay(_Reply):
    date: date
    close: float = Field(gt=0, allow_inf_nan=False)


class _IndexHistory(_Reply):
    data: list[_IndexDay]


R = TypeVar("R", bound=_Reply)


class NseMcpSource:
    def __init__(
        self,
        connect: Callable[[], AbstractAsyncContextManager[Client]],
        *,
        timeout_seconds: float = 20.0,
    ) -> None:
        self._connect = connect
        self._timeout = timeout_seconds

    async def fetch(self, sectors: Iterable[Sector], as_of: datetime) -> MarketContext:
        """Raises ``MarketContextError`` on any problem; the caller carries on without context."""
        try:
            return await self._fetch(sectors, as_of)
        except Exception as exc:
            raise MarketContextError(_reason(exc)) from exc

    async def _fetch(self, sectors: Iterable[Sector], as_of: datetime) -> MarketContext:
        wanted = sorted(set(sectors))
        cutoff = as_of.date() - timedelta(days=1)
        async with asyncio.timeout(self._timeout), self._connect() as client:
            breadth = await _call(
                client, "get_market_breadth", {"date": cutoff.isoformat()}, _Breadth
            )
            _check_day(breadth.date, cutoff)
            benchmark = await _trend(client, BENCHMARK, breadth.date)
            trends = {s: await _trend(client, SECTOR_INDEX[s], breadth.date) for s in wanted}
        moved = breadth.advances + breadth.declines
        if not moved:
            raise MarketContextError("breadth reply counts no stocks")
        return MarketContext(
            session=breadth.date,
            advances=breadth.advances,
            declines=breadth.declines,
            breadth=(breadth.advances - breadth.declines) / moved,
            benchmark_trend=benchmark,
            sector_trends=trends,
        )


def _reason(exc: BaseException) -> str:
    """The MCP client wraps errors in exception groups. Never quotes the server's own text."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return str(exc) if isinstance(exc, MarketContextError) else type(exc).__name__


def _check_day(day: date, cutoff: date) -> None:
    if day > cutoff:
        raise MarketContextError(f"server returned {day}, after the allowed {cutoff}")
    if cutoff - day > MAX_AGE:
        raise MarketContextError(f"server data is stale: {day}")


async def _call(client: Client, tool: str, arguments: dict[str, Any], schema: type[R]) -> R:
    result = await client.call_tool(tool, arguments)
    text = next((c.text for c in result.content if isinstance(c, TextContent)), "")
    if result.is_error or not text or len(text) > MAX_REPLY_CHARS:
        raise MarketContextError(f"{tool} returned no usable data")
    return schema.model_validate_json(text)


async def _trend(client: Client, index: str, session: date) -> float:
    """Distance of the close from its 20-session average, scaled to -1..+1."""
    history = await _call(
        client,
        "get_index_history",
        {"indexName": index, "months": 2, "endDate": session.isoformat()},
        _IndexHistory,
    )
    days = sorted(history.data, key=lambda day: day.date)
    if len(days) < TREND_SESSIONS or days[-1].date != session:
        raise MarketContextError(f"{index}: history is short or does not end on {session}")
    closes = [day.close for day in days[-TREND_SESSIONS:]]
    distance = closes[-1] / (sum(closes) / len(closes)) - 1.0
    return max(-1.0, min(1.0, distance / FULL_TREND_MOVE))


def build_market_context(settings: Settings) -> MarketContextSource | None:
    if settings.nse_mcp_url is None:
        return None
    url, token = settings.nse_mcp_url.get_secret_value(), settings.nse_mcp_token
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}

    @asynccontextmanager
    async def connect() -> AsyncGenerator[Client]:
        async with (
            httpx2.AsyncClient(headers=headers, timeout=15.0) as http,
            Client(streamable_http_client(url, http_client=http)) as client,
        ):
            yield client

    return NseMcpSource(connect)

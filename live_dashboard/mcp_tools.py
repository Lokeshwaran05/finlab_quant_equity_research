"""MCP sessions with the market-data servers, with every call logged.

``open_tools`` connects for one piece of work. ``ToolPool`` keeps the sessions open and remembers
daily figures, so that a repeated scan does not wait for them again. Prices and news are never
remembered.

Server replies are data only. Events and exceptions never carry a URL, a token or the server's
own error text.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Literal, Protocol

import anyio
import httpx2
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CONNECTION_CLOSED, REQUEST_TIMEOUT, TextContent
from pydantic import SecretStr

from finlab_quant.config import Settings

from .models import Emit
from .tickertape_auth import stored_auth

# Tickertape's names for its tools.
TICKERTAPE_RESOLVE = "in_resolve_sid_read"
TICKERTAPE_SCREEN = "in_screen_stocks_read"
TICKERTAPE_NEWS = "in_market_news_read"
TICKERTAPE_QUOTE = "in_stock_overview_read"
TICKERTAPE_CHART = "in_stock_chart_read"

Server = Literal["live", "history", "tickertape"]

# The only tools ever called: read-only market data. Anything else is refused before it is sent.
ALLOWED_TOOLS: dict[Server, frozenset[str]] = {
    "live": frozenset({"cm_get_stock_quote"}),
    "history": frozenset({"get_stock_history", "get_corporate_actions", "get_index_valuation"}),
    "tickertape": frozenset(
        {TICKERTAPE_RESOLVE, TICKERTAPE_SCREEN, TICKERTAPE_NEWS, TICKERTAPE_QUOTE, TICKERTAPE_CHART}
    ),
}
# Seconds a reply may be reused. Prices and news are missing on purpose: always fetched.
REMEMBER_SECONDS = {
    "get_stock_history": 1800.0,  # only sessions that are over
    "get_corporate_actions": 1800.0,
    "get_index_valuation": 1800.0,
    TICKERTAPE_SCREEN: 1800.0,
    TICKERTAPE_RESOLVE: 86_400.0,
    TICKERTAPE_CHART: 1800.0,  # daily closes of sessions that are over
}
Connect = Callable[[], AbstractAsyncContextManager[Client]]

CALL_TIMEOUT = 20.0
CONNECT_TIMEOUT = 20.0
CLOSE_TIMEOUT = 5.0
MAX_REPLY_CHARS = 1_000_000
LOGGED_ITEMS = 3
MAX_PARALLEL_CALLS = 8  # per server, so that a busy day does not flood it
SESSION_SECONDS = 600.0  # then connect again: sign-ins expire
RETRY_MISSING_SECONDS = 60.0  # sooner, if a configured server could not be reached
RENEW_AFTER_SECONDS = 5.0  # a call that fails on a session older than this gets a new session


class ToolError(RuntimeError):
    """A tool call that gave no usable answer. The text is safe to show."""


class Tools(Protocol):
    def available(self, server: Server) -> bool: ...

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any: ...


class _McpTools:
    def __init__(self, sessions: _Sessions, emit: Emit, pool: ToolPool | None = None) -> None:
        self._sessions, self._emit, self._pool = sessions, emit, pool

    def available(self, server: Server) -> bool:
        return server in self._sessions.clients

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        """Parsed JSON (object or list). Raises ``ToolError`` for anything else."""
        if tool not in ALLOWED_TOOLS[server]:
            raise ToolError(f"{tool} is not an allowed {server} tool")
        if not self.available(server):
            raise ToolError(f"the {server} MCP server is not connected")
        label = f"{tool}({call_subject(arguments)})"
        data: dict[str, Any] = {"server": server, "tool": tool, "arguments": arguments}

        async def fetch() -> Any:
            return await self._fetch(server, tool, arguments, label, data)

        if self._pool is None or tool not in REMEMBER_SECONDS:
            return await fetch()
        key = f"{server} {tool} {json.dumps(arguments, sort_keys=True)}"
        reply, remembered = await self._pool.memory.get(key, REMEMBER_SECONDS[tool], fetch)
        if remembered:
            self._emit("mcp", f"{label} → ok from memory", {**data, "ms": 0, "remembered": True})
        return reply

    async def _fetch(
        self, server: Server, tool: str, arguments: dict[str, Any], label: str, data: dict[str, Any]
    ) -> Any:
        started = time.monotonic()
        try:
            async with self._sessions.slots[server]:
                started = time.monotonic()  # without the wait for a free slot
                result = await self._send(server, tool, arguments)
            reply = _parse(result, text_allowed=server == "tickertape")
        except Exception as exc:
            reason = _reason(exc)
            self._emit("mcp", f"{label} → failed: {reason}", data, level="warning")
            raise ToolError(f"{tool} failed: {reason}") from None
        elapsed = round((time.monotonic() - started) * 1000)
        self._emit(
            "mcp",
            f"{label} → ok in {elapsed} ms",
            {**data, "ms": elapsed, "reply": _trim(reply)},
        )
        return reply

    async def _send(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        sessions = self._sessions
        try:
            return await _request(sessions.clients[server], tool, arguments)
        except Exception:
            # A session kept open may have been dropped or signed out since it was last used.
            if self._pool is None or sessions.age() < RENEW_AFTER_SECONDS:
                raise
            renewed = await self._pool.renew(sessions)
            if server not in renewed.clients:
                raise
            return await _request(renewed.clients[server], tool, arguments)


async def _request(client: Client, tool: str, arguments: dict[str, Any]) -> Any:
    """One retry, and only when the request itself did not get through."""
    try:
        async with asyncio.timeout(CALL_TIMEOUT):
            return await client.call_tool(tool, arguments)
    except Exception as exc:
        if not _transient(exc):
            raise
    async with asyncio.timeout(CALL_TIMEOUT):
        return await client.call_tool(tool, arguments)


def call_subject(arguments: dict[str, Any]) -> str:
    """What a call asks about, for its log line: a symbol, an index, tickers or Tickertape ids."""
    named = arguments.get("symbol") or arguments.get("indexName")
    if named:
        return str(named)
    identifiers = arguments.get("identifiers")
    if isinstance(identifiers, list):
        tickers = [str(i.get("ticker")) for i in identifiers if isinstance(i, dict)]
        return _few(tickers)
    nested = arguments.get("news") or arguments.get("historical")
    sids = nested.get("sids") if isinstance(nested, dict) else arguments.get("sids")
    if isinstance(sids, list):
        return _few([str(sid) for sid in sids])
    return ""


def _few(names: list[str]) -> str:
    shown = ", ".join(names[:LOGGED_ITEMS])
    return f"{shown} +{len(names) - LOGGED_ITEMS} more" if len(names) > LOGGED_ITEMS else shown


def _unwrap(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def _transient(exc: BaseException) -> bool:
    exc = _unwrap(exc)
    if isinstance(exc, MCPError):
        return exc.code in (CONNECTION_CLOSED, REQUEST_TIMEOUT)
    return isinstance(
        exc,
        (
            TimeoutError,
            OSError,
            httpx2.TransportError,
            anyio.ClosedResourceError,
            anyio.BrokenResourceError,
            anyio.EndOfStream,
        ),
    )


def _reason(exc: BaseException) -> str:
    exc = _unwrap(exc)
    if isinstance(exc, ToolError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "no reply in time"
    return type(exc).__name__  # never the message: it may quote the server or the URL


def _parse(result: Any, *, text_allowed: bool = False) -> Any:
    if result.is_error:
        raise ToolError("the server reported an error")
    text = next((c.text for c in result.content if isinstance(c, TextContent)), "")
    if not text:
        raise ToolError("empty reply")
    if len(text) > MAX_REPLY_CHARS:
        raise ToolError("reply is too large")
    try:
        reply = json.loads(text)
    except (ValueError, RecursionError):
        if text_allowed:  # Tickertape lists ids as lines of text
            return {"text": text}
        raise ToolError("reply is not JSON") from None
    if not isinstance(reply, dict | list):
        raise ToolError("reply is not a JSON object or list")
    if isinstance(reply, dict) and "error" in reply:
        raise ToolError("the server reported an error")
    return reply


def _trim(value: Any) -> Any:
    """Cut long lists so that one reply does not fill the log."""
    if isinstance(value, dict):
        return {key: _trim(item) for key, item in value.items()}
    if isinstance(value, list):
        head = [_trim(item) for item in value[:LOGGED_ITEMS]]
        rest = len(value) - len(head)
        return [*head, f"... {rest} more of {len(value)}"] if rest else head
    return value


def _connector(url: SecretStr, token: SecretStr | None) -> Connect:
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}

    @asynccontextmanager
    async def connect() -> AsyncGenerator[Client]:
        async with (
            httpx2.AsyncClient(headers=headers, timeout=CALL_TIMEOUT + 5) as http,
            Client(streamable_http_client(url.get_secret_value(), http_client=http)) as client,
        ):
            yield client

    return connect


async def _hold(connect: Connect, ready: asyncio.Future[Client], done: asyncio.Event) -> None:
    """Own one session in its own task, so that a broken connection cannot cancel the scan."""
    try:
        async with connect() as client:
            ready.set_result(client)
            await done.wait()
    except Exception as exc:
        if not ready.done():
            ready.set_exception(exc)


class _Sessions:
    """The open sessions with every configured server that could be reached."""

    def __init__(self) -> None:
        self.clients: dict[Server, Client] = {}
        self.slots = {server: asyncio.Semaphore(MAX_PARALLEL_CALLS) for server in ALLOWED_TOOLS}
        self.users = 0
        self._born = time.monotonic()
        self._missing = False
        self._done = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def age(self) -> float:
        return time.monotonic() - self._born

    def fresh(self) -> bool:
        dropped = any(task.done() for task in self._tasks)
        limit = RETRY_MISSING_SECONDS if self._missing else SESSION_SECONDS
        return not dropped and self.age() < limit

    async def start(self, settings: Settings, emit: Emit) -> None:
        """Connect to all servers at once. A missing one is a warning, never a failure."""
        servers: tuple[tuple[Server, SecretStr | None, SecretStr | None, str], ...] = (
            ("live", settings.nse_live_mcp_url, settings.nse_live_mcp_token, "NSE_LIVE_MCP_URL"),
            ("history", settings.nse_mcp_url, settings.nse_mcp_token, "NSE_MCP_URL"),
            (
                "tickertape",
                settings.tickertape_mcp_url,
                settings.tickertape_mcp_token,
                "TICKERTAPE_MCP_URL",
            ),
        )
        wanted = []
        for server, url, token, setting in servers:
            if url is None:
                emit("mcp", f"{setting} is not set: no {server} data", level="warning")
            else:
                wanted.append(self._join(settings, server, url, token, emit))
        await asyncio.gather(*wanted)

    async def _join(
        self,
        settings: Settings,
        server: Server,
        url: SecretStr,
        token: SecretStr | None,
        emit: Emit,
    ) -> None:
        started = time.monotonic()
        if server == "tickertape" and token is None:
            # The sign-in is for the bare origin, the tools live at its /mcp path, so the
            # SDK cannot attach the token itself: send it as a bearer header instead.
            token = await _saved_sign_in(settings, url, emit)
            if token is None:
                self._missing = True
                return
        ready: asyncio.Future[Client] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(_hold(_connector(url, token), ready, self._done))
        self._tasks.append(task)
        waiting: set[asyncio.Future[Any]] = {ready, task}
        await asyncio.wait(waiting, timeout=CONNECT_TIMEOUT, return_when="FIRST_COMPLETED")
        error = ready.exception() if ready.done() else None
        if ready.done() and error is None:
            self.clients[server] = ready.result()
            elapsed = round((time.monotonic() - started) * 1000)
            emit(
                "mcp",
                f"Connected to the {server} MCP server in {elapsed} ms",
                {"server": server, "ms": elapsed},
                level="success",
            )
            return
        reason = _reason(error) if error else "no connection in time"
        task.cancel()
        self._tasks.remove(task)
        await asyncio.wait({task}, timeout=CLOSE_TIMEOUT)
        self._missing = True
        emit("mcp", f"Could not connect to the {server} MCP server: {reason}", level="warning")

    async def close(self) -> None:
        self._done.set()
        if self._tasks:
            _, stuck = await asyncio.wait(self._tasks, timeout=CLOSE_TIMEOUT)
            for task in stuck:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)


@asynccontextmanager
async def open_tools(settings: Settings, emit: Emit) -> AsyncGenerator[Tools]:
    """Sessions for one piece of work, closed after it."""
    sessions = _Sessions()
    try:
        await sessions.start(settings, emit)
        yield _McpTools(sessions, emit)
    finally:
        await sessions.close()


class _Memory:
    """Replies that hold for a while. Equal requests at the same moment are sent once."""

    def __init__(self) -> None:
        self._kept: dict[str, tuple[float, Any]] = {}
        self._pending: dict[str, asyncio.Task[Any]] = {}

    async def get(
        self, key: str, seconds: float, fetch: Callable[[], Awaitable[Any]]
    ) -> tuple[Any, bool]:
        """The reply, and whether it was remembered. A failure is raised and not remembered."""
        now = time.monotonic()
        kept = self._kept.get(key)
        if kept is not None and now < kept[0]:
            return kept[1], True
        task = self._pending.get(key)
        first = task is None
        if task is None:
            task = asyncio.create_task(self._fill(key, seconds, fetch))
            self._pending[key] = task
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        # Shielded: a cancelled scan must not fail another one that waits for the same reply.
        return await asyncio.shield(task), not first

    async def _fill(self, key: str, seconds: float, fetch: Callable[[], Awaitable[Any]]) -> Any:
        try:
            reply = await fetch()
            now = time.monotonic()
            self._kept = {k: v for k, v in self._kept.items() if v[0] > now}
            self._kept[key] = (now + seconds, reply)
            return reply
        finally:
            del self._pending[key]


class ToolPool:
    """Sessions kept open between scans."""

    def __init__(self, settings: Settings) -> None:
        self.memory = _Memory()
        self._settings = settings
        self._lock = asyncio.Lock()
        self._current: _Sessions | None = None
        self._retired: list[_Sessions] = []

    @asynccontextmanager
    async def open(self, emit: Emit) -> AsyncGenerator[Tools]:
        async with self._lock:
            if self._current is None or not self._current.fresh():
                await self._replace(emit)
            sessions = self._current
            assert sessions is not None
            sessions.users += 1
        try:
            yield _McpTools(sessions, emit, self)
        finally:
            sessions.users -= 1
            await self._close_unused()

    async def renew(self, failed: _Sessions) -> _Sessions:
        """New sessions after a failed call, made once however many calls failed together."""
        async with self._lock:
            if self._current is failed or self._current is None:
                await self._replace(_quiet)
            assert self._current is not None
            return self._current

    async def _replace(self, emit: Emit) -> None:
        fresh = _Sessions()
        try:
            await fresh.start(self._settings, emit)
        except BaseException:
            await fresh.close()
            raise
        if self._current is not None:
            self._retired.append(self._current)
        self._current = fresh
        await self._close_unused()

    async def _close_unused(self) -> None:
        unused = [s for s in self._retired if s.users == 0]
        self._retired = [s for s in self._retired if s.users]
        for sessions in unused:
            await sessions.close()

    async def close(self) -> None:
        if self._current is not None:
            self._retired.append(self._current)
            self._current = None
        for sessions in self._retired:
            await sessions.close()
        self._retired = []


def _quiet(*_: Any, **__: Any) -> None:
    """Reconnecting inside a call is not a step of the scan."""


async def _saved_sign_in(settings: Settings, url: SecretStr, emit: Emit) -> SecretStr | None:
    """A current access token from the saved sign-in, refreshed by the SDK if it has expired."""
    try:
        auth = await stored_auth(settings, url.get_secret_value())
        token = await auth.get_access_token() if auth is not None else None
    except Exception as exc:  # a damaged store or a failed refresh must not stop the scan
        emit("mcp", f"Could not read the Tickertape sign-in: {_reason(exc)}", level="warning")
        return None
    if token is None:
        emit(
            "mcp",
            "Not signed in to Tickertape: run `finlab-quant tickertape-login`",
            level="warning",
        )
        return None
    return SecretStr(token)

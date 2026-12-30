"""One MCP session per server for the length of a scan, with every call logged.

Server replies are data only. Events and exceptions never carry a URL, a token or the server's
own error text.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, Callable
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

# The only Tickertape tools ever called: read-only market data.
TICKERTAPE_RESOLVE = "in_resolve_sid_read"
TICKERTAPE_SCREEN = "in_screen_stocks_read"
TICKERTAPE_NEWS = "in_market_news_read"
TICKERTAPE_QUOTE = "in_stock_overview_read"
TICKERTAPE_TOOLS = frozenset(
    {TICKERTAPE_RESOLVE, TICKERTAPE_SCREEN, TICKERTAPE_NEWS, TICKERTAPE_QUOTE}
)

Server = Literal["live", "history", "tickertape"]
Connect = Callable[[], AbstractAsyncContextManager[Client]]

CALL_TIMEOUT = 20.0
CONNECT_TIMEOUT = 20.0
CLOSE_TIMEOUT = 5.0
MAX_REPLY_CHARS = 1_000_000
LOGGED_ITEMS = 3


class ToolError(RuntimeError):
    """A tool call that gave no usable answer. The text is safe to show."""


class Tools(Protocol):
    def available(self, server: Server) -> bool: ...

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any: ...


class _McpTools:
    def __init__(self, clients: dict[Server, Client], emit: Emit) -> None:
        self._clients = clients
        self._emit = emit

    def available(self, server: Server) -> bool:
        return server in self._clients

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        """Parsed JSON (object or list). Raises ``ToolError`` for anything else."""
        if server == "tickertape" and tool not in TICKERTAPE_TOOLS:
            raise ToolError(f"{tool} is not an allowed Tickertape tool")
        client = self._clients.get(server)
        if client is None:
            raise ToolError(f"the {server} MCP server is not connected")
        subject = arguments.get("symbol") or arguments.get("indexName") or ""
        label = f"{tool}({subject})"
        data: dict[str, Any] = {"server": server, "tool": tool, "arguments": arguments}
        started = time.monotonic()
        try:
            result = await _request(client, tool, arguments)
            reply = _parse(result, text_allowed=server == "tickertape")
        except Exception as exc:
            reason = _reason(exc)
            self._emit("mcp", f"{label} → failed: {reason}", data, level="warning")
            raise ToolError(f"{tool} failed: {reason}") from None
        elapsed = round((time.monotonic() - started) * 1000)
        self._emit("mcp", f"{label} → ok in {elapsed} ms", {**data, "reply": _trim(reply)})
        return reply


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


@asynccontextmanager
async def open_tools(settings: Settings, emit: Emit) -> AsyncGenerator[Tools]:
    """Connect to every configured server. A missing one is a warning, never a failure."""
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
    done = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    clients: dict[Server, Client] = {}
    try:
        for server, url, token, setting in servers:
            if url is None:
                emit("mcp", f"{setting} is not set: no {server} data", level="warning")
                continue
            if server == "tickertape" and token is None:
                # The sign-in is for the bare origin, the tools live at its /mcp path, so the
                # SDK cannot attach the token itself: send it as a bearer header instead.
                token = await _saved_sign_in(settings, url, emit)
                if token is None:
                    continue
            connect = _connector(url, token)
            ready: asyncio.Future[Client] = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(_hold(connect, ready, done))
            tasks.append(task)
            waiting: set[asyncio.Future[Any]] = {ready, task}
            await asyncio.wait(waiting, timeout=CONNECT_TIMEOUT, return_when="FIRST_COMPLETED")
            error = ready.exception() if ready.done() else None
            if ready.done() and error is None:
                clients[server] = ready.result()
                emit("mcp", f"Connected to the {server} MCP server", level="success")
                continue
            reason = _reason(error) if error else "no connection in time"
            task.cancel()
            emit("mcp", f"Could not connect to the {server} MCP server: {reason}", level="warning")
        yield _McpTools(clients, emit)
    finally:
        done.set()
        if tasks:
            _, stuck = await asyncio.wait(tasks, timeout=CLOSE_TIMEOUT)
            for task in stuck:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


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

"""Ready results, the live window, remembered figures and the limits on both."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client
from mcp.server import MCPServer

from finlab_quant.config import Settings
from finlab_quant.llm import ScreeningContext
from finlab_quant.market_calendar import IST
from finlab_quant.schemas import ScreenerOutput
from live_dashboard import mcp_tools, pipeline, server
from live_dashboard.catalysts import _ClaudeScreener
from live_dashboard.mcp_tools import ALLOWED_TOOLS, REMEMBER_SECONDS, ToolError, ToolPool
from live_dashboard.mock import MockTools, mock_sources
from live_dashboard.models import ScanError, ScanResult
from live_dashboard.pipeline import Mode, Sources, run_scan
from live_dashboard.screener import run_agent2
from live_dashboard.trades import TradeBook
from live_dashboard.watch import Watch, as_shown, changes, reprice

NOW = datetime(2026, 12, 30, 11, 0, tzinfo=IST)


def quiet(*_: Any, **__: Any) -> None:
    pass


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, state_dir=tmp_path / "var", scan_poll_minutes=0)


async def scanned(settings: Settings, at: datetime = NOW) -> ScanResult:
    sources = mock_sources(settings, at, delay=0)
    return await run_scan("r", "live", "Nifty 50", sources, quiet, at)


def with_status(result: ScanResult, symbol: str, status: Any) -> ScanResult:
    rows = tuple(
        r.model_copy(update={"buy_status": status}) if r.symbol == symbol else r
        for r in result.rows
    )
    return result.model_copy(update={"rows": rows})


# ----------------------------------------------------------------------------- results


class Busy:
    """Counts how many calls are in progress at once, so the speed of the PC does not matter."""

    def __init__(self, work: Callable[..., Any]) -> None:
        self._work, self._now, self.most = work, 0, 0

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self._now += 1
        self.most = max(self.most, self._now)
        try:
            return await self._work(*args, **kwargs)
        finally:
            self._now -= 1


async def test_the_scan_is_timed_and_works_side_by_side(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scan(at_once: int) -> tuple[ScanResult, int, int]:
        limited = settings.model_copy(update={"max_concurrent_agents": at_once})
        sources = mock_sources(limited, NOW, delay=0.02)
        news, figures = Busy(sources.screener.screen), Busy(run_agent2)
        monkeypatch.setattr(sources.screener, "screen", news)
        monkeypatch.setattr(pipeline, "run_agent2", figures)
        result = await run_scan("r", "mock", "x", sources, quiet, NOW)
        return result, news.most, figures.most

    result, *together = await scan(4)
    assert {"Company graph", "Filings and news", "Total"} <= {t.step for t in result.timings}
    assert len(result.rows) > 4  # enough stocks to reach the limit
    assert together == [4, 4]  # each agent works on as many as allowed, and no more
    one_by_one, *alone = await scan(1)
    assert alone == [1, 1]
    assert [r.symbol for r in result.rows] == [r.symbol for r in one_by_one.rows]


async def test_levels_of_an_earlier_day_are_never_offered(settings: Settings) -> None:
    result = await scanned(settings)
    assert as_shown(result, NOW + timedelta(hours=3)) is result
    later = as_shown(result, NOW + timedelta(days=1))
    assert {r.buy_status for r in later.rows if r.levels} == {"Expired"}
    assert [r for r in later.rows if not r.levels] == [r for r in result.rows if not r.levels]


async def test_changes_are_named(settings: Settings) -> None:
    result = await scanned(settings)
    assert changes(None, result) == []
    assert changes(result, result) == []
    moved = with_status(result, "INFY", "Setup failed")
    fewer = moved.model_copy(update={"rows": tuple(r for r in moved.rows if r.symbol != "TCS")})
    assert set(changes(result, fewer)) == {
        "INFY: In buy zone → Setup failed",
        "TCS: no longer in the results",
    }


async def test_reprice_updates_every_row(settings: Settings) -> None:
    result = await scanned(settings)
    old = tuple(r.model_copy(update={"price": 1.0}) for r in result.rows)
    renewed = await reprice(result.model_copy(update={"rows": old}), MockTools(NOW, quiet, 0), NOW)
    assert [r.price for r in renewed.rows] == [r.price for r in result.rows]


# ----------------------------------------------------------------------------- watching


class Desk:
    """Counts the work a watch asks for."""

    def __init__(self, settings: Settings, result: ScanResult, *, is_open: bool = True) -> None:
        self.result, self.scans, self.prices = result, 0, 0
        self.now = NOW
        self.error: Exception | None = None
        self.watch = Watch(
            settings,
            scan=self.scan,
            reprice=self.reprice,
            market_open=lambda _: is_open,
            now=lambda: self.now,
        )

    async def scan(self, index: str) -> ScanResult:
        self.scans += 1
        if self.error:
            raise self.error
        return self.result.model_copy(update={"as_of": self.now, "index": index})

    async def reprice(self, result: ScanResult, now: datetime) -> ScanResult:
        self.prices += 1
        return with_status(result, "INFY", "Wait for pullback")


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not condition():  # noqa: ASYNC110 - it watches plain counters
            await asyncio.sleep(0.005)


async def read(stream: AsyncGenerator[str], name: str) -> dict[str, Any]:
    async with asyncio.timeout(3):
        while True:
            message = await anext(stream)
            if message.startswith(f"event: {name}\n"):
                found: dict[str, Any] = json.loads(message.split("data: ", 1)[1])
                return found


async def test_a_watch_scans_then_reprices_then_rests(settings: Settings) -> None:
    desk = Desk(settings, await scanned(settings))
    desk.watch.seconds = 0.05  # type: ignore[assignment]
    assert desk.watch.latest() is None
    stream = desk.watch.stream("Nifty 50")
    assert (await read(stream, "result"))["index"] == "Nifty 50"
    await until(lambda: desk.prices >= 2)
    assert desk.scans == 1  # prices only, until the scan is old
    while "INFY: In buy zone → Wait for pullback" not in (await read(stream, "state"))["changes"]:
        pass
    desk.now += timedelta(minutes=6)
    await until(lambda: desk.scans == 2)
    # The page is hidden: nothing more is asked for.
    await stream.aclose()
    await until(lambda: desk.watch._task is not None and desk.watch._task.done())
    asked = (desk.scans, desk.prices)
    await asyncio.sleep(0.15)
    assert (desk.scans, desk.prices) == asked
    # The next page gets the result before any new work is done.
    again = desk.watch.stream("Nifty 50")
    assert (await anext(again)).startswith("event: result")
    await again.aclose()
    await desk.watch.close()


async def test_no_prices_are_asked_for_when_the_market_is_shut(settings: Settings) -> None:
    desk = Desk(settings, await scanned(settings), is_open=False)
    desk.watch.seconds = 0.02  # type: ignore[assignment]
    stream = desk.watch.stream("Nifty 50")
    await read(stream, "result")
    await asyncio.sleep(0.1)
    assert (desk.scans, desk.prices) == (1, 0)
    assert (await read(stream, "state"))["market_open"] is False
    await stream.aclose()
    await desk.watch.close()


async def test_a_failed_refresh_keeps_the_old_result_and_says_so(settings: Settings) -> None:
    desk = Desk(settings, await scanned(settings))
    desk.watch.offer(desk.result)
    desk.watch._due.clear()
    desk.now += timedelta(minutes=10)
    desk.error = ScanError("Neo4j is not running")
    stream = desk.watch.stream("Nifty 50")
    assert (await read(stream, "result"))["rows"]
    await until(lambda: desk.scans == 1)
    while (told := await read(stream, "state"))["phase"] != "waiting" or not told["error"]:
        pass
    assert told["error"] == "Neo4j is not running"
    assert desk.watch.latest() is not None
    await stream.aclose()
    desk.error = RuntimeError("https://secret.example/?key=1")
    desk.watch._due.clear()
    stream = desk.watch.stream("Nifty 50")
    while "RuntimeError" not in ((told := await read(stream, "state"))["error"] or ""):
        pass
    assert "secret" not in told["error"]
    await stream.aclose()
    await desk.watch.close()


# ----------------------------------------------------------------------------- the server


def app_for(settings: Settings, delay: float = 0) -> Any:
    def sources(mode: Mode, now: datetime) -> Sources:
        return mock_sources(settings, now, delay=delay)

    return server.create_app(settings, make_sources=sources, index_names=lambda _: ["Nifty 50"])


@asynccontextmanager
async def page(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000"
        ) as http,
    ):
        yield http


def live_endpoint(app: Any) -> Any:
    return next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/live")


async def test_the_live_window_records_no_paper_trades(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "now_ist", lambda: NOW)
    app = app_for(settings)
    async with page(app) as http:
        stream = (await live_endpoint(app)(index="Nifty 50")).body_iterator
        shown = await read(stream, "result")
        assert any(row["levels"] for row in shown["rows"])
        assert not TradeBook(settings).path.exists()
        assert not (settings.state_dir / "daily_scan" / "reports").exists()
        ready = (await http.get("/api/state")).json()
        assert ready["running"] is False
        assert ready["latest"]["live"]["rows"] == shown["rows"]
        # The same scan, started by a person, leaves a report, but no trade until they ask for one.
        started = await http.post("/api/scan", json={"mode": "live", "index": "Nifty 50"})
        await http.get(f"/api/runs/{started.json()['run_id']}/events")
        assert (settings.state_dir / "daily_scan" / "reports").exists()
        assert not TradeBook(settings).path.exists()
        await stream.aclose()


async def test_a_person_takes_over_or_replaces_an_automatic_scan(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "now_ist", lambda: NOW)
    for body, trades in (
        ({"mode": "live", "index": "Nifty 50"}, True),
        ({"mode": "mock", "index": "Nifty 50"}, False),
    ):
        TradeBook(settings).path.unlink(missing_ok=True)
        (settings.state_dir / "daily_scan" / "latest_live.json").unlink(missing_ok=True)
        app = app_for(settings, delay=0.02)
        async with page(app) as http:
            stream = (await live_endpoint(app)(index="Nifty 50")).body_iterator
            assert (await read(stream, "state"))["phase"] == "scanning"
            await asyncio.sleep(0.02)
            started = await http.post("/api/scan", json=body)
            assert started.status_code == 202
            log = (await http.get(f"/api/runs/{started.json()['run_id']}/events")).text
            assert "event: result" in log
            assert ("press Start paper trade" in log) is trades
            await stream.aclose()


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
async def test_other_websites_cannot_watch(settings: Settings, site: str) -> None:
    async with page(app_for(settings)) as http:
        for path in ("/api/live?index=x", "/api/state", "/api/trades"):
            assert (await http.get(path, headers={"Sec-Fetch-Site": site})).status_code == 403


async def test_watching_can_be_switched_off(settings: Settings) -> None:
    off = settings.model_copy(update={"scan_watch_seconds": 0})
    async with page(app_for(off)) as http:
        assert (await http.get("/api/live", params={"index": "x"})).status_code == 404
        assert (await http.get("/api/live")).status_code == 422


def test_the_dashboard_never_loads_the_broker() -> None:
    code = (
        "import sys, live_dashboard.server, live_dashboard.checkup\n"
        "print([m for m in sys.modules if 'kite' in m or m.startswith('finlab_quant.')"
        " and m.split('.')[1] in "
        "('adapters', 'approvals', 'kite_ticker', 'orchestrator', 'runtime', 'hitl_gateway')])"
    )
    done = subprocess.run(  # noqa: S603 - our own code
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"


# ----------------------------------------------------------------------------- the pool


class Exchange:
    """An in-process NSE server that counts connections and calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.connections = self.closed = 0
        self.dead: set[int] = set()
        mcp = MCPServer("nse")

        @mcp.tool()
        async def get_index_valuation(indexName: str) -> str:
            self.calls.append(indexName)
            await asyncio.sleep(0.01)
            if indexName == "bad":
                return json.dumps({"error": "x"})
            return json.dumps({"pe": 20})

        @mcp.tool()
        async def get_stock_history(symbol: str) -> str:
            self.calls.append(symbol)
            return "{}"

        exchange = self

        def connector(url: Any, token: Any) -> Any:
            @asynccontextmanager
            async def connect() -> AsyncGenerator[Any]:
                exchange.connections += 1
                number = exchange.connections
                async with Client(mcp) as client:

                    class Line:
                        async def call_tool(self, tool: str, arguments: Any) -> Any:
                            if number in exchange.dead:
                                raise ConnectionError("dropped")
                            return await client.call_tool(tool, arguments)

                    yield Line()
                exchange.closed += 1

            return connect

        monkeypatch.setattr(mcp_tools, "_connector", connector)


@pytest.fixture
def exchange(monkeypatch: pytest.MonkeyPatch) -> Exchange:
    return Exchange(monkeypatch)


def pool_for() -> ToolPool:
    return ToolPool(Settings(_env_file=None, nse_mcp_url="https://h.example/mcp"))


async def test_sessions_and_daily_figures_are_reused(exchange: Exchange) -> None:
    pool = pool_for()
    seen: list[str] = []

    def emit(_kind: str, message: str, *_: Any, **__: Any) -> None:
        seen.append(message)

    async with pool.open(emit) as tools:
        ask = [tools.call("history", "get_index_valuation", {"indexName": "IT"}) for _ in range(5)]
        assert await asyncio.gather(*ask) == [{"pe": 20}] * 5
    async with pool.open(emit) as tools:
        await tools.call("history", "get_index_valuation", {"indexName": "IT"})
        for _ in range(2):  # a failure is not remembered
            with pytest.raises(ToolError):
                await tools.call("history", "get_index_valuation", {"indexName": "bad"})
    assert exchange.calls == ["IT", "bad", "bad"]
    assert exchange.connections == 1
    assert any("from memory" in message for message in seen)
    await pool.close()
    assert exchange.closed == 1


async def test_a_dropped_session_is_replaced_during_the_call(
    exchange: Exchange, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_tools, "RENEW_AFTER_SECONDS", 0.0)
    pool = pool_for()
    async with pool.open(quiet) as tools:
        exchange.dead.add(1)
        ask = [tools.call("history", "get_stock_history", {"symbol": s}) for s in "ABC"]
        assert await asyncio.gather(*ask) == [{}] * 3
        assert exchange.connections == 2  # one new session, however many calls failed
    await pool.close()
    assert exchange.closed == 2


async def test_old_sessions_are_replaced(
    exchange: Exchange, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = pool_for()
    async with pool.open(quiet):
        monkeypatch.setattr(mcp_tools, "SESSION_SECONDS", 0.0)
        async with pool.open(quiet):
            assert (exchange.connections, exchange.closed) == (2, 0)  # the first is in use
    assert exchange.closed == 1
    await pool.close()


async def test_only_read_only_tools_can_be_called(exchange: Exchange) -> None:
    pool = pool_for()
    async with pool.open(quiet) as tools:
        for tool in ("place_order", "force_gc", "cm_get_stock_quote"):
            with pytest.raises(ToolError, match="not an allowed"):
                await tools.call("history", tool, {})
    await pool.close()
    every = {tool for tools in ALLOWED_TOOLS.values() for tool in tools}
    assert not [t for t in every if "write" in t or "order" in t or "place" in t]
    # A price or news item is never served from memory.
    fresh = {"cm_get_stock_quote", mcp_tools.TICKERTAPE_QUOTE, mcp_tools.TICKERTAPE_NEWS}
    assert set(REMEMBER_SECONDS) == every - fresh


async def test_claude_is_asked_once_about_the_same_texts() -> None:
    class Reasoner:
        name, asked = "model", 0

        async def screen(self, context: ScreeningContext) -> ScreenerOutput:
            self.asked += 1
            return ScreenerOutput(catalyst_score=0.5, summary="x", key_points=[])

    reasoner: Any = Reasoner()
    screener = _ClaudeScreener(reasoner)

    def context(text: str, age: float) -> ScreeningContext:
        return ScreeningContext("A", "IT", (text,), (age,))

    assert await screener.screen(context("t", 1)) == await screener.screen(context("t", 2))
    assert reasoner.asked == 1
    await screener.screen(context("other", 1))
    assert reasoner.asked == 2

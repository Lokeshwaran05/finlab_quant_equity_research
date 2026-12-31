"""The daily scan end to end in mock mode, and the dashboard's HTTP interface."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST
from live_dashboard import server
from live_dashboard.mcp_tools import Server, Tools
from live_dashboard.mock import MockTools, mock_sources
from live_dashboard.mock_trades import TODAY_SETUPS, mock_trades
from live_dashboard.models import Emit, ScanError, ScanResult, TrackedStock
from live_dashboard.pipeline import Mode, Sources, run_scan
from live_dashboard.report import COLUMNS, to_markdown

NOW = datetime(2026, 12, 28, 11, 0, tzinfo=IST)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, state_dir=tmp_path / "var", scan_poll_minutes=0)


async def mock_scan(settings: Settings) -> tuple[ScanResult, list[tuple[Any, ...]]]:
    events: list[tuple[Any, ...]] = []

    def emit(kind: str, message: str, data: Any = None, level: str = "info") -> None:
        json.dumps(data)  # every payload must be plain JSON
        events.append((kind, message, level))

    sources = mock_sources(settings, NOW, delay=0)
    return await run_scan("r1", "mock", "Nifty 50", sources, emit, NOW), events


async def test_mock_scan_shows_every_case(settings: Settings) -> None:
    result, events = await mock_scan(settings)
    rows = {row.symbol: row for row in result.rows}
    filed = {"INFY", "HDFCBANK", "BAJFINANCE", "SUNPHARMA", "TATASTEEL"}
    assert set(rows) == filed | {"TCS", "WIPRO", "MARUTI", "HEROMOTOCO"}
    assert result.routine_dropped == 1

    infy = rows["INFY"]
    assert (infy.catalyst.signal, infy.view.verdict) == ("Positive", "Good")
    assert infy.buy_status == "In buy zone"
    assert infy.levels is not None
    assert infy.levels.stop < infy.levels.buy_low < infy.levels.buy_high < infy.levels.target

    bank = rows["HDFCBANK"]
    # Tickertape has no GNPA or NIM, so lenders get no verdict.
    assert (bank.catalyst.signal, bank.view.verdict) == ("Negative", "Incomplete")
    assert bank.view.missing == ("GNPA", "NIM")
    assert (bank.buy_status, bank.levels) == ("No buy setup", None)
    for financial in (bank, rows["BAJFINANCE"]):
        assert "Debt/Equity" not in {check.metric for check in financial.view.checks}

    assert rows["SUNPHARMA"].view.verdict == "Incomplete"
    assert (rows["SUNPHARMA"].buy_status, rows["SUNPHARMA"].levels) == ("Data incomplete", None)
    assert rows["TATASTEEL"].buy_status == "Wait for pullback"
    # News: a paper's launch and whistleblower story, Tickertape's buyback, a PIB scheme.
    news = {s: rows[s].catalyst for s in ("MARUTI", "TCS", "WIPRO", "HEROMOTOCO")}
    assert {s: c.signal for s, c in news.items()} == {
        "MARUTI": "Positive",
        "TCS": "Negative",
        "WIPRO": "Positive",
        "HEROMOTOCO": "Positive",
    }
    assert [c.sources[0].official for c in news.values()] == [False, False, False, True]
    assert news["WIPRO"].sources[0].publisher == "Tickertape · Sample data"
    assert news["WIPRO"].summary == "Announced a buyback."
    assert news["HEROMOTOCO"].summary.startswith("Sector news:")
    # TCS's own filing is routine, and WIPRO's order filing is 30 hours old.
    assert [s.official for s in news["TCS"].sources] == [False]
    assert len(news["WIPRO"].sources) == 1
    assert "News report, not a filing: Sample data" in to_markdown(result)
    kinds = [kind for kind, _, _ in events]
    assert {"graph", "feed", "agent1", "handoff", "mcp", "agent2", "result"} <= set(kinds)
    assert not [event for event in events if event[2] == "error"]


async def test_todays_sample_trades_are_the_mock_scans_setups(settings: Settings) -> None:
    result, _ = await mock_scan(settings)
    setups = {row.symbol for row in result.rows if row.levels is not None}
    today = {t.symbol for t in mock_trades(settings, NOW) if t.scan_date == NOW.date()}
    assert today == setups == set(TODAY_SETUPS)


async def test_without_nse_history_the_warning_names_the_tickertape_stand_in(
    settings: Settings,
) -> None:
    sources = mock_sources(settings, NOW, delay=0)

    class NoHistory(MockTools):
        def available(self, server: Server) -> bool:
            return server != "history"

    @asynccontextmanager
    async def tools(emit: Emit) -> AsyncGenerator[Tools]:
        yield NoHistory(NOW, emit, 0)

    sources = dataclasses.replace(sources, open_tools=tools)
    result = await run_scan("r2", "mock", "Nifty 50", sources, lambda *_a, **_k: None, NOW)
    assert not [w for w in result.warnings if w.startswith("Not connected")]
    assert any("Tickertape's daily closes" in w for w in result.warnings)


async def test_mock_scan_works_on_any_day(settings: Settings) -> None:
    for day in range(21, 28):
        now = NOW.replace(day=day)
        sources = mock_sources(settings, now, delay=0)
        result = await run_scan("r", "mock", "x", sources, lambda *_a, **_k: None, now)
        assert {row.symbol for row in result.rows if row.levels} >= {"INFY", "TATASTEEL"}


async def test_report_has_the_agreed_columns(settings: Settings) -> None:
    result, _ = await mock_scan(settings)
    text = to_markdown(result)
    assert "made-up sample" in text
    rows = [line for line in text.splitlines() if line.startswith("|")]
    assert len(rows) == 2 + len(result.rows)
    assert all(len(re.split(r"(?<!\\)\|", row)) == len(COLUMNS) + 2 for row in rows)


async def test_report_shows_the_signal_strength(settings: Settings) -> None:
    result, _ = await mock_scan(settings)
    shown = [row.technicals for row in result.rows if row.technicals]
    assert shown
    text = to_markdown(result)
    for technicals in shown:
        assert technicals.strength is not None
        assert technicals.strength.direction == technicals.trend
        assert f"{technicals.strength.text}. {technicals.summary}" in text


def test_the_page_has_the_agreed_columns_and_no_inline_code() -> None:
    page = (server.WEB / "index.html").read_text("utf-8")
    script = (server.WEB / "app.js").read_text("utf-8")
    for column in COLUMNS:
        assert column in page or column in script, column
    assert not re.search(r"<script(?![^>]*\ssrc=)|\sstyle=|\son\w+=", page)
    assert "innerHTML" not in script


# ----------------------------------------------------------------------------- HTTP


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    def sources(mode: Mode, now: datetime) -> Sources:
        found = mock_sources(settings, now, delay=0)
        if mode == "live":

            def no_graph(_index: str, _today: date) -> Sequence[TrackedStock]:
                raise ScanError("Neo4j is not running")

            return replace(found, tracked=no_graph)
        return found

    app = server.create_app(settings, make_sources=sources, index_names=lambda _: ["Nifty 50"])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as http:
        yield http


async def read_events(http: httpx.AsyncClient, run_id: str, last: str = "0") -> list[list[str]]:
    reply = await http.get(f"/api/runs/{run_id}/events", headers={"Last-Event-ID": last})
    assert reply.headers["content-type"].startswith("text/event-stream")
    return [block.splitlines() for block in reply.text.strip().split("\n\n")]


async def test_scan_streams_events_then_the_result(client: httpx.AsyncClient) -> None:
    started = await client.post("/api/scan", json={"mode": "mock", "index": "Nifty 50"})
    assert started.status_code == 202
    run_id = started.json()["run_id"]
    busy = await client.post("/api/scan", json={"mode": "mock", "index": "Nifty 50"})
    assert busy.status_code == 409
    blocks = await read_events(client, run_id)
    names = [line.removeprefix("event: ") for b in blocks for line in b if line[:6] == "event:"]
    assert names[-2:] == ["result", "end"]
    assert names.count("log") > 20
    # A page that reconnects gets only what it has not seen.
    rest = await read_events(client, run_id, last="10")
    assert rest[0][0] == "id: 11"
    state = (await client.get("/api/state")).json()
    assert state["running"] is False
    assert len(state["latest"]["mock"]["rows"]) == 9
    assert state["latest"]["live"] is None


async def test_failure_is_shown_and_the_next_scan_can_start(client: httpx.AsyncClient) -> None:
    run_id = (await client.post("/api/scan", json={"mode": "live", "index": "x"})).json()["run_id"]
    blocks = await read_events(client, run_id)
    assert blocks[-2][0] == "event: failed"
    assert "Neo4j is not running" in blocks[-2][1]
    again = await client.post("/api/scan", json={"mode": "mock", "index": "Nifty 50"})
    assert again.status_code == 202
    await asyncio.sleep(0)


async def test_other_websites_are_refused(client: httpx.AsyncClient) -> None:
    body = {"mode": "mock", "index": "Nifty 50"}
    other = await client.post("/api/scan", json=body, headers={"Origin": "https://evil.example"})
    assert other.status_code == 403
    host = await client.get("/api/state", headers={"Host": "evil.example"})
    assert host.status_code == 400
    page = await client.get("/")
    assert page.status_code == 200
    assert "default-src 'self'" in page.headers["content-security-policy"]


async def test_events_arrive_while_the_scan_runs() -> None:
    run = server.Run("mock", "x")
    stream = run.stream(0)
    run.emit("run", "first")
    assert "first" in await anext(stream)
    waiting = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0)
    assert not waiting.done()
    run.emit("run", "second")
    assert "second" in await asyncio.wait_for(waiting, 1)
    await stream.aclose()

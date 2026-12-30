"""Local dashboard for the daily scan. It reads market data and never touches a broker.

Buy setups of live scans are followed as paper trades: bookkeeping only.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from finlab_quant.config import Settings
from finlab_quant.market_calendar import now_ist
from finlab_quant.schemas import to_plain
from finlab_quant.security import configure_logging

from .catalysts import FilingArchive, Screener, build_screener, collect
from .graph import load_settings, read_index_names
from .mcp_tools import ToolPool, open_tools
from .mock import mock_sources
from .mock_trades import mock_trades
from .models import Event, EventKind, Level, ScanError, ScanResult
from .pipeline import (
    Mode,
    Sources,
    filing_archive,
    live_sources,
    load_result,
    run_scan,
    save_latest,
    save_result,
)
from .report import to_markdown
from .screener import refresh_status
from .trades import CLOSED, Tracker, TradeBook, trades_from
from .watch import Watch, reprice

log = logging.getLogger(__name__)
WEB = Path(__file__).parent / "web"
HOST = "127.0.0.1"  # this PC only: the page has no login
KEEP_ALIVE_SECONDS = 15.0
INDEX_NAMES_SECONDS = 600.0  # the graph changes when a script loads it, not by the minute
MAX_RUNS = 4  # whose log can still be read
SourceFactory = Callable[[Mode, datetime], Sources]


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Mode
    index: str = Field(min_length=1, max_length=100)


class Run:
    """One scan and its event history, so a page that connects late still sees everything."""

    def __init__(self, mode: Mode, index: str, *, automatic: bool = False) -> None:
        # Started by the live window, not by a person: it leaves no report and no paper trades.
        self.automatic = automatic
        self.task: asyncio.Task[None] | None = None
        self.id, self.mode, self.index = uuid.uuid4().hex[:12], mode, index
        self.events: list[Event] = []
        self.result: ScanResult | None = None
        self.failure: str | None = None
        self.done = False
        self._changed = asyncio.Event()

    def emit(
        self,
        kind: EventKind,
        message: str,
        data: dict[str, Any] | None = None,
        level: Level = "info",
    ) -> None:
        self.events.append(
            Event(
                seq=len(self.events) + 1,
                time=now_ist(),
                kind=kind,
                level=level,
                message=message,
                data=data,
            )
        )
        self._wake()

    def finish(self) -> None:
        self.done = True
        self._wake()

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def stream(self, after: int) -> AsyncGenerator[str]:
        """Server-sent events from number ``after`` on."""
        while True:
            changed = self._changed
            while after < len(self.events):
                event = self.events[after]
                after += 1
                yield f"id: {event.seq}\nevent: log\ndata: {event.model_dump_json()}\n\n"
            if self.done:
                break
            try:
                await asyncio.wait_for(changed.wait(), KEEP_ALIVE_SECONDS)
            except TimeoutError:
                yield ": still running\n\n"
        if self.result is not None:
            yield f"event: result\ndata: {self.result.model_dump_json()}\n\n"
        else:
            failure = JSONResponse({"message": self.failure or "The scan failed."}).body
            yield f"event: failed\ndata: {bytes(failure).decode()}\n\n"
        yield "event: end\ndata: {}\n\n"


def _discard(*_: Any, **__: Any) -> None:
    """An ``emit`` for work that is not part of a run."""


def create_app(
    settings: Settings,
    *,
    make_sources: SourceFactory | None = None,
    index_names: Callable[[Settings], list[str]] = read_index_names,
    archive: FilingArchive | None = None,
) -> FastAPI:
    store = archive or filing_archive(settings)
    runs: dict[str, Run] = {}
    tasks: set[asyncio.Task[None]] = set()
    current: list[Run] = []
    book = TradeBook(settings)
    tracker = Tracker(settings, book)
    pool = ToolPool(settings)
    judge: list[tuple[Screener, str | None]] = []  # one for all scans, so it can remember
    names: list[tuple[float, list[str]]] = []

    def default_sources(mode: Mode, now: datetime) -> Sources:
        if mode == "mock":
            return mock_sources(settings, now)
        if not judge:
            judge.append(build_screener(settings))
        return live_sources(settings, store, pool, judge[0])

    sources_for = make_sources or default_sources

    async def poll() -> None:
        """NSE's feed restarts at midnight, so filings are saved while the page is running."""
        while True:
            try:
                await collect(settings, store, now_ist(), _discard)
            except Exception as exc:
                log.warning("saving filings failed: %s", type(exc).__name__)
            await asyncio.sleep(settings.scan_poll_minutes * 60)

    async def follow() -> None:
        """Moves the paper trades while the page is running."""
        while True:
            try:
                await tracker.tick(now_ist())
            except Exception as exc:
                log.warning("following paper trades failed: %s", type(exc).__name__)
            await asyncio.sleep(settings.scan_track_seconds)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        background = [asyncio.create_task(poll())] if settings.scan_poll_minutes else []
        if settings.scan_track_seconds:
            background.append(asyncio.create_task(follow()))
        yield
        await watch.close()
        for task in (*tasks, *background):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await pool.close()

    app = FastAPI(
        title="Daily scan", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        origin = request.headers.get("origin")
        if (
            request.method == "POST"
            and origin
            and urlsplit(origin).netloc != request.headers.get("host")
        ):
            return JSONResponse({"error": "another website may not start a scan"}, 403)
        # A GET carries no Origin, but watching starts scans too, so ask where it comes from.
        site = request.headers.get("sec-fetch-site", "same-origin")
        if request.url.path.startswith("/api/") and site not in ("same-origin", "none"):
            return JSONResponse({"error": "another website may not use this page"}, 403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    # Another website must not be able to reach this page through a host name of its own.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    def trades_today() -> dict[str, int]:
        today = now_ist().date()
        statuses = [trade.status for trade in book.load() if trade.scan_date == today]
        return {
            "waiting": statuses.count("Waiting"),
            "open": statuses.count("Open"),
            "closed": sum(status in CLOSED for status in statuses),
        }

    @app.get("/api/trades")
    async def trades(mode: Mode = "live") -> dict[str, Any]:
        now = now_ist()
        found = mock_trades(settings, now) if mode == "mock" else book.load()
        found.sort(
            key=lambda t: (t.scan_date, t.entry_time or t.scanned_at, t.symbol), reverse=True
        )
        checked = tracker.last_check
        return {
            "mode": mode,
            "sample": mode == "mock",
            "trades": [trade.model_dump(mode="json") for trade in found],
            "cost_bps_per_side": settings.sim_cost_bps_per_side,
            "capital_note": (
                f"Each trade buys as many shares as keep the loss from the top of the buy zone to "
                f"the stop within {settings.risk_per_trade_pct:g}% of INR "
                f"{settings.trading_capital_inr:,.0f}, spending at most INR "
                f"{settings.max_capital_per_trade_inr:,.0f} on one trade."
            ),
            "tracking": {
                "enabled": settings.scan_track_seconds > 0,
                "market_open": tracker.market_open(now),
                "last_check": checked.isoformat() if checked else None,
            },
        }

    async def known_indices() -> list[str]:
        if names and time.monotonic() - names[0][0] < INDEX_NAMES_SECONDS:
            return names[0][1]
        try:
            found = await asyncio.to_thread(index_names, settings)
        except ScanError:
            return []
        names[:] = [(time.monotonic(), found)]
        return found

    async def record(run: Run, result: ScanResult) -> None:
        try:
            added = await book.add(trades_from(result))
        except OSError as exc:
            log.warning("saving paper trades failed: %s", type(exc).__name__)
            run.emit("trade", "The paper trades could not be saved", level="warning")
            return
        if not added:
            return
        setups = "buy setup" if added == 1 else "buy setups"
        message = f"{added} {setups} will be followed as paper trades"
        if settings.scan_track_seconds:
            run.emit("trade", message)
        else:
            run.emit("trade", f"{message}, but tracking is off", level="warning")

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        indices = await known_indices()
        run = next((run for run in current if not run.automatic), None)
        latest = {"live": watch.latest(), "mock": latest_mock[0]}
        return {
            "running": run is not None,
            "run_id": run.id if run else None,
            "run_mode": run.mode if run else None,
            "indices": indices or [settings.scan_index],
            "default_index": settings.scan_index,
            "latest": {mode: to_plain(r) if r else None for mode, r in latest.items()},
            "trades_today": trades_today(),
            "watch_seconds": settings.scan_watch_seconds,
            "live_ready": {
                "graph": bool(indices),
                "prices": settings.nse_live_mcp_url is not None,
                "history": settings.nse_mcp_url is not None,
                "fundamentals": settings.tickertape_mcp_url is not None
                and settings.tickertape_tool is not None,
                "llm": settings.llm_provider == "anthropic" and bool(settings.llm_model),
            },
        }

    async def execute(run: Run) -> None:
        try:
            now = now_ist()
            sources = sources_for(run.mode, now)
            result = await run_scan(run.id, run.mode, run.index, sources, run.emit, now)
            if run.automatic:
                save_latest(result, settings)
            else:
                path = save_result(result, settings, to_markdown(result))
                run.emit("result", f"Report saved: {path.as_posix()}")
                if run.mode == "live":
                    await record(run, result)
            run.result = result
            if run.mode == "mock":
                latest_mock[0] = result
            elif not run.automatic:
                watch.offer(result)
        except ScanError as exc:
            run.failure = str(exc)
            run.emit("run", run.failure, level="error")
        except Exception as exc:
            log.exception("scan %s failed", run.id)
            run.failure = f"The scan failed ({type(exc).__name__}). See the terminal for details."
            run.emit("run", run.failure, level="error")
        finally:
            if run.result is None and run.failure is None:
                run.failure = "The scan was stopped."
            current.remove(run)
            run.finish()

    def start(run: Run) -> asyncio.Task[None]:
        current.append(run)
        while len(runs) >= MAX_RUNS:
            del runs[next(iter(runs))]
        runs[run.id] = run
        run.task = asyncio.create_task(execute(run))
        tasks.add(run.task)
        run.task.add_done_callback(tasks.discard)
        return run.task

    async def automatic_scan(index: str) -> ScanResult:
        while current:  # a scan someone started goes first
            running = current[0]
            if running.task is not None:
                await asyncio.wait({running.task})
            if running.mode == "live" and running.index == index and running.result:
                return running.result
        run = Run("live", index, automatic=True)
        await asyncio.wait({start(run)})
        if run.result is None:
            raise ScanError(run.failure or "The scan failed.")
        return run.result

    async def new_prices(result: ScanResult, now: datetime) -> ScanResult:
        async with pool.open(_discard) as tools:
            return await reprice(result, tools, now)

    latest_mock = [load_result(settings, "mock")]
    watch = Watch(
        settings,
        scan=automatic_scan,
        reprice=new_prices,
        market_open=tracker.market_open,
        saved=load_result(settings, "live"),
        now=lambda: now_ist(),
    )

    @app.post("/api/scan", status_code=202)
    async def scan(body: ScanRequest) -> Response:
        running = current[0] if current else None
        if running is not None and not running.automatic:
            return JSONResponse({"error": "a scan is already running"}, 409)
        if running is not None and running.task is not None:
            if (running.mode, running.index) == (body.mode, body.index):
                running.automatic = False  # the person's from here on, with report and trades
                return JSONResponse({"run_id": running.id}, 202)
            running.task.cancel()
            await asyncio.wait({running.task})
            if current:
                return JSONResponse({"error": "a scan is already running"}, 409)
        run = Run(body.mode, body.index)
        start(run)
        return JSONResponse({"run_id": run.id}, 202)

    @app.get("/api/live")
    async def live(index: str = Query(min_length=1, max_length=100)) -> Response:
        """Watch an index: open only while the page is in view."""
        if not settings.scan_watch_seconds:
            return JSONResponse({"error": "live updates are off (SCAN_WATCH_SECONDS=0)"}, 404)
        if watch.full():
            return JSONResponse({"error": "too many pages are open"}, 429)
        return StreamingResponse(watch.stream(index), media_type="text/event-stream")

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str, last_event_id: str = Header(default="0")) -> Response:
        run = runs.get(run_id)
        if run is None:
            return JSONResponse({"error": "no such run"}, 404)
        after = int(last_event_id) if last_event_id.isdecimal() else 0
        return StreamingResponse(run.stream(after), media_type="text/event-stream")

    @app.post("/api/prices")
    async def prices() -> dict[str, Any]:
        """New prices for the rows of the latest live scan that have buy levels."""
        result = load_result(settings, "live")
        rows = [row for row in result.rows if row.levels] if result else []
        if result is None or not rows:
            return {"rows": []}
        now = now_ist()
        prices_only = settings.model_copy(update={"nse_mcp_url": None})  # NSE, else Tickertape
        async with open_tools(prices_only, _discard) as tools:
            fresh = [await refresh_status(r, tools, now, result.as_of.date()) for r in rows]
        keys = {"symbol", "price", "price_time", "buy_status"}
        return {"rows": [row.model_dump(mode="json", include=keys) for row in fresh]}

    app.mount("/", StaticFiles(directory=WEB, html=True))
    return app


def serve(port: int) -> None:
    settings = load_settings()
    configure_logging(settings.secret_values(), logging.WARNING)
    print(f"Daily scan dashboard: http://localhost:{port}  (Ctrl+C stops it)", flush=True)
    uvicorn.run(
        create_app(settings),
        host=HOST,
        port=port,
        log_level="warning",
        timeout_graceful_shutdown=2,
    )

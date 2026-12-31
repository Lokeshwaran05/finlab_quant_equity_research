"""Local dashboard for the daily scan. It reads market data and never touches a broker.

Buy setups of live scans are followed as paper trades: bookkeeping only.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from datetime import date, datetime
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
from finlab_quant.feeds import tls_context
from finlab_quant.market_calendar import IST, now_ist
from finlab_quant.schemas import to_plain
from finlab_quant.security import configure_logging

from .catalysts import FilingArchive, Screener, build_screener, collect
from .graph import close_graph, load_settings, read_index_names
from .mcp_tools import ToolPool, Tools
from .mock import mock_sources
from .mock_trades import mock_trades
from .models import Event, EventKind, Level, ScanError, ScanResult, TradeLevels
from .pipeline import Sources, filing_archive, live_sources, run_scan, save_report
from .quotes import Quote, live_quotes
from .report import to_markdown
from .screener import buy_status_for
from .store import Mode, ScanStore
from .trades import CLOSED, UNSETTLED, Tracker, TradeBook, TradeRefused, trade_from
from .watch import Watch, as_shown, reprice

log = logging.getLogger(__name__)
WEB = Path(__file__).parent / "web"
HOST = "127.0.0.1"  # this PC only: the page has no login
KEEP_ALIVE_SECONDS = 15.0
INDEX_NAMES_SECONDS = 600.0  # the graph changes when a script loads it, not by the minute
MAX_RUNS = 4  # whose log can still be read
SourceFactory = Callable[[Mode, datetime], Sources]
QuoteTools = Callable[[], AbstractAsyncContextManager[Tools]]
MAX_QUOTE_SYMBOLS = 200


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Mode
    index: str = Field(min_length=1, max_length=100)


class TradeRequest(BaseModel):
    """A person's request to follow one row of the scan they are looking at as a paper trade."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=40)
    symbol: str = Field(min_length=1, max_length=40)


class ExitRequest(BaseModel):
    """A person's request to end one of their paper trades now."""

    model_config = ConfigDict(extra="forbid")

    trade_id: str = Field(min_length=1, max_length=60)


class QuotesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols: list[str] = Field(min_length=1, max_length=MAX_QUOTE_SYMBOLS)
    # Whose buy levels to judge: for each stock, the first of these scans that has it.
    run_ids: list[str] = Field(default_factory=list, max_length=20)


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
    quote_tools: QuoteTools | None = None,
) -> FastAPI:
    store = archive or filing_archive(settings)
    kept = ScanStore(settings)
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
        close_graph()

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

    def offer_trades(run: Run, result: ScanResult) -> None:
        setups = sum(1 for row in result.rows if row.levels and row.levels.quantity > 0)
        if setups:
            plural = "buy setup" if setups == 1 else "buy setups"
            run.emit("trade", f"{setups} {plural} found: press Buy to start a simulated trade")

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        indices = await known_indices()
        run = next((run for run in current if not run.automatic), None)
        latest = {"live": watch.latest(), "mock": latest_mock[0]}
        now = now_ist()
        today = [as_shown(r, now) for r in kept.latest_of_day("live", now.date())]
        return {
            "running": run is not None,
            "run_id": run.id if run else None,
            "run_mode": run.mode if run else None,
            "indices": indices or [settings.scan_index],
            "default_index": settings.scan_index,
            "latest": {mode: to_plain(r) if r else None for mode, r in latest.items()},
            "today": [to_plain(r) for r in today],  # the newest scan of every index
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

    def save_log(run: Run) -> None:
        try:
            kept.save_run(
                run.id,
                run.mode,
                run.index,
                run.events,
                automatic=run.automatic,
                failure=run.failure,
            )
        except (OSError, sqlite3.Error) as exc:  # the scan itself is fine without its log
            log.warning("saving a scan log failed: %s", type(exc).__name__)

    async def execute(run: Run) -> None:
        try:
            now = now_ist()
            sources = sources_for(run.mode, now)
            result = await run_scan(run.id, run.mode, run.index, sources, run.emit, now)
            if run.automatic:
                result = result.model_copy(update={"automatic": True})
            kept.save_scan(result)
            if not run.automatic:
                path = save_report(result, settings, to_markdown(result))
                run.emit("result", f"Report saved: {path.as_posix()}")
                if run.mode == "live":
                    offer_trades(run, result)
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
            save_log(run)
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

    latest_mock = [kept.latest("mock")]
    watch = Watch(
        settings,
        scan=automatic_scan,
        reprice=new_prices,
        market_open=tracker.market_open,
        saved=kept.latest("live"),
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

    @app.get("/api/logs")
    async def scan_logs(mode: Mode = "live", day: date | None = None) -> dict[str, Any]:
        """The saved logs of a day's scans, by default of the newest day that has any."""
        return kept.runs(mode, day)

    @app.get("/api/logs/{run_id}")
    async def scan_log(run_id: str, day: date | None = None) -> Response:
        found = kept.events(run_id, day)
        if not found:
            return JSONResponse({"error": "no such log"}, 404)
        return JSONResponse({"events": found})

    @app.get("/api/results")
    async def results(mode: Mode = "live", day: date | None = None) -> dict[str, Any]:
        """The kept scans of the recent days, or of one day however old, newest first."""
        return kept.scans(mode, day)

    @app.get("/api/results/{scan_id}")
    async def one_result(scan_id: str) -> Response:
        result = kept.scan(scan_id)
        if result is None:
            return JSONResponse({"error": "no such scan"}, 404)
        return JSONResponse(to_plain(result))

    def live_result(run_id: str) -> ScanResult | None:
        """A live scan a page may be showing: one of the last few run, the latest, or a kept one
        of today."""
        run = runs.get(run_id)
        if run is not None and run.result is not None and run.mode == "live":
            return run.result
        return kept.by_run(run_id, now_ist().date())

    @app.post("/api/trades", status_code=201)
    async def start_trade(body: TradeRequest) -> Response:
        """Follow one buy setup, at the levels the person saw, because they asked to."""
        now = now_ist()
        result = live_result(body.run_id)
        if result is None:
            return JSONResponse(
                {"error": "this scan is no longer available: check the newest one"}, 409
            )
        try:
            trade = trade_from(result, body.symbol, now)
        except TradeRefused as exc:
            return JSONResponse({"error": str(exc)}, 409)
        if not tracker.can_trade(trade):
            return JSONResponse({"error": "the market has closed for the day"}, 409)
        try:
            added = await book.add([trade])
        except (OSError, sqlite3.Error) as exc:
            log.warning("saving a paper trade failed: %s", type(exc).__name__)
            return JSONResponse({"error": "the paper trade could not be saved"}, 500)
        if not added:
            return JSONResponse(
                {"error": f"{body.symbol} is already followed as a trade today"}, 409
            )
        log.info("paper trade started for %s", body.symbol)
        return JSONResponse(trade.model_dump(mode="json"), 201)

    open_quotes = quote_tools or (lambda: pool.open(_discard))

    @app.post("/api/trades/exit")
    async def exit_trade(body: ExitRequest) -> Response:
        """End a paper trade because the person asked to: at the live price, or if it was not
        entered yet, by dropping it."""
        trade = next((t for t in book.load() if t.id == body.trade_id), None)
        if trade is None:
            return JSONResponse({"error": "this trade does not exist"}, 404)
        if trade.status not in UNSETTLED:
            return JSONResponse({"error": f"this trade has already ended: {trade.status}"}, 409)
        try:
            async with open_quotes() as tools:
                ended = await tracker.exit(tools, trade, now_ist())
        except TradeRefused as exc:
            return JSONResponse({"error": str(exc)}, 409)
        except (OSError, sqlite3.Error) as exc:
            log.warning("saving an exit failed: %s", type(exc).__name__)
            return JSONResponse({"error": "the exit could not be saved"}, 500)
        log.info("paper trade ended for %s: %s", trade.symbol, ended.status)
        return JSONResponse(ended.model_dump(mode="json"))

    @app.post("/api/quotes")
    async def quotes(body: QuotesRequest) -> dict[str, Any]:
        """Live prices for the stocks on the page, with a fresh buy status for today's setups."""
        now = now_ist()
        symbols = list(dict.fromkeys(body.symbols))
        judged: dict[str, TradeLevels | None] = {}
        for run_id in body.run_ids:
            result = live_result(run_id)
            if result is not None and result.as_of.astimezone(IST).date() == now.date():
                for scanned in result.rows:
                    judged.setdefault(scanned.symbol, scanned.levels)
        async with open_quotes() as tools:
            found = await live_quotes(tools, symbols, now)
        rows: dict[str, Any] = {}
        failed: dict[str, str] = {}
        for symbol, got in found.items():
            if not isinstance(got, Quote):
                failed[symbol] = got
                continue
            row: dict[str, Any] = {**got.fields(now), "price_note": None}
            if levels := judged.get(symbol):
                row["buy_status"] = buy_status_for(got, levels)
                row["levels"] = levels.model_dump(mode="json")
            rows[symbol] = row
        return {
            "at": now.isoformat(),
            "market_open": tracker.market_open(now),
            "quotes": rows,
            "errors": failed,
        }

    @app.get("/api/log")
    async def joined_log(
        mode: Mode = "live",
        day: date | None = None,
        q: str = Query(default="", max_length=100),
        limit: int = Query(default=300, ge=1, le=5000),
    ) -> dict[str, Any]:
        """The kept scans of the recent days, or of one day, as one list without repeats."""
        return kept.results_log(mode, day, q, limit)

    app.mount("/", StaticFiles(directory=WEB, html=True))
    return app


def serve(port: int) -> None:
    settings = load_settings()
    configure_logging(settings.secret_values(), logging.WARNING)
    tls_context()  # before the page opens, because it blocks for a moment
    print(f"Daily scan dashboard: http://localhost:{port}  (Ctrl+C stops it)", flush=True)
    uvicorn.run(
        create_app(settings),
        host=HOST,
        port=port,
        log_level="warning",
        timeout_graceful_shutdown=2,
    )

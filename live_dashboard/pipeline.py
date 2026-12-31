"""Runs one scan: graph, then Agent 1, then Agent 2, as a LangGraph workflow.

State between the nodes is plain JSON. Every step reports to ``emit``, which feeds the dashboard.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST, now_ist
from finlab_quant.schemas import RawDocument, from_plain, to_plain

from .catalysts import FilingArchive, Screener, build_screener, collect, run_agent1
from .graph import read_tracked
from .mcp_tools import Server, ToolPool, Tools, open_tools
from .models import Catalyst, Emit, ScanResult, ScanRow, StepTime, TrackedStock
from .screener import run_agent2
from .tickertape import read_news

Mode = Literal["live", "mock"]
SCAN_DIR = "daily_scan"
HISTORY_DIR = "results"
HISTORY_ID = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}_(live|mock)")
SERVER_DATA: tuple[tuple[Server, str], ...] = (
    ("live", "live prices (NSE_LIVE_MCP_URL)"),
    ("history", "technicals and sector P/E (NSE_MCP_URL)"),
    ("tickertape", "fundamentals (TICKERTAPE_MCP_URL)"),
)


@dataclass(frozen=True, slots=True)
class Sources:
    """Everything the scan reads. Live and mock mode differ only here."""

    settings: Settings
    tracked: Callable[[str, date], Sequence[TrackedStock]]
    documents: Callable[[datetime, Emit], Awaitable[Sequence[RawDocument]]]
    gap: Callable[[datetime], str | None]
    screener: Screener
    open_tools: Callable[[Emit], AbstractAsyncContextManager[Tools]]
    warnings: tuple[str, ...] = ()
    # News that needs the MCP tools and the tracked stocks.
    news: Callable[
        [Tools, Sequence[TrackedStock], datetime, Emit], Awaitable[Sequence[RawDocument]]
    ] = read_news


class _State(TypedDict, total=False):
    stocks: list[dict[str, Any]]
    catalysts: list[dict[str, Any]]
    rows: list[dict[str, Any]]
    counts: dict[str, int]
    warnings: list[str]


def filing_archive(settings: Settings) -> FilingArchive:
    return FilingArchive(settings.state_dir / SCAN_DIR / "filings.jsonl")


def live_sources(
    settings: Settings,
    archive: FilingArchive,
    pool: ToolPool | None = None,
    judge: tuple[Screener, str | None] | None = None,
) -> Sources:
    """``pool`` and ``judge`` are given by a server that scans again and again."""
    screener, warning = judge or build_screener(settings)

    async def documents(now: datetime, emit: Emit) -> list[RawDocument]:
        return await collect(settings, archive, now, emit)

    return Sources(
        settings=settings,
        tracked=lambda index, today: read_tracked(settings, index, today),
        documents=documents,
        gap=archive.gap,
        screener=screener,
        open_tools=pool.open if pool else lambda emit: open_tools(settings, emit),
        warnings=(warning,) if warning else (),
    )


async def run_scan(
    run_id: str, mode: Mode, index: str, sources: Sources, emit: Emit, now: datetime | None = None
) -> ScanResult:
    as_of = now or now_ist()
    settings = sources.settings
    emit("run", f"Scan of {index} started ({mode} mode)", {"run_id": run_id})
    for warning in sources.warnings:
        emit("run", warning, level="warning")

    begun = time.perf_counter()
    timings: list[StepTime] = []

    def took(step: str, started: float) -> None:
        timings.append(StepTime(step=step, ms=round((time.perf_counter() - started) * 1000)))

    async def graph(state: _State) -> _State:
        started = time.perf_counter()
        stocks = await asyncio.to_thread(sources.tracked, index, as_of.date())
        sectors = Counter(stock.sector or "No sector" for stock in stocks)
        emit(
            "graph",
            f"{index}: {len(stocks)} companies in {len(sectors)} sectors",
            {"sectors": dict(sectors.most_common()), "symbols": [s.symbol for s in stocks]},
        )
        took("Company graph", started)
        return {"stocks": [to_plain(stock) for stock in stocks]}

    async def agent1(state: _State, tools: Tools) -> _State:
        stocks = [from_plain(TrackedStock, stock) for stock in state["stocks"]]
        started = time.perf_counter()
        tagged = asyncio.create_task(_as_list(sources.news(tools, stocks, as_of, emit)))
        try:
            documents = [*await sources.documents(as_of, emit)]
            documents += await tagged
        finally:
            if not tagged.done():
                tagged.cancel()
                with suppress(asyncio.CancelledError):
                    await tagged
        took("Filings and news", started)
        started = time.perf_counter()
        warnings = []
        if gap := sources.gap(as_of):
            warnings.append(gap)
            emit("feed", gap, level="warning")
        found = await run_agent1(
            stocks,
            documents,
            sources.screener,
            as_of,
            emit,
            max_concurrent=settings.max_concurrent_agents,
        )
        took("Judging the news", started)
        payload = [to_plain(catalyst) for catalyst in found.catalysts]
        emit(
            "handoff",
            f"News Scan passes {len(payload)} stocks to Stock Checks",
            {"catalysts": payload},
        )
        return {
            "catalysts": payload,
            "warnings": warnings + found.warnings,
            "counts": {"filings": found.filings_in_window, "routine": found.routine_dropped},
        }

    async def agent2(state: _State, tools: Tools) -> _State:
        stocks = {s["symbol"]: from_plain(TrackedStock, s) for s in state["stocks"]}
        warnings = list(state["warnings"])
        # Tickertape stands in for NSE's live prices and, less exactly, for its history.
        tickertape = tools.available("tickertape")
        missing = [
            what
            for server, what in SERVER_DATA
            if not tools.available(server) and not (tickertape and server in ("live", "history"))
        ]
        if missing:
            warnings.append(f"Not connected, so shown as n/a: {'; '.join(missing)}.")
        if tickertape and not tools.available("history"):
            warnings.append(
                "Technicals use Tickertape's daily closes and sector P/E its sector average, "
                "because NSE_MCP_URL isn't set: the closes have no highs or lows, so stops are "
                "a little tighter than with full daily bars."
            )
        started = time.perf_counter()
        slots = asyncio.Semaphore(settings.max_concurrent_agents)

        async def one(data: dict[str, Any]) -> dict[str, Any]:
            catalyst = from_plain(Catalyst, data)
            async with slots:
                row = await run_agent2(
                    stocks[catalyst.symbol], catalyst, tools, settings, as_of, emit
                )
            return to_plain(row)

        async with asyncio.TaskGroup() as group:  # the rows keep the order of the news
            tasks = [group.create_task(one(data)) for data in state["catalysts"]]
        took("Prices, fundamentals and levels", started)
        return {"rows": [task.result() for task in tasks], "warnings": warnings}

    async with sources.open_tools(emit) as tools:  # one session per server for the whole scan
        took("Connecting", begun)

        async def news_step(state: _State) -> _State:
            return await agent1(state, tools)

        async def figures_step(state: _State) -> _State:
            return await agent2(state, tools)

        workflow = StateGraph(_State)
        workflow.add_node("graph", graph)
        workflow.add_node("agent1", news_step)
        workflow.add_node("agent2", figures_step)
        workflow.add_edge(START, "graph")
        workflow.add_edge("graph", "agent1")
        workflow.add_conditional_edges("agent1", lambda s: "agent2" if s["catalysts"] else END)
        workflow.add_edge("agent2", END)
        final: Any = await workflow.compile().ainvoke({})

    took("Total", begun)
    emit(
        "run",
        "Time taken: " + ", ".join(f"{t.step} {t.ms:,} ms" for t in timings),
        {"timings": [to_plain(t) for t in timings]},
    )
    rows = tuple(from_plain(ScanRow, row) for row in final.get("rows", []))
    result = ScanResult(
        run_id=run_id,
        mode=mode,
        index=index,
        as_of=as_of,
        finished_at=now_ist(),
        reasoner=sources.screener.name,
        stocks_scanned=len(final["stocks"]),
        filings_in_window=final["counts"]["filings"],
        routine_dropped=final["counts"]["routine"],
        rows=rows,
        warnings=(*sources.warnings, *final["warnings"]),
        timings=tuple(timings),
    )
    emit("result", f"Scan finished: {len(rows)} rows", level="success")
    return result


async def _as_list(work: Awaitable[Sequence[RawDocument]]) -> list[RawDocument]:
    return [*await work]


def save_latest(result: ScanResult, settings: Settings) -> None:
    """The latest result per mode, for the page."""
    folder = settings.state_dir / SCAN_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"latest_{result.mode}.json"
    partial = path.with_suffix(".tmp")
    partial.write_text(result.model_dump_json(), "utf-8")
    partial.replace(path)  # never half a file, even if the server is stopped here


def save_result(result: ScanResult, settings: Settings, report: str) -> Path:
    """The latest result, a dated Markdown report, and a dated copy for the results log."""
    save_latest(result, settings)
    keep_in_history(result, settings)
    folder = settings.state_dir / SCAN_DIR
    (folder / "reports").mkdir(exist_ok=True)
    path = folder / "reports" / f"{history_id(result)}.md"
    path.write_text(report, "utf-8")
    return path


def history_id(result: ScanResult) -> str:
    return f"{result.as_of:%Y-%m-%d_%H%M%S}_{result.mode}"


def keep_in_history(result: ScanResult, settings: Settings) -> None:
    """A copy of a scan, kept by date for the results log. Written once. An automatic scan is
    kept only if it adds something to the day's log, not for prices that moved."""
    folder = settings.state_dir / SCAN_DIR / HISTORY_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{history_id(result)}.json"
    if path.exists():
        return
    if result.automatic:
        last: dict[str, tuple[Any, ...]] = {}
        day = result.as_of.astimezone(IST).date()
        for _, kept in _kept(settings, result.mode, day):
            _new_rows(kept, last)
        if not _new_rows(result, last):
            return
    partial = path.with_suffix(".tmp")
    partial.write_text(result.model_dump_json(), "utf-8")
    partial.replace(path)


@lru_cache(maxsize=512)
def _read_kept(path: Path, _modified: int) -> ScanResult | None:
    try:
        return ScanResult.model_validate_json(path.read_text("utf-8"))
    except (OSError, ValueError):  # written by an older version: left out, not shown wrong
        return None


def _kept(settings: Settings, mode: Mode, day: date | None = None) -> list[tuple[str, ScanResult]]:
    """The kept scans, oldest first, with their ids."""
    folder = settings.state_dir / SCAN_DIR / HISTORY_DIR
    found = []
    for path in sorted(folder.glob(f"{day.isoformat() if day else '*'}_*_{mode}.json")):
        result = _read_kept(path, path.stat().st_mtime_ns)
        if result is not None:
            found.append((path.stem, result))
    return found


def history(settings: Settings, mode: Mode) -> list[dict[str, Any]]:
    """The kept scans of a mode, newest first: when, which index, and how many rows and setups."""
    found = []
    for scan_id, result in reversed(_kept(settings, mode)):
        at = result.as_of.astimezone(IST)
        found.append(
            {
                "id": scan_id,
                "date": at.date().isoformat(),
                "time": f"{at:%H:%M:%S}",
                "index": result.index,
                "automatic": result.automatic,
                "rows": len(result.rows),
                "setups": sum(1 for row in result.rows if row.levels),
            }
        )
    return found


def kept_run(settings: Settings, run_id: str, day: date) -> ScanResult | None:
    """A live scan of that day by its run id."""
    kept = _kept(settings, "live", day)
    return next((result for _, result in kept if result.run_id == run_id), None)


def _what_changed(row: ScanRow) -> tuple[Any, ...]:
    """What makes a stock worth a new line in the day's log, price first. The price's time is
    left out, so a stock seen again at the same price, status and levels is not logged twice."""
    levels = row.levels
    return (
        None if row.price is None else round(row.price, 2),
        row.buy_status,
        row.catalyst.signal,
        row.view.verdict,
        None if levels is None else (levels.buy_low, levels.buy_high, levels.target, levels.stop),
    )


def _new_rows(result: ScanResult, last: dict[str, tuple[Any, ...]]) -> list[tuple[ScanRow, str]]:
    """The rows that are new or changed since ``last``, which is brought up to date. For an
    automatic scan a moved price alone is no change: there are too many of them in a day."""
    skip = 1 if result.automatic else 0
    found = []
    for row in result.rows:
        key, before = _what_changed(row), last.get(row.symbol)
        if before is not None and before[skip:] == key[skip:]:
            continue
        last[row.symbol] = key
        found.append((row, "New" if before is None else "Changed"))
    return found


def results_log(
    settings: Settings, mode: Mode, day: date | None = None, query: str = "", limit: int = 300
) -> dict[str, Any]:
    """The kept scans joined into one list, newest first. Within a day a stock is added the first
    time it appears and again only when it changed. Each scan's own file stays whole."""
    wanted = query.strip().casefold()
    days: dict[date, dict[str, tuple[Any, ...]]] = {}
    newest: dict[tuple[date, str], int] = {}
    lines: list[tuple[str, ScanResult, ScanRow, str]] = []
    kept = _kept(settings, mode, day)
    repeats = 0
    for scan_id, result in kept:
        on = result.as_of.astimezone(IST).date()
        added = _new_rows(result, days.setdefault(on, {}))
        repeats += len(result.rows) - len(added)
        for row, change in added:
            newest[on, row.symbol] = len(lines)
            lines.append((scan_id, result, row, change))
    latest = set(newest.values())
    found = [
        number
        for number in range(len(lines))
        if wanted in lines[number][2].symbol.casefold()
        or wanted in lines[number][2].name.casefold()
    ]
    # Newest scan first, and within a scan its own order (the sort is stable).
    found.sort(key=lambda number: lines[number][0], reverse=True)
    entries = []
    for number in found[:limit]:
        scan_id, result, row, change = lines[number]
        at = result.as_of.astimezone(IST)
        entries.append(
            {
                **row.model_dump(mode="json"),
                "logged_scan": scan_id,
                "logged_run_id": result.run_id,
                "logged_date": at.date().isoformat(),
                "logged_time": f"{at:%H:%M:%S}",
                "logged_index": result.index,
                "logged_automatic": result.automatic,
                "logged_change": change,
                "logged_latest": number in latest,  # the stock's newest line of that day
            }
        )
    return {"scans": len(kept), "repeats": repeats, "total": len(found), "entries": entries}


def load_history(settings: Settings, scan_id: str) -> ScanResult | None:
    if not HISTORY_ID.fullmatch(scan_id):
        return None  # never a path from outside the folder
    path = settings.state_dir / SCAN_DIR / HISTORY_DIR / f"{scan_id}.json"
    try:
        return ScanResult.model_validate_json(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def load_result(settings: Settings, mode: Mode) -> ScanResult | None:
    path = settings.state_dir / SCAN_DIR / f"latest_{mode}.json"
    try:
        return ScanResult.model_validate_json(path.read_text("utf-8"))
    except (OSError, ValueError):  # none yet, or written by an older version
        return None

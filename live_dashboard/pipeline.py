"""Runs one scan: graph, then Agent 1, then Agent 2, as a LangGraph workflow.

State between the nodes is plain JSON. Every step reports to ``emit``, which feeds the dashboard.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from finlab_quant.config import Settings
from finlab_quant.market_calendar import now_ist
from finlab_quant.schemas import RawDocument, from_plain, to_plain

from .catalysts import FilingArchive, Screener, build_screener, collect, run_agent1
from .graph import read_tracked
from .mcp_tools import Server, Tools, open_tools
from .models import Catalyst, Emit, ScanResult, ScanRow, TrackedStock
from .screener import run_agent2
from .tickertape import read_news

Mode = Literal["live", "mock"]
SCAN_DIR = "daily_scan"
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


def live_sources(settings: Settings, archive: FilingArchive) -> Sources:
    screener, warning = build_screener(settings)

    async def documents(now: datetime, emit: Emit) -> list[RawDocument]:
        return await collect(settings, archive, now, emit)

    return Sources(
        settings=settings,
        tracked=lambda index, today: read_tracked(settings, index, today),
        documents=documents,
        gap=archive.gap,
        screener=screener,
        open_tools=lambda emit: open_tools(settings, emit),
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

    async def graph(state: _State) -> _State:
        stocks = await asyncio.to_thread(sources.tracked, index, as_of.date())
        sectors = Counter(stock.sector or "No sector" for stock in stocks)
        emit(
            "graph",
            f"{index}: {len(stocks)} companies in {len(sectors)} sectors",
            {"sectors": dict(sectors.most_common()), "symbols": [s.symbol for s in stocks]},
        )
        return {"stocks": [to_plain(stock) for stock in stocks]}

    async def agent1(state: _State, tools: Tools) -> _State:
        stocks = [from_plain(TrackedStock, stock) for stock in state["stocks"]]
        documents = [*await sources.documents(as_of, emit)]
        documents += await sources.news(tools, stocks, as_of, emit)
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
        payload = [to_plain(catalyst) for catalyst in found.catalysts]
        emit(
            "handoff",
            f"Agent 1 passes {len(payload)} stocks to Agent 2",
            {"catalysts": payload},
        )
        return {
            "catalysts": payload,
            "warnings": warnings + found.warnings,
            "counts": {"filings": found.filings_in_window, "routine": found.routine_dropped},
        }

    async def agent2(state: _State, tools: Tools) -> _State:
        stocks = {s["symbol"]: from_plain(TrackedStock, s) for s in state["stocks"]}
        rows = []
        warnings = list(state["warnings"])
        missing = [
            what
            for server, what in SERVER_DATA
            if not tools.available(server)
            and not (server == "live" and tools.available("tickertape"))  # it has prices too
        ]
        if missing:
            warnings.append(f"Not connected, so shown as n/a: {'; '.join(missing)}.")
        for data in state["catalysts"]:
            catalyst = from_plain(Catalyst, data)
            stock = stocks[catalyst.symbol]
            row = await run_agent2(stock, catalyst, tools, settings, as_of, emit)
            rows.append(to_plain(row))
        return {"rows": rows, "warnings": warnings}

    async with sources.open_tools(emit) as tools:  # one session per server for the whole scan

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
    )
    emit("result", f"Scan finished: {len(rows)} rows", level="success")
    return result


def save_result(result: ScanResult, settings: Settings, report: str) -> Path:
    """The latest result per mode, for the page, and a dated Markdown report."""
    folder = settings.state_dir / SCAN_DIR
    (folder / "reports").mkdir(parents=True, exist_ok=True)
    (folder / f"latest_{result.mode}.json").write_text(result.model_dump_json(), "utf-8")
    path = folder / "reports" / f"{result.as_of:%Y-%m-%d_%H%M%S}_{result.mode}.md"
    path.write_text(report, "utf-8")
    return path


def load_result(settings: Settings, mode: Mode) -> ScanResult | None:
    path = settings.state_dir / SCAN_DIR / f"latest_{mode}.json"
    try:
        return ScanResult.model_validate_json(path.read_text("utf-8"))
    except (OSError, ValueError):  # none yet, or written by an older version
        return None

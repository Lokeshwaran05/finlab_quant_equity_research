"""Times every connection of the daily scan, then a first and a repeated scan.

Read-only: it saves no result, records no paper trade and never calls the language model on its
own. Messages carry no address, token or server text.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections.abc import Awaitable
from datetime import timedelta
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from finlab_quant.config import Settings
from finlab_quant.market_calendar import now_ist

from .catalysts import FilingArchive, SubjectRules, collect
from .graph import close_graph, load_settings, read_tracked
from .mcp_tools import (
    TICKERTAPE_NEWS,
    TICKERTAPE_RESOLVE,
    TICKERTAPE_SCREEN,
    Server,
    ToolError,
    ToolPool,
)
from .models import ScanError, ScanResult
from .pipeline import live_sources, run_scan

SAMPLE = "INFY"  # any large, always-traded stock


class Row:
    def __init__(self, name: str, ok: bool | None, ms: int | None, note: str = "") -> None:
        self.name, self.ok, self.ms, self.note = name, ok, ms, note


async def _timed(name: str, work: Awaitable[Any]) -> Row:
    started = time.perf_counter()
    note, ok = "", True
    try:
        note = str(await work or "")
    except (ToolError, ScanError) as exc:  # their texts are safe to show
        ok, note = False, str(exc)
    except Exception as exc:
        ok, note = False, type(exc).__name__
    return Row(name, ok, round((time.perf_counter() - started) * 1000), note)


async def check(settings: Settings, index: str) -> tuple[list[Row], list[ScanResult], str | None]:
    """The connections, the finished scans, and why a scan did not finish."""
    now = now_ist()
    rows: list[Row] = []
    messages: list[tuple[str, str, dict[str, Any]]] = []

    def emit(kind: str, message: str, data: Any = None, level: str = "info") -> None:
        if kind in ("mcp", "feed"):
            messages.append((level, message, data or {}))

    async def graph() -> str:
        stocks = await asyncio.to_thread(read_tracked, settings, index, now.date())
        return f"{len(stocks)} companies in {index}"

    rows.append(await _timed("Neo4j company graph", graph()))
    pool = ToolPool(settings)
    scans: list[ScanResult] = []
    failure = None
    with tempfile.TemporaryDirectory() as folder:
        archive = FilingArchive(Path(folder) / "filings.jsonl")
        try:
            rows.append(await _timed("All news feeds", _feeds(settings, archive, emit)))
            rows += [
                Row(message, False, None) for level, message, _ in messages if level == "warning"
            ]
            messages.clear()
            async with pool.open(emit) as tools:
                for level, message, data in messages:
                    rows.append(Row(message.partition(" in ")[0], level != "warning",
                                    data.get("ms")))  # fmt: skip
                yesterday = (now.date() - timedelta(days=1)).isoformat()
                calls: list[tuple[str, Server, str, dict[str, Any]]] = [
                    ("NSE live price", "live", "cm_get_stock_quote", {"symbol": SAMPLE}),
                    ("NSE price history", "history", "get_stock_history",
                     {"symbol": SAMPLE, "months": 3, "endDate": yesterday}),
                    ("NSE sector P/E", "history", "get_index_valuation",
                     {"indexName": "Nifty IT", "months": 1, "date": yesterday}),
                    ("Tickertape company lookup", "tickertape", TICKERTAPE_RESOLVE,
                     {"identifiers": [{"ticker": SAMPLE}], "assetType": "stock",
                      "exchange": "NSE"}),
                    ("Tickertape fundamentals", "tickertape", TICKERTAPE_SCREEN,
                     {"sids": [SAMPLE], "project": ["ttmPe"], "match": "{}"}),
                    ("Tickertape news", "tickertape", TICKERTAPE_NEWS,
                     {"type": "news", "news": {"count": 20, "offset": 0, "durationInDays": 1}}),
                ]  # fmt: skip
                for name, server, tool, arguments in calls:
                    if tools.available(server):
                        rows.append(await _timed(name, _call(tools, server, tool, arguments)))
            # The rules only: a check must not cost money.
            sources = live_sources(settings, archive, pool, (SubjectRules(), None))
            for _ in range(2):
                scans.append(await run_scan("check", "live", index, sources, emit))
        except ScanError as exc:
            failure = str(exc)
        finally:
            await pool.close()
            close_graph()
    return rows, scans, failure


async def _feeds(settings: Settings, archive: FilingArchive, emit: Any) -> str:
    return f"{len(await collect(settings, archive, now_ist(), emit))} items"


async def _call(tools: Any, server: Server, tool: str, arguments: dict[str, Any]) -> None:
    await tools.call(server, tool, arguments)


def main(index: str | None = None) -> int:
    console = Console()
    try:
        settings = load_settings()
    except ScanError as exc:
        console.print(str(exc), markup=False)
        return 1
    rows, scans, failure = asyncio.run(check(settings, index or settings.scan_index))
    table = Table("Connection", "Works", "Time", "Note", title="Connections")
    for row in rows:
        works = "" if row.ok is None else "yes" if row.ok else "NO"
        table.add_row(row.name, works, "" if row.ms is None else f"{row.ms:,} ms", row.note)
    console.print(table)
    if scans:
        steps = Table("Step", *("First scan", "Repeated scan")[: len(scans)], title="Whole scan")
        for n, step in enumerate(scans[0].timings):
            times = [
                f"{scan.timings[n].ms:,} ms" if n < len(scan.timings) else "" for scan in scans
            ]
            steps.add_row(step.step, *times)
        console.print(steps)
        console.print(
            f"{scans[-1].stocks_scanned} stocks scanned, {len(scans[-1].rows)} with news. "
            "Claude's reading time is not included. Nothing was saved."
        )
    if failure:
        console.print(f"The scan did not finish: {failure}", markup=False)
    return 1 if failure or any(row.ok is False for row in rows) else 0

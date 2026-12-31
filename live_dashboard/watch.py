"""Keeps live results ready and fresh while a page is in view, and tells the page what changed.

Prices and buy statuses are renewed every ``SCAN_WATCH_SECONDS`` while the market is open, and the
whole scan every ``SCAN_REFRESH_MINUTES``. Nothing runs when no page is in view. It only shows
information: it records no paper trades and knows no broker.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST, now_ist

from .mcp_tools import ToolError, Tools
from .models import ScanError, ScanResult, ScanRow
from .quotes import live_quote
from .screener import refresh_status

log = logging.getLogger(__name__)
KEEP_ALIVE_SECONDS = 15.0
MAX_VIEWERS = 20
WAITING_EVENTS = 20  # a page that reads slower than this loses its oldest events

Scan = Callable[[str], Awaitable[ScanResult]]
Reprice = Callable[[ScanResult, datetime], Awaitable[ScanResult]]


def as_shown(result: ScanResult, now: datetime) -> ScanResult:
    """Buy levels hold only on the day of the scan, so an older result must not offer them."""
    if result.as_of.astimezone(IST).date() == now.astimezone(IST).date():
        return result
    rows = tuple(
        row.model_copy(update={"buy_status": "Expired"}) if row.levels else row
        for row in result.rows
    )
    return result.model_copy(update={"rows": rows})


async def reprice(result: ScanResult, tools: Tools, now: datetime) -> ScanResult:
    """New prices for every row, and new statuses for those with buy levels."""

    async def one(row: ScanRow) -> ScanRow:
        if row.levels:
            return await refresh_status(row, tools, now, result.as_of.astimezone(IST).date())
        try:
            quote = await live_quote(tools, row.symbol, now)
        except ToolError as exc:  # the old price stays, with its own time, and says so
            note = f"re-price failed at {now.astimezone(IST):%H:%M}: {exc}"
            return row.model_copy(update={"price_note": note})
        return row.model_copy(update={**quote.fields(now), "price_note": None})

    return result.model_copy(update={"rows": tuple(await asyncio.gather(*map(one, result.rows)))})


def changes(old: ScanResult | None, new: ScanResult) -> list[str]:
    """What a person watching should notice, in plain words."""
    if old is None:
        return []
    before = {row.symbol: row for row in old.rows}
    after = {row.symbol: row for row in new.rows}
    found = []
    for symbol, row in after.items():
        if symbol not in before:
            found.append(f"{symbol}: new, {row.catalyst.signal.lower()} news, {row.buy_status}")
        elif before[symbol].buy_status != row.buy_status:
            found.append(f"{symbol}: {before[symbol].buy_status} → {row.buy_status}")
    found += [f"{symbol}: no longer in the results" for symbol in before if symbol not in after]
    return found


class _Viewer:
    def __init__(self, index: str) -> None:
        self.index = index
        self.queue: asyncio.Queue[str] = asyncio.Queue(WAITING_EVENTS)

    def send(self, message: str) -> None:
        if self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait(message)


def _event(name: str, data: str) -> str:
    return f"event: {name}\ndata: {data}\n\n"


class Watch:
    def __init__(
        self,
        settings: Settings,
        *,
        scan: Scan,
        reprice: Reprice,
        market_open: Callable[[datetime], bool],
        saved: ScanResult | None = None,
        now: Callable[[], datetime] = now_ist,
    ) -> None:
        self.seconds = settings.scan_watch_seconds
        self.refresh = timedelta(minutes=settings.scan_refresh_minutes)
        self._scan, self._reprice = scan, reprice
        self._market_open, self._now = market_open, now
        self._ready: dict[str, ScanResult] = {saved.index: saved} if saved else {}
        self._latest = saved
        self._state: dict[str, dict[str, Any]] = {}
        self._due: dict[str, float] = {}
        self._viewers: list[_Viewer] = []
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    # --- results

    def latest(self) -> ScanResult | None:
        return as_shown(self._latest, self._now()) if self._latest else None

    def full(self) -> bool:
        return len(self._viewers) >= MAX_VIEWERS

    def offer(self, result: ScanResult) -> None:
        """Take over a finished scan and show it to the pages that watch its index."""
        found = changes(self._ready.get(result.index), result)
        self._ready[result.index] = self._latest = result
        self._due[result.index] = time.monotonic() + self.seconds
        self._publish(result.index, "result", as_shown(result, self._now()).model_dump_json())
        self._tell(result.index, "waiting", changes=found)

    # --- pages

    async def stream(self, index: str) -> AsyncGenerator[str]:
        """Server-sent events for one page: the ready result at once, then every renewal."""
        viewer = _Viewer(index)
        if index in self._ready:
            shown = as_shown(self._ready[index], self._now())
            viewer.send(_event("result", shown.model_dump_json()))
        if index in self._state:
            viewer.send(_event("state", json.dumps({**self._state[index], "changes": []})))
        self._viewers.append(viewer)
        self._wake.set()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
        try:
            while True:
                try:
                    yield await asyncio.wait_for(viewer.queue.get(), KEEP_ALIVE_SECONDS)
                except TimeoutError:
                    yield ": still watching\n\n"
        finally:
            self._viewers.remove(viewer)
            self._wake.set()

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    def _publish(self, index: str, name: str, data: str) -> None:
        for viewer in self._viewers:
            if viewer.index == index:
                viewer.send(_event(name, data))

    def _tell(
        self, index: str, phase: str, *, error: str | None = None, changes: Sequence[str] = ()
    ) -> None:
        now = self._now()
        wait = max(0.0, self._due.get(index, 0.0) - time.monotonic())
        state = {
            "phase": phase,
            "time": now.isoformat(),
            "next_in": round(wait) if phase == "waiting" else None,
            "market_open": self._market_open(now),
            "error": error,
            "changes": list(changes),
        }
        self._state[index] = state
        self._publish(index, "state", json.dumps(state))

    # --- renewing

    async def _loop(self) -> None:
        while self._viewers:
            self._wake.clear()
            indices = list(dict.fromkeys(viewer.index for viewer in self._viewers))
            for index in indices:
                if self._due.get(index, 0.0) <= time.monotonic():
                    await self._renew(index)
            wait = min(self._due[index] for index in indices) - time.monotonic()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), max(0.05, wait))

    async def _renew(self, index: str) -> None:
        now = self._now()
        old = self._ready.get(index)
        stale = (
            old is None
            or now - old.as_of >= self.refresh
            or old.as_of.astimezone(IST).date() != now.astimezone(IST).date()
        )
        error = None
        new = old
        try:
            if stale or old is None:
                self._tell(index, "scanning")
                new = await self._scan(index)
            elif self._market_open(now):
                self._tell(index, "pricing")
                new = await self._reprice(old, now)
        except ScanError as exc:
            error = str(exc)
        except Exception as exc:
            log.warning("refreshing %s failed: %s", index, type(exc).__name__)
            error = f"The refresh failed ({type(exc).__name__})."
        self._due[index] = time.monotonic() + self.seconds
        current = self._ready.get(index)
        if error is None and new is not None and current is old and new is not old:
            self.offer(new)
        elif error or current is old:  # otherwise a finished scan was already shown
            self._tell(index, "waiting", error=error)

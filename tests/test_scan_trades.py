"""Paper trades: recording, every status change, settling missed days, storage and the API."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST, MarketCalendar
from live_dashboard import server
from live_dashboard.mcp_tools import Server, ToolError
from live_dashboard.mock import MockTools, mock_sources
from live_dashboard.mock_trades import mock_trades
from live_dashboard.models import Emit, Event, PaperTrade, ScanResult, TradeLevels
from live_dashboard.pipeline import Sources, run_scan
from live_dashboard.store import Mode, ScanStore
from live_dashboard.technicals import trade_levels
from live_dashboard.trades import (
    CLOSED,
    DayBar,
    Session,
    Tracker,
    TradeBook,
    TradeRefused,
    apply_price,
    close_trade,
    exit_now,
    settle_past,
    trade_from,
)

TODAY = date(2026, 12, 30)  # a Wednesday
LEVELS = TradeLevels(buy_low=98.0, buy_high=101.0, target=120.0, stop=90.0, quantity=10)
SESSION = Session()


def at(clock: str, day: date = TODAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), IST)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, state_dir=tmp_path / "var", scan_poll_minutes=0)


def waiting(symbol: str = "INFY", day: date = TODAY, **values: Any) -> PaperTrade:
    fields: dict[str, Any] = {
        "id": f"{day}:{symbol}",
        "mode": "live",
        "symbol": symbol,
        "name": symbol,
        "sector": None,
        "kind": "COMPANY",
        "signal_summary": "Order win",
        "scan_run_id": "r1",
        "scan_date": day,
        "scanned_at": at("09:00", day),
        "levels": LEVELS,
        "quantity": 10,
    }
    return PaperTrade(**{**fields, **values})


def opened(symbol: str = "INFY", day: date = TODAY, **values: Any) -> PaperTrade:
    entry = {"status": "Open", "entry_price": 100.0, "entry_time": at("10:00", day)}
    return waiting(symbol, day, **{**entry, **values})


def move(trade: PaperTrade, price: float, clock: str) -> PaperTrade:
    return apply_price(trade, price, at(clock, trade.scan_date), SESSION, 5.0)


# ----------------------------------------------------------------------------- recording


async def live_result(settings: Settings) -> ScanResult:
    now = at("11:00")
    sources = mock_sources(settings, now, delay=0)
    result = await run_scan("r1", "mock", "Nifty 50", sources, lambda *_a, **_k: None, now)
    return result.model_copy(update={"mode": "live"})


def test_quantity_comes_from_the_risk_settings(settings: Settings) -> None:
    levels = trade_levels(100.0, 2.0, settings)
    assert levels is not None
    budget = settings.trading_capital_inr * settings.risk_per_trade_pct / 100
    by_risk = budget // (levels.buy_high - levels.stop)
    by_capital = settings.max_capital_per_trade_inr // levels.buy_high
    assert levels.quantity == min(by_risk, by_capital) > 0


async def test_recording_rules(settings: Settings) -> None:
    result = await live_result(settings)
    eligible = [r for r in result.rows if r.levels]
    assert 0 < len(eligible) < len(result.rows)
    clicked = at("11:05")
    trades = [trade_from(result, r.symbol, clicked) for r in eligible]
    first = trades[0]
    assert (first.id, first.status) == (f"2026-12-30:{first.symbol}", "Waiting")
    assert first.scanned_at == clicked  # earlier prices do not count
    assert first.quantity == first.levels.quantity > 0

    def refused(changed: ScanResult, symbol: str, when: datetime, why: str) -> None:
        with pytest.raises(TradeRefused, match=why):
            trade_from(changed, symbol, when)

    plain = next(r.symbol for r in result.rows if r.levels is None)
    refused(result, plain, clicked, "no buy setup")
    refused(result, "NOPE", clicked, "not in the latest")
    refused(result, first.symbol, clicked + timedelta(days=1), "only on the day")
    refused(result.model_copy(update={"mode": "mock"}), first.symbol, clicked, "sample")
    empty = tuple(
        r.model_copy(update={"levels": r.levels.model_copy(update={"quantity": 0})})
        if r.levels
        else r
        for r in result.rows
    )
    refused(result.model_copy(update={"rows": empty}), first.symbol, clicked, "no buy setup")

    book = TradeBook(settings)
    assert await book.add(trades) == len(trades)
    later = [t.model_copy(update={"scan_run_id": "r2"}) for t in trades]
    assert await book.add(later) == 0  # one trade per symbol per day
    assert book.load() == trades


# ----------------------------------------------------------------------------- transitions


def test_entry() -> None:
    assert move(waiting(), 105.0, "10:00").status == "Waiting"  # above the zone
    assert move(waiting(), 95.0, "10:00").status == "Waiting"  # below it, above the stop
    assert move(waiting(), 90.0, "10:00").status == "Not entered"
    for price in (98.0, 101.0):
        trade = move(waiting(), price, "10:00")
        assert (trade.status, trade.entry_price, trade.entry_time) == ("Open", price, at("10:00"))


@pytest.mark.parametrize(
    ("price", "status", "reason", "exit_price"),
    [
        (125.0, "Target hit", "target", 120.0),  # booked at the signal level
        (120.0, "Target hit", "target", 120.0),
        (85.0, "Stop hit", "stop", 90.0),
    ],
)
def test_exit(price: float, status: str, reason: str, exit_price: float) -> None:
    trade = move(opened(), price, "11:00")
    assert (trade.status, trade.exit_reason, trade.exit_price) == (status, reason, exit_price)
    assert trade.exit_time == at("11:00")
    assert move(trade, 100.0, "12:00") == trade  # settled trades never move again


def test_only_prices_after_the_scan_and_in_the_session_count() -> None:
    late = waiting(scanned_at=at("11:00"))
    assert move(late, 100.0, "10:59") == late
    assert move(late, 100.0, "11:00") == late
    assert move(late, 100.0, "11:01").status == "Open"
    early = waiting(scanned_at=at("08:00"))
    assert move(early, 100.0, "09:08") == early
    assert move(early, 100.0, "15:31") == early
    assert apply_price(early, 100.0, at("10:00", date(2026, 12, 29)), SESSION, 5.0) == early
    assert move(opened(), 125.0, "09:30").status == "Open"  # stamped before the entry


def test_pnl_and_charges() -> None:
    trade = close_trade(opened(), "Target hit", "target", 120.0, at("11:00"), 5.0)
    assert trade.gross_pnl == 200.0  # (120 - 100) * 10
    assert trade.charges == 1.1  # 0.05% of 1000 + 1200
    assert trade.net_pnl == 198.9
    loss = close_trade(opened(), "Stop hit", "stop", 90.0, at("11:00"), 5.0)
    assert (loss.gross_pnl, loss.charges, loss.net_pnl) == (-100.0, 0.95, -100.95)


@pytest.mark.parametrize(
    ("bar", "status", "price"),
    [
        (DayBar(high=121, low=89, close=100), "Stop hit", 90.0),  # order unknown
        (DayBar(high=121, low=95, close=100), "Target hit", 120.0),
        (DayBar(high=110, low=89, close=100), "Stop hit", 90.0),
        (DayBar(high=110, low=95, close=104), "Closed at close", 104.0),
    ],
)
def test_settling_a_missed_day(bar: DayBar, status: str, price: float) -> None:
    trade = settle_past(opened(), bar, SESSION, 5.0)
    assert (trade.status, trade.exit_price, trade.exit_time) == (status, price, at("15:30"))


def test_settling_without_a_bar_or_an_entry() -> None:
    assert settle_past(opened(), None, SESSION, 5.0) == opened()
    assert settle_past(waiting(), None, SESSION, 5.0).status == "Not tracked"
    evening = waiting(scanned_at=at("18:00"))
    assert settle_past(evening, None, SESSION, 5.0).status == "Not entered"


def test_a_day_watched_to_the_close_is_not_judged_by_its_range() -> None:
    watched = opened(last_seen=at("15:29"))
    trade = settle_past(watched, DayBar(high=121, low=89, close=104), SESSION, 5.0)
    assert (trade.status, trade.exit_price) == ("Closed at close", 104.0)


def test_a_gap_in_watching_is_marked() -> None:
    trade = move(move(opened(last_seen=at("10:00")), 105.0, "10:01"), 106.0, "10:15")
    assert not trade.watch_gap
    trade = move(trade, 104.0, "11:00")  # nothing seen for 45 minutes
    assert trade.watch_gap
    assert trade.status == "Open"


def test_a_watched_day_with_a_gap_is_judged_by_its_range() -> None:
    gapped = opened(last_seen=at("15:29"), watch_gap=True)
    trade = settle_past(gapped, DayBar(high=110, low=89, close=104), SESSION, 5.0)
    assert (trade.status, trade.exit_price) == ("Stop hit", 90.0)


# ----------------------------------------------------------------------------- tracker


class Market:
    """Fake MCP tools: a quote and a daily bar per symbol."""

    def __init__(self) -> None:
        self.quotes: dict[str, tuple[float, str]] = {}
        self.bars: dict[str, tuple[float, float, float]] = {}
        self.calls: list[tuple[str, str]] = []
        self.connected: list[tuple[bool, bool]] = []
        self.configured: tuple[bool, bool] = (True, True)

    def available(self, server: Server) -> bool:
        return self.configured[0 if server == "live" else 1]

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        symbol = arguments["symbol"]
        self.calls.append((tool, symbol))
        if not self.available(server):
            raise ToolError("the server is not connected")
        if tool == "cm_get_stock_quote":
            if symbol not in self.quotes:
                raise ToolError("no quote")
            price, stamp = self.quotes[symbol]
            quote = {"symbol": symbol, "lastTradedPrice": price, "latestTimestamp": stamp}
            return {"stock": quote}
        rows = []
        if symbol in self.bars:
            high, low, close = self.bars[symbol]
            rows.append(
                {"symbol": symbol, "series": "EQ", "date": arguments["endDate"],
                 "high": high, "low": low, "close": close}
            )  # fmt: skip
        return {"data": rows}

    @asynccontextmanager
    async def connect(self, settings: Settings, emit: Emit) -> AsyncGenerator[Market]:
        self.configured = (
            settings.nse_live_mcp_url is not None,
            settings.nse_mcp_url is not None,
        )
        assert settings.tickertape_mcp_url is None
        self.connected.append(self.configured)
        yield self


async def tracked(settings: Settings, *trades: PaperTrade) -> tuple[Tracker, Market, TradeBook]:
    configured = Settings(
        _env_file=None,
        state_dir=settings.state_dir,
        nse_live_mcp_url="https://live.example/mcp",
        nse_mcp_url="https://history.example/mcp",
    )
    market, book = Market(), TradeBook(configured)
    await book.add(trades)
    return Tracker(configured, book, connect=market.connect), market, book


def statuses(book: TradeBook) -> dict[str, str]:
    return {trade.symbol: trade.status for trade in book.load()}


async def test_a_day_is_followed_to_its_close(settings: Settings) -> None:
    tracker, market, book = await tracked(
        settings, waiting("A"), waiting("B"), waiting("C"), waiting("D")
    )
    stamp = "2026-12-30 10:00:00"
    market.quotes = {"A": (100.0, stamp), "B": (100.0, stamp), "C": (105.0, stamp)}
    await tracker.tick(at("10:00"))  # D has no quote: a warning, and it waits
    assert statuses(book) == {"A": "Open", "B": "Open", "C": "Waiting", "D": "Waiting"}
    assert market.connected == [(True, False)]  # the live server only
    assert tracker.last_check == at("10:00")

    market.quotes["A"] = (121.0, "2026-12-30 11:00:00")
    await tracker.tick(at("11:00"))
    assert statuses(book)["A"] == "Target hit"

    market.quotes["B"] = (103.0, "2026-12-30 16:00:27")
    await tracker.tick(at("16:01"))  # no daily bar yet: the price after the close
    done = {t.symbol: t for t in book.load()}
    assert (done["B"].status, done["B"].exit_price) == ("Closed at close", 103.0)
    assert done["B"].exit_time == at("15:30")
    assert (done["C"].status, done["D"].status) == ("Not entered", "Not entered")
    assert market.connected[-1] == (True, True)


async def test_the_daily_bar_is_preferred_for_the_close(settings: Settings) -> None:
    tracker, market, book = await tracked(settings, opened(last_seen=at("15:28")))
    market.quotes = {"INFY": (103.0, "2026-12-30 16:00:27")}
    market.bars = {"INFY": (130.0, 80.0, 102.5)}
    await tracker.tick(at("18:00"))
    trade = book.load()[0]
    assert (trade.status, trade.exit_price) == ("Closed at close", 102.5)


async def test_an_unwatched_afternoon_is_judged_by_the_bar(settings: Settings) -> None:
    tracker, market, book = await tracked(settings, opened(last_seen=at("10:00")))
    market.quotes = {"INFY": (103.0, "2026-12-30 16:00:27")}
    market.bars = {"INFY": (110.0, 80.0, 102.5)}
    await tracker.tick(at("18:00"))
    trade = book.load()[0]
    assert (trade.status, trade.exit_price) == ("Stop hit", 90.0)


async def test_a_stale_price_does_not_close_a_trade(settings: Settings) -> None:
    tracker, market, book = await tracked(settings, opened())
    market.quotes = {"INFY": (103.0, "2026-12-30 13:00:00")}
    await tracker.tick(at("15:30"))
    assert statuses(book) == {"INFY": "Open"}


async def test_nothing_is_fetched_when_the_market_is_shut(settings: Settings) -> None:
    tracker, market, _ = await tracked(settings, waiting(scanned_at=at("07:00")))
    await tracker.tick(at("08:00"))
    assert not market.connected
    assert tracker.last_check is None


async def test_a_scan_on_a_holiday_is_never_entered(settings: Settings) -> None:
    holiday = date(2026, 12, 25)
    tracker, market, book = await tracked(settings, waiting(day=holiday))
    await tracker.tick(at("11:00", holiday))
    assert statuses(book) == {"INFY": "Not entered"}
    assert not market.connected


async def test_earlier_days_are_settled_or_retried(settings: Settings) -> None:
    before = date(2026, 12, 29)
    tracker, market, book = await tracked(
        settings, opened("A", before), opened("B", before), waiting("C", before)
    )
    market.bars = {"A": (121.0, 89.0, 100.0)}
    await tracker.tick(at("08:00"))
    assert statuses(book) == {"A": "Stop hit", "B": "Open", "C": "Not tracked"}
    assert market.connected == [(False, True)]  # the history server only

    market.bars["B"] = (121.0, 95.0, 100.0)
    await tracker.tick(at("08:01"))  # too soon to ask again
    assert statuses(book)["B"] == "Open"
    await tracker.tick(at("08:16"))
    assert statuses(book)["B"] == "Target hit"


def test_the_last_price_is_kept() -> None:
    trade = move(waiting(), 104.5, "10:00")
    assert (trade.status, trade.last_price, trade.last_seen) == ("Waiting", 104.5, at("10:00"))


class TickertapeMarket:
    """NSE live prices and Tickertape charts, without the history server."""

    def __init__(self, minutes: dict[str, list[float]], hours: dict[str, list[float]]) -> None:
        self.minutes, self.hours = minutes, hours
        self.charts: list[str] = []

    def available(self, server: Server) -> bool:
        return server != "history"

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        if tool == "cm_get_stock_quote":
            raise ToolError("no quote")
        if tool == "in_resolve_sid_read":
            tickers = [i["ticker"] for i in arguments["identifiers"]]
            return {"text": "\n".join(f"id:{t}|nseTicker:{t}" for t in tickers)}
        if tool == "in_stock_chart_read":
            kind = arguments["type"]
            self.charts.append(kind)
            sid = arguments[kind]["sids"][0]
            day, step = (TODAY, "minutes") if kind == "intraday" else (date(2026, 12, 29), "hours")
            prices = getattr(self, step).get(sid, [])
            lines = [f"{day}T0{4 + n % 5}:00:00.000Z,{p},100" for n, p in enumerate(prices)]
            other = [f"{day - timedelta(days=1)}T05:00:00.000Z,500,100"]  # another day: ignored
            return [{"sid": sid, "points": "\n".join(["ts,lp,v", *other, *lines])}]
        raise ToolError(f"unexpected {tool}")

    @asynccontextmanager
    async def connect(self, settings: Settings, emit: Emit) -> AsyncGenerator[TickertapeMarket]:
        assert settings.tickertape_mcp_url is not None
        yield self


async def test_without_nse_history_tickertape_prices_settle_trades(settings: Settings) -> None:
    configured = Settings(
        _env_file=None,
        state_dir=settings.state_dir,
        nse_live_mcp_url="https://live.example/mcp",
        tickertape_mcp_url="https://mcp.tickertape.in/mcp",
    )
    before = date(2026, 12, 29)
    book = TradeBook(configured)
    gap = opened("A", watch_gap=True, last_seen=at("11:00"))
    await book.add([gap, opened("B", before)])
    market = TickertapeMarket(
        minutes={"A": [100.0, 112.0, 121.5, 115.0]}, hours={"B": [99.0, 89.0, 95.0]}
    )
    tracker = Tracker(configured, book, connect=market.connect)
    await tracker.tick(at("18:00"))
    done = {t.symbol: t for t in book.load()}
    assert (done["A"].status, done["A"].exit_price) == ("Target hit", 120.0)
    assert (done["B"].status, done["B"].exit_price) == ("Stop hit", 90.0)
    assert sorted(market.charts) == ["historical", "intraday"]


# ----------------------------------------------------------------------------- storage


async def test_storage_round_trip_and_damage(settings: Settings) -> None:
    book, store = TradeBook(settings), ScanStore(settings)
    assert book.load() == []
    trade = close_trade(opened("A"), "Target hit", "target", 120.0, at("11:00"), 5.0)
    await book.add([trade])
    with closing(sqlite3.connect(store.folder / "trades.db")) as db, db:
        db.execute("INSERT INTO trades (id, status, trade) VALUES ('broken', 'Open', '[1]')")
    assert TradeBook(settings).load() == [trade]
    await book.add([waiting("B")])
    assert [t.symbol for t in book.load()] == ["A", "B"]
    await book.update([waiting("A")])  # a settled trade is never overwritten
    assert book.load()[0] == trade
    with closing(sqlite3.connect(store.folder / "trades.db")) as db:  # kept for a person to mend
        assert db.execute("SELECT trade FROM trades WHERE id = 'broken'").fetchone() == ("[1]",)


async def test_files_of_earlier_versions_are_imported_once(settings: Settings) -> None:
    result = await live_result(settings)
    folder = settings.state_dir / "daily_scan"
    (folder / "results").mkdir(parents=True)
    old = folder / "results" / "2026-12-30_110000_live.json"
    old.write_text(result.model_dump_json(), "utf-8")
    (folder / "results" / "2026-12-29_110000_live.json").write_text("{}", "utf-8")
    newer = result.model_copy(update={"as_of": at("11:30"), "run_id": "r2", "index": "Nifty 500"})
    (folder / "latest_live.json").write_text(newer.model_dump_json(), "utf-8")
    trade = waiting("A")
    lines = f'{trade.model_dump_json()}\n{{"id": "broken"\n'
    (folder / "trades_live.json").write_text(lines, "utf-8")

    store = ScanStore(settings)
    assert store.latest("live") == newer
    assert [r.run_id for r in store.latest_of_day("live", TODAY)] == ["r2", result.run_id]
    assert store.results_log("live")["total"] == len(result.rows)
    assert store.by_run(result.run_id, TODAY) == result
    assert TradeBook(settings).load() == [trade]
    assert (folder / "trades_live.json").read_text("utf-8") == lines  # the backup is untouched
    await TradeBook(settings).update([trade.model_copy(update={"status": "Not entered"})])
    assert ScanStore(settings).trades()[0].status == "Not entered"  # not imported again


async def test_a_failed_save_leaves_nothing_behind(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, result = ScanStore(settings), await live_result(settings)

    def fail(*_: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr("live_dashboard.store._set_latest", fail)
    with pytest.raises(sqlite3.OperationalError):
        store.save_scan(result)
    assert (store.scans("live")["scans"], store.results_log("live")["total"]) == ([], 0)


async def test_each_day_has_a_file_and_only_the_newest_are_loaded(settings: Settings) -> None:
    result = await live_result(settings)
    store = ScanStore(settings.model_copy(update={"scan_log_days": 2}))
    days = [TODAY - timedelta(days=n) for n in range(4)]
    for n, day in enumerate(days):
        for clock in ("11:00", "11:30"):
            update = {"as_of": at(clock, day), "run_id": f"r{n}-{clock}"}
            store.save_scan(result.model_copy(update=update))
        event = Event(seq=1, time=at("11:00", day), kind="run", level="info", message=f"day {n}")
        store.save_run(f"r{n}", "live", "Nifty 50", [event], automatic=False, failure=None)
    names = [f"dashboard_{day}_110000.db" for day in reversed(days)]
    assert sorted(p.name for p in store.folder.glob("dashboard_*.db")) == names

    per_day = len(result.rows)  # the second scan of each day found nothing new
    log = store.results_log("live")
    assert (log["scans"], log["total"], log["repeats"]) == (4, 2 * per_day, 2 * per_day)
    assert [e["logged_date"] for e in log["entries"]] == [
        day.isoformat() for day in days[:2] for _ in range(per_day)
    ]
    first = store.results_log("live", limit=per_day + 1)["entries"]
    assert [e["logged_date"] for e in first][-2:] == [days[0].isoformat(), days[1].isoformat()]
    listed = store.scans("live")
    assert {s["date"] for s in listed["scans"]} == {d.isoformat() for d in days[:2]}
    assert listed["days"] == [d.isoformat() for d in days]  # all of them can still be picked

    old = days[3]
    assert store.results_log("live", old)["total"] == per_day
    assert len(store.scans("live", old)["scans"]) == 2
    assert store.scan(f"{old}_110000_live") is not None
    assert [r["id"] for r in store.runs("live", old)["runs"]] == ["r3"]
    assert store.events("r3") == []
    assert store.events("r3", old)[0]["message"] == "day 3"
    assert store.runs("live")["day"] == days[0].isoformat()
    assert store.runs("live", old - timedelta(days=1))["runs"] == []


async def test_logs_and_every_index_of_today_survive_a_restart(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "now_ist", lambda: at("11:00"))

    def app() -> httpx.AsyncClient:
        made = server.create_app(
            settings,
            make_sources=lambda _, now: mock_sources(settings, now, delay=0),
            index_names=lambda _: ["Nifty 50", "Nifty 500"],
        )
        transport = httpx.ASGITransport(app=made)
        return httpx.AsyncClient(transport=transport, base_url="http://localhost:8000")

    async with app() as http:
        for index in ("Nifty 500", "Nifty 50"):
            body = {"mode": "live", "index": index}
            run_id = (await http.post("/api/scan", json=body)).json()["run_id"]
            shown = (await http.get(f"/api/runs/{run_id}/events")).text
    async with app() as http:  # a new server on the same files
        state = (await http.get("/api/state")).json()
        assert {r["index"] for r in state["today"]} == {"Nifty 500", "Nifty 50"}
        logs = (await http.get("/api/logs")).json()
        assert logs["days"] == [TODAY.isoformat()]
        assert {r["index"] for r in logs["runs"]} == {"Nifty 500", "Nifty 50"}
        events = (await http.get(f"/api/logs/{run_id}")).json()["events"]
        assert [e["seq"] for e in events] == list(range(1, shown.count("event: log") + 1))
        assert "mcp" in {e["kind"] for e in events}
        assert (await http.get("/api/logs/none")).status_code == 404


# ----------------------------------------------------------------------------- sample data


def test_sample_trades(settings: Settings) -> None:
    now = at("11:00")
    trades = mock_trades(settings, now)
    assert trades == mock_trades(settings, now)
    calendar = MarketCalendar()
    assert all(calendar.is_trading_day(t.scan_date) for t in trades)
    assert len({t.id for t in trades}) == len(trades)
    past = [t for t in trades if t.scan_date < TODAY]
    closed = [t for t in past if t.status in CLOSED]
    assert 60 <= len(closed) <= 90
    assert {t.status for t in past} == {*CLOSED, "Not entered"} - {"Exited"}  # needs a person
    assert TODAY - timedelta(days=63) < min(t.scan_date for t in past)
    assert {t.status for t in trades if t.scan_date == TODAY} == {"Open", "Waiting"}
    for t in closed:
        assert t.entry_time is not None
        assert t.exit_time is not None
        assert t.entry_price is not None
        assert t.exit_price is not None
        assert t.scanned_at < t.entry_time < t.exit_time <= at("15:30", t.scan_date)
        assert t.levels.buy_low <= t.entry_price <= t.levels.buy_high
        assert t.levels.stop <= t.exit_price <= t.levels.target
        assert (t.charges or 0) > 0
    wins = sum((t.net_pnl or 0) > 0 for t in closed)
    assert 0.25 < wins / len(closed) < 0.65  # neither hopeless nor flattering
    morning = sum(t.entry_time.hour < 12 for t in closed if t.entry_time)
    assert morning > len(closed) / 2
    weekend = mock_trades(settings, at("11:00", date(2026, 12, 27)))
    assert all(t.status not in ("Open", "Waiting") for t in weekend)


# ----------------------------------------------------------------------------- HTTP


@pytest.fixture
async def client(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(server, "now_ist", lambda: at("11:00"))

    def sources(mode: Mode, now: datetime) -> Sources:
        return mock_sources(settings, now, delay=0)

    @asynccontextmanager
    async def quote_tools() -> AsyncGenerator[MockTools]:
        yield MockTools(at("11:00"), lambda *_a, **_k: None, 0)

    app = server.create_app(
        settings,
        make_sources=sources,
        index_names=lambda _: ["Nifty 50"],
        quote_tools=quote_tools,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as http:
        yield http


async def scan(http: httpx.AsyncClient, mode: str) -> str:
    started = await http.post("/api/scan", json={"mode": mode, "index": "Nifty 50"})
    events = await http.get(f"/api/runs/{started.json()['run_id']}/events")
    return events.text


async def test_api_shape_for_live_and_mock(client: httpx.AsyncClient, settings: Settings) -> None:
    empty = (await client.get("/api/trades")).json()
    assert set(empty) == {"mode", "sample", "trades", "cost_bps_per_side", "capital_note",
                          "tracking"}  # fmt: skip
    assert (empty["mode"], empty["sample"], empty["trades"]) == ("live", False, [])
    assert empty["cost_bps_per_side"] == 5.0
    assert "0.5%" in empty["capital_note"]
    assert empty["tracking"] == {"enabled": True, "market_open": True, "last_check": None}

    sample = (await client.get("/api/trades", params={"mode": "mock"})).json()
    assert (sample["mode"], sample["sample"]) == ("mock", True)
    dates = [t["scan_date"] for t in sample["trades"]]
    assert dates == sorted(dates, reverse=True)
    assert set(sample["trades"][0]) == set(PaperTrade.model_fields)
    assert (await client.get("/api/trades", params={"mode": "x"})).status_code == 422
    assert TradeBook(settings).load() == []


async def test_a_trade_starts_only_when_a_person_asks(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    assert "press Buy" not in await scan(client, "mock")
    events = await scan(client, "live")  # the same sample sources, run as a live scan
    assert "press Buy" in events
    assert TradeBook(settings).load() == []  # the scan itself starts nothing

    shown = (await client.get("/api/state")).json()["latest"]["live"]
    symbol = next(r["symbol"] for r in shown["rows"] if r["levels"])
    ask = {"run_id": shown["run_id"], "symbol": symbol}
    started = await client.post("/api/trades", json=ask)
    assert (started.status_code, started.json()["status"]) == (201, "Waiting")
    live = (await client.get("/api/trades")).json()["trades"]
    assert [(t["symbol"], t["mode"]) for t in live] == [(symbol, "live")]
    state = (await client.get("/api/state")).json()
    assert state["trades_today"] == {"waiting": 1, "open": 0, "closed": 0}

    again = await client.post("/api/trades", json=ask)
    assert again.status_code == 409
    assert "already followed" in again.json()["error"]
    old = await client.post("/api/trades", json={**ask, "run_id": "gone"})
    assert old.status_code == 409
    assert "no longer available" in old.json()["error"]
    elsewhere = await client.post("/api/trades", json=ask, headers={"origin": "http://evil.test"})
    assert elsewhere.status_code == 403
    assert len(TradeBook(settings).load()) == 1


async def test_a_person_can_exit_a_trade_at_any_time(
    client: httpx.AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await scan(client, "live")
    shown = (await client.get("/api/state")).json()["latest"]["live"]
    symbols = [r["symbol"] for r in shown["rows"] if r["levels"]][:2]
    for symbol in symbols:
        await client.post("/api/trades", json={"run_id": shown["run_id"], "symbol": symbol})
    book = TradeBook(settings)
    waiting, bought = book.load()
    ask = {"trade_id": waiting.id}
    dropped = await client.post("/api/trades/exit", json=ask)
    assert (dropped.status_code, dropped.json()["status"]) == (200, "Cancelled")
    assert dropped.json()["net_pnl"] is None
    again = await client.post("/api/trades/exit", json=ask)
    assert (again.status_code, "already ended" in again.json()["error"]) == (409, True)
    assert (await client.post("/api/trades/exit", json={"trade_id": "x"})).status_code == 404

    got = await client.post("/api/quotes", json={"symbols": [bought.symbol], "run_ids": []})
    price = got.json()["quotes"][bought.symbol]["price"]
    levels = bought.levels.model_copy(update={"stop": price * 0.9, "target": price * 1.1})
    entry = {"status": "Open", "entry_price": price - 1, "entry_time": at("10:30")}
    entered = bought.model_copy(update={**entry, "levels": levels, "scanned_at": at("10:29")})
    await book.update([entered])
    ask = {"trade_id": bought.id}
    monkeypatch.setattr(server, "now_ist", lambda: at("15:45"))
    late = await client.post("/api/trades/exit", json=ask)
    assert (late.status_code, "market is closed" in late.json()["error"]) == (409, True)
    monkeypatch.setattr(server, "now_ist", lambda: at("11:00"))
    foreign = await client.post(
        "/api/trades/exit", json=ask, headers={"origin": "http://evil.test"}
    )
    assert foreign.status_code == 403
    ended = (await client.post("/api/trades/exit", json=ask)).json()
    assert (ended["status"], ended["exit_reason"]) == ("Exited", "person")
    assert ended["exit_price"] == price
    assert ended["gross_pnl"] == pytest.approx(bought.quantity, abs=0.01)
    assert ended["net_pnl"] == pytest.approx(ended["gross_pnl"] - ended["charges"], abs=0.01)
    await book.update([entered])  # a check that began before the exit
    assert book.load()[1].status == "Exited"
    state = (await client.get("/api/state")).json()
    assert state["trades_today"] == {"waiting": 0, "open": 0, "closed": 1}


@pytest.mark.parametrize(
    ("price", "clock", "status", "booked"),
    [
        (101.0, "11:00", "Exited", 101.0),
        (99.0, "10:40", "Exited", 100.5),  # older than the last price seen
        (120.0, "11:00", "Target hit", 110.0),
        (80.0, "11:00", "Stop hit", 90.0),
    ],
)
async def test_exit_uses_the_newest_price(
    settings: Settings, price: float, clock: str, status: str, booked: float
) -> None:
    result = await live_result(settings)
    symbol = next(r.symbol for r in result.rows if r.levels)
    trade = trade_from(result, symbol, at("10:00"))
    levels = trade.levels.model_copy(update={"stop": 90.0, "target": 110.0})
    seen = {"entry_time": at("10:30"), "last_seen": at("10:50"), "last_price": 100.5}
    update = {"levels": levels, "status": "Open", "entry_price": 100.0, **seen}
    ended = exit_now(trade.model_copy(update=update), price, at(clock), Session(), 5.0)
    assert (ended.status, ended.exit_price) == (status, booked)


async def test_no_trade_starts_after_the_close(
    client: httpx.AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await scan(client, "live")
    shown = (await client.get("/api/state")).json()["latest"]["live"]
    symbol = next(r["symbol"] for r in shown["rows"] if r["levels"])
    monkeypatch.setattr(server, "now_ist", lambda: at("15:31"))
    late = await client.post("/api/trades", json={"run_id": shown["run_id"], "symbol": symbol})
    assert late.status_code == 409
    assert "closed for the day" in late.json()["error"]
    assert TradeBook(settings).load() == []


async def test_quotes_for_every_stock_on_the_page(client: httpx.AsyncClient) -> None:
    await scan(client, "live")
    shown = (await client.get("/api/state")).json()["latest"]["live"]
    symbols = [r["symbol"] for r in shown["rows"]]
    ask = {"symbols": [*symbols, "NOPE"], "run_ids": ["gone", shown["run_id"]]}
    body = (await client.post("/api/quotes", json=ask)).json()
    assert set(body["quotes"]) == set(symbols)
    assert set(body["errors"]) == {"NOPE"}
    assert body["market_open"] is True
    setups = {r["symbol"] for r in shown["rows"] if r["levels"]}
    assert {s for s, q in body["quotes"].items() if "buy_status" in q} == setups
    assert (await client.post("/api/quotes", json={"symbols": []})).status_code == 422


async def test_the_day_log_adds_only_new_or_changed_stocks(settings: Settings) -> None:
    first = await live_result(settings)
    ScanStore(settings).save_scan(first)
    moved, *others = first.rows
    assert moved.price is not None
    changed = moved.model_copy(update={"price": moved.price + 1})
    # The second scan finds one stock at a new price; its new price time alone is no change.
    same = [r.model_copy(update={"price_time": "2026-12-30 11:29:00"}) for r in others]
    later = {"as_of": at("11:30"), "run_id": "r2", "index": "Nifty 500"}
    ScanStore(settings).save_scan(first.model_copy(update={**later, "rows": (changed, *same)}))

    log = ScanStore(settings).results_log("live", TODAY)
    assert (log["scans"], log["repeats"]) == (2, len(others))
    assert log["total"] == len(log["entries"]) == len(first.rows) + 1
    newest, *before = log["entries"]
    assert (newest["symbol"], newest["price"]) == (moved.symbol, moved.price + 1)
    assert (newest["logged_change"], newest["logged_index"]) == ("Changed", "Nifty 500")
    assert (newest["logged_date"], newest["logged_time"]) == ("2026-12-30", "11:30:00")
    old = next(e for e in before if e["symbol"] == moved.symbol)
    assert (old["logged_change"], old["logged_latest"], newest["logged_latest"]) == (
        "New", False, True)  # fmt: skip
    found = ScanStore(settings).results_log("live", query=f" {moved.symbol.lower()} ", limit=1)
    assert (found["total"], len(found["entries"])) == (2, 1)
    yesterday = ScanStore(settings).results_log("live", TODAY - timedelta(days=1))
    assert yesterday["entries"] == []


async def test_an_automatic_scan_is_kept_only_when_it_adds_something(settings: Settings) -> None:
    first = await live_result(settings)
    ScanStore(settings).save_scan(first)
    row, *others = first.rows
    assert row.price is not None

    def automatic(clock: str, **change: Any) -> None:
        rows = (row.model_copy(update=change), *others)
        update = {"as_of": at(clock), "run_id": clock, "automatic": True, "rows": rows}
        ScanStore(settings).save_scan(first.model_copy(update=update))

    automatic("11:30", price=row.price + 1)  # a moved price alone
    assert ScanStore(settings).results_log("live")["scans"] == 1
    automatic("11:35", buy_status="Expired")
    log = ScanStore(settings).results_log("live")
    assert (log["scans"], log["total"]) == (2, len(first.rows) + 1)
    assert (log["entries"][0]["symbol"], log["entries"][0]["logged_automatic"]) == (
        row.symbol, True)  # fmt: skip

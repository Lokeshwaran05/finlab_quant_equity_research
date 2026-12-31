"""Agent 2 of the daily scan, against fakes and in-process MCP servers with real reply formats."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from mcp import Client
from mcp.server import MCPServer

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST
from live_dashboard import mcp_tools, screener
from live_dashboard.fundamentals import judge, read_fundamentals
from live_dashboard.mcp_tools import Server, ToolError, open_tools
from live_dashboard.models import (
    Catalyst,
    Fundamentals,
    ScanRow,
    SourceRef,
    Technicals,
    TrackedStock,
    TradeLevels,
)
from live_dashboard.quotes import cross_check, live_quote
from live_dashboard.screener import refresh_status, run_agent2
from live_dashboard.technicals import (
    _momentum,
    _volume_balance,
    below_long_average,
    buy_status,
    daily_bars,
    read_technicals,
    trade_levels,
)

NOW = datetime(2026, 12, 30, 11, 30, tzinfo=IST)
TODAY = NOW.date()
LEVELS = TradeLevels(buy_low=98.0, buy_high=101.0, target=120.0, stop=90.0)
# Figures as Tickertape's screener names them, and one reply line of its id lookup.
RATIOS = {"ttmPe": 12.0, "roce": 22.5, "dbtEqt": 0.1, "roe": 18.0, "promShrPled": 0}
SID_LINE = (
    "id:INFY|isin:INE009A01021|exchange:NSE|nseTicker:INFY|bseTicker:INFY|assetType:stock|"
    "slug:/stocks/infosys-INFY"
)


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


class Log:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, Any, str]] = []

    def __call__(self, kind: str, message: str, data: Any = None, level: str = "info") -> None:
        self.events.append((kind, message, data, level))

    def text(self) -> str:
        return json.dumps(self.events)


def history(
    *,
    symbol: str = "INFY",
    end: date = TODAY,
    sessions: int = 130,
    factor_before: date | None = None,
) -> list[dict[str, Any]]:
    """A gently rising series; prices before ``factor_before`` are doubled (a 1:1 bonus)."""
    rows = []
    for n in range(sessions):
        day = end - timedelta(days=sessions - 1 - n)
        close = 100.0 + 0.3 * n + (1.0 if n % 3 == 0 else 0.0)
        scale = 2.0 if factor_before and day < factor_before else 1.0
        rows.append(
            {"symbol": symbol, "series": "EQ", "open": close * scale, "high": (close + 1) * scale,
             "low": (close - 1) * scale, "close": close * scale, "prevClose": close * scale,
             "volume": 1000 / scale, "date": day.isoformat()}
        )  # fmt: skip
    return rows


def action(ex: date, kind: str = "BONUS", purpose: str = "Bonus 1:1", factor: float = 0.5) -> Any:
    return {"exDate": str(ex), "actionType": kind, "purpose": purpose, "adjustmentFactor": factor}


class FakeTools:
    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        actions: list[Any] | None = None,
        price: float = 138.0,
        ratios: dict[str, Any] | None = None,
        down: tuple[str, ...] = (),
        actions_reply: dict[str, Any] | None = None,
    ) -> None:
        self.rows = history() if rows is None else rows
        self.actions = actions or []
        self.price = price
        self.ratios = RATIOS if ratios is None else ratios
        self.down = down
        self.actions_reply = actions_reply
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def available(self, server: Server) -> bool:
        return server not in self.down

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((tool, arguments))
        if not self.available(server):
            raise ToolError("not connected")
        if tool == "get_stock_history":
            end = arguments["endDate"]
            chunk = [r for r in self.rows if r["date"] <= end][-60:]
            following = None
            if chunk:
                following = str(date.fromisoformat(chunk[0]["date"]) - timedelta(days=1))
            return {"symbol": arguments["symbol"], "data": chunk, "next_end_date": following}
        if tool == "get_corporate_actions":
            return self.actions_reply or {"count": len(self.actions), "actions": self.actions}
        if tool == "cm_get_stock_quote":
            stock = {
                "symbol": arguments["symbol"],
                "lastTradedPrice": self.price,
                "latestTimestamp": "2026-12-30 11:28:31",
            }
            return {"stock": stock}
        if tool == "get_index_valuation":
            return {"index": arguments["indexName"], "date": "2026-12-29", "pe": {"current": 20.0}}
        if tool == "in_resolve_sid_read":
            return {"text": SID_LINE}
        if tool == "in_screen_stocks_read":
            return {"results": [{"sid": "INFY", "ticker": "INFY", "metrics": self.ratios}]}
        if tool == "in_stock_chart_read":
            lines = [f"{r['date']}T00:00:00.000Z,{r['close']},{r['volume']}" for r in self.rows]
            points = "\n".join(["# showing most recent points", "ts,lp,v", *lines])
            return [{"points": points, "sid": arguments["historical"]["sids"][0], "h": 1, "l": 0}]
        raise ToolError(f"unexpected tool {tool}")


def catalyst(signal: str = "Positive") -> Catalyst:
    source = SourceRef(publisher="NSE filing", title="Results", published_at=NOW)
    return Catalyst.model_validate(
        {
            "symbol": "INFY",
            "signal": signal,
            "score": 0.6 if signal == "Positive" else -0.6,
            "summary": "Profit rose 20%.",
            "sources": (source,),
        }
    )


def stock(kind: str = "COMPANY", sector: str = "Information Technology") -> TrackedStock:
    return TrackedStock.model_validate(
        {"symbol": "INFY", "name": "Infosys", "sector": sector, "kind": kind}
    )


async def row(tools: FakeTools, *, signal: str = "Positive", kind: str = "COMPANY") -> ScanRow:
    return await run_agent2(stock(kind), catalyst(signal), tools, settings(), NOW, Log())


async def test_bars_chain_chunks_and_exclude_today() -> None:
    tools = FakeTools()
    bars = await daily_bars(tools, "INFY", NOW)
    assert len(bars) >= 120
    assert bars.index[-1].date() == TODAY - timedelta(days=1)  # today's bar is never read
    assert str(bars.index.tz) == "Asia/Kolkata"
    assert bars.index.is_monotonic_increasing
    ends = [a["endDate"] for name, a in tools.calls if name == "get_stock_history"]
    assert ends[0] == "2026-12-29"
    assert len(ends) >= 2


async def test_bonus_is_adjusted() -> None:
    ex = TODAY - timedelta(days=40)
    adjusted = await daily_bars(FakeTools(history(factor_before=ex), [action(ex)]), "INFY", NOW)
    plain = await daily_bars(FakeTools(), "INFY", NOW)
    assert adjusted["close"].to_list() == pytest.approx(plain["close"].to_list())
    assert adjusted["volume"].to_list() == pytest.approx(plain["volume"].to_list())


@pytest.mark.parametrize(
    ("tools", "reason"),
    [
        (FakeTools(actions=[action(TODAY - timedelta(30), "OTHER", "Demerger", 1.0)]), "adjusted"),
        (FakeTools(actions=[action(TODAY - timedelta(30), "OTHER", "Rights 1:5", 1.0)]), "adjust"),
        (FakeTools(actions=[action(TODAY - timedelta(30), factor=1.0)]), "no adjustment factor"),
        (FakeTools(actions_reply={"error": "lookup failed", "actions": []}), "incomplete"),
        (FakeTools(actions_reply={"warning": "partial", "actions": []}), "incomplete"),
        (FakeTools(history(factor_before=TODAY - timedelta(30))), "price jump"),
        (FakeTools(history(end=TODAY - timedelta(20))), "stale"),
    ],
    ids=["demerger", "rights", "factor one", "error", "warning", "jump", "stale"],
)
async def test_unsafe_history_is_refused(tools: FakeTools, reason: str) -> None:
    with pytest.raises(ToolError, match=reason):
        await daily_bars(tools, "INFY", NOW)


async def test_dividends_and_old_actions_are_ignored() -> None:
    actions = [
        action(TODAY - timedelta(30), "DIVIDEND", "Dividend", 1.0),
        action(TODAY - timedelta(900), "OTHER", "Demerger", 1.0),
    ]
    assert len(await daily_bars(FakeTools(actions=actions), "INFY", NOW)) >= 120


@pytest.mark.parametrize(
    "sector", ["Information Technology", "Financial Services", "Healthcare", "Power", "Textiles"]
)
async def test_technicals_and_levels(sector: str) -> None:
    technicals = read_technicals(await daily_bars(FakeTools(), "INFY", NOW), sector)
    assert technicals.trend == "Bullish"
    assert technicals.summary.startswith("Bullish: ")
    assert "RSI" in technicals.summary
    assert "VWAP" not in technicals.values
    levels = trade_levels(technicals.last_close, technicals.atr, settings())
    assert levels is not None
    assert levels.stop < levels.buy_low < technicals.last_close < levels.buy_high < levels.target


async def test_the_200_day_average_volume_and_momentum_join_the_signals() -> None:
    bars = await daily_bars(FakeTools(history(sessions=260)), "INFY", NOW)
    technicals = read_technicals(bars, "Information Technology")
    closes = bars["close"].to_numpy()
    assert technicals.values["SMA_200"] == pytest.approx(closes[-200:].mean())
    assert technicals.values["MOMENTUM_63"] == pytest.approx(closes[-1] / closes[-64] - 1)
    assert "VOLUME_BALANCE_20" in technicals.values
    assert "above the 200-day average" in technicals.summary
    assert "3-month return +" in technicals.summary
    assert technicals.strength is not None
    assert technicals.strength.total == 7  # the sector's four, plus the three checks
    assert not below_long_average(technicals)


async def test_without_200_sessions_there_is_no_long_average() -> None:
    technicals = read_technicals(await daily_bars(FakeTools(), "INFY", NOW), None)
    assert "SMA_200" not in technicals.values
    assert "no 200-day average: under 200 sessions" in technicals.summary
    assert technicals.strength is not None
    assert technicals.strength.total == 6
    assert not below_long_average(technicals)


def test_volume_counts_for_the_side_it_traded_on() -> None:
    close = np.array([100.0 + n for n in range(21)])
    heavy_up = np.ones(21)
    assert _volume_balance(close, heavy_up).signal == pytest.approx(1.0)
    falling = close[::-1].copy()
    assert _volume_balance(falling, heavy_up).signal == pytest.approx(-1.0)
    mixed = np.array([100.0, *([101.0, 100.0] * 10)])
    volume = np.array([1.0, *([3.0, 1.0] * 10)])  # rises on three times the volume of falls
    assert _volume_balance(mixed, volume).values["VOLUME_BALANCE_20"] == pytest.approx(0.5)


def test_momentum_is_the_three_month_return() -> None:
    close = np.array([100.0] * 10 + [100.0 + n * 0.1 for n in range(64)])
    reading = _momentum(close)
    assert reading.values["MOMENTUM_63"] == pytest.approx(close[-1] / close[-64] - 1)
    assert reading.signal == pytest.approx(reading.values["MOMENTUM_63"] / 0.15)
    assert _momentum(np.array([100.0] * 10 + [130.0] * 64 + [200.0])).signal == 1.0


async def test_a_close_below_the_200_day_average_gets_no_buy_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    below = Technicals(
        trend="Bullish",
        score=0.6,
        summary="Bullish: 2.0% below the 200-day average",
        atr=2.0,
        last_close=98.0,
        last_session=str(TODAY - timedelta(days=1)),
        values={"SMA_200": 100.0},
    )
    monkeypatch.setattr(screener, "read_technicals", lambda *_: below)
    result = await row(FakeTools(price=98.0))
    assert result.buy_status == "No buy setup"
    assert result.levels is None
    above = below.model_copy(update={"values": {"SMA_200": 90.0}})
    monkeypatch.setattr(screener, "read_technicals", lambda *_: above)
    assert (await row(FakeTools(price=98.0))).levels is not None


def results(row: ScanRow) -> dict[str, str]:
    return {c.name: c.result for c in row.setup_checks}


async def test_a_setup_lists_every_check_it_passed() -> None:
    result = await row(FakeTools())
    assert result.levels is not None
    assert results(result) == {
        "News": "Passed",
        "Fundamentals": "Passed",
        "Technicals": "Passed",
        "200-day average": "Not checked",  # the fake history has 130 sessions
        "Price levels": "Passed",
    }
    assert result.setup_checks[0].detail == "Positive catalyst"
    assert result.setup_checks[3].detail == "under 200 sessions of history"


async def test_no_buy_setup_says_which_checks_failed() -> None:
    result = await row(FakeTools(ratios={**RATIOS, "roce": 3.0, "roe": 4.0}), signal="Negative")
    assert result.buy_status == "No buy setup"
    checks = results(result)
    assert (checks["News"], checks["Fundamentals"], checks["Technicals"]) == (
        "Failed",
        "Failed",
        "Passed",
    )
    assert result.setup_checks[-1].detail == "a check above failed"
    assert checks["Price levels"] == "Not checked"


async def test_missing_data_is_not_checked_rather_than_failed() -> None:
    result = await row(FakeTools(down=("history", "tickertape")))
    assert result.buy_status == "Data incomplete"
    checks = results(result)
    assert "Failed" not in checks.values()
    assert checks["Technicals"] == checks["Price levels"] == "Not checked"


async def test_the_200_day_check_fails_with_its_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    below = Technicals(
        trend="Bullish",
        score=0.6,
        summary="Bullish",
        atr=2.0,
        last_close=98.0,
        last_session=str(TODAY - timedelta(days=1)),
        values={"SMA_200": 100.0},
    )
    monkeypatch.setattr(screener, "read_technicals", lambda *_: below)
    result = await row(FakeTools(price=98.0))
    check = next(c for c in result.setup_checks if c.name == "200-day average")
    assert (check.result, check.detail) == ("Failed", "close 2.0% below it")


def test_no_levels_when_the_stop_would_not_be_positive() -> None:
    assert trade_levels(10.0, 20.0, settings()) is None


@pytest.mark.parametrize(
    ("price", "status"),
    [
        (90.0, "Setup failed"),
        (95.0, "Below buy zone"),
        (98.0, "In buy zone"),
        (101.0, "In buy zone"),
        (101.5, "Wait for pullback"),
    ],
)
def test_buy_status(price: float, status: str) -> None:
    assert buy_status(price, LEVELS) == status


def test_judge_company() -> None:
    good = Fundamentals(pe=18, roce=20, debt_to_equity=0.2, roe=18)
    assert judge("COMPANY", good, 20).verdict == "Good"
    weak = Fundamentals(pe=40, roce=5, debt_to_equity=3, roe=4, promoter_pledge=30)
    assert judge("COMPANY", weak, 20).verdict == "Weak"
    mixed = Fundamentals(pe=22, roce=20, debt_to_equity=2, roe=12)
    assert judge("COMPANY", mixed, 20).verdict == "Mixed"


@pytest.mark.parametrize("kind", ["BANK", "NBFC", "OTHER_FINANCIAL"])
def test_lenders_are_never_judged_on_debt(kind: Any) -> None:
    f = Fundamentals(pe=15, roe=16, gnpa=1.5, nim=3.2, debt_to_equity=12, roce=2)
    view = judge(kind, f, 18)
    assert view.verdict == "Good"
    assert not {"Debt/Equity", "ROCE"} & {c.metric for c in view.checks}
    assert "debt" not in view.model_dump_json()


def test_missing_and_negative_values() -> None:
    view = judge("COMPANY", Fundamentals(pe=-4, roe=20), None)
    assert view.verdict == "Incomplete"
    assert view.missing == ("sector P/E", "ROCE", "debt/equity")
    assert view.checks[0].quality == "bad"
    assert "loss-making" in view.checks[0].text
    assert judge("BANK", Fundamentals(), 15).missing == ("P/E", "ROE", "GNPA", "NIM")


async def test_tickertape_figures_are_read_and_never_invented() -> None:
    tools = FakeTools()
    f = await read_fundamentals(tools, "INFY", settings())
    assert (f.pe, f.roce, f.debt_to_equity, f.roe, f.promoter_pledge) == (12, 22.5, 0.1, 18, 0)
    assert (f.gnpa, f.nim, f.source) == (None, None, "Tickertape")
    assert tools.calls == [
        (
            "in_resolve_sid_read",
            {"identifiers": [{"ticker": "INFY"}], "assetType": "stock", "exchange": "NSE"},
        ),
        (
            "in_screen_stocks_read",
            {
                "sids": ["INFY"],
                "project": ["ttmPe", "roce", "dbtEqt", "roe", "promShrPled", "indpe"],
                "match": "{}",
            },
        ),
    ]
    odd = {"ttmPe": "1,234.5", "roce": "12.5%", "dbtEqt": "n/a", "roe": float("nan")}
    f = await read_fundamentals(FakeTools(ratios=odd), "INFY", settings())
    assert (f.pe, f.roce, f.debt_to_equity, f.roe, f.promoter_pledge) == (
        1234.5, 12.5, None, None, None,
    )  # fmt: skip
    # A symbol Tickertape does not list, and no connection, give nothing.
    assert await read_fundamentals(FakeTools(), "ACME", settings()) == Fundamentals()
    down = FakeTools(down=("tickertape",))
    assert await read_fundamentals(down, "INFY", settings()) == Fundamentals()


async def test_a_good_stock_gets_levels() -> None:
    result = await row(FakeTools())
    assert result.view.verdict == "Good"
    assert result.levels is not None
    assert result.price == 138.0
    assert result.price_time == "2026-12-30 11:28:31"
    assert result.sector_index == "Nifty IT"
    assert result.buy_status == buy_status(138.0, result.levels)
    assert result.why.startswith("Good: Profit rose 20%.")


@pytest.mark.parametrize(
    ("tools", "signal", "status"),
    [
        (FakeTools(), "Negative", "No buy setup"),
        (FakeTools(down=("live",)), "Positive", "Data incomplete"),
        (FakeTools(down=("tickertape",)), "Positive", "Data incomplete"),
        (FakeTools(down=("history",)), "Positive", "Data incomplete"),
        (FakeTools(down=("live",)), "Negative", "No buy setup"),
        (
            FakeTools(ratios={"ttmPe": 90, "roce": 2, "dbtEqt": 4, "roe": 1}),
            "Positive",
            "No buy setup",
        ),
    ],
)
async def test_no_levels(tools: FakeTools, signal: str, status: str) -> None:
    result = await row(tools, signal=signal)
    assert (result.buy_status, result.levels) == (status, None)


async def test_incomplete_why_and_bank_note() -> None:
    incomplete = await row(FakeTools(down=("tickertape",)), signal="Negative")
    assert incomplete.why.startswith("Bad news: Profit rose 20%.")
    assert "missing P/E" in incomplete.why
    ratios = {**RATIOS, "dbtEqt": 25.0, "roe": 14}
    log = Log()
    bank = await run_agent2(
        stock("BANK", "Financial Services"), catalyst(), FakeTools(ratios=ratios), settings(),
        NOW, log,
    )  # fmt: skip
    # Tickertape has no GNPA or NIM, so a bank cannot be given a verdict.
    assert (bank.view.verdict, bank.view.missing) == ("Incomplete", ("GNPA", "NIM"))
    assert bank.sector_index == "Nifty Bank"
    assert "debt/equity is not used" in bank.why.lower()
    assert "25" not in bank.why
    assert "GNPA and NIM used, debt/equity skipped" in log.text()


async def test_refresh_and_expiry() -> None:
    result = await row(FakeTools())
    assert result.levels is not None
    fresh = await refresh_status(result, FakeTools(price=1.0), NOW, TODAY)
    assert (fresh.price, fresh.buy_status) == (1.0, "Setup failed")
    old = await refresh_status(result, FakeTools(), NOW + timedelta(days=1), TODAY)
    assert old.buy_status == "Expired"
    down = await refresh_status(result, FakeTools(down=("live",)), NOW, TODAY)
    assert (down.buy_status, down.price) == ("Data incomplete", result.price)
    none = await row(FakeTools(), signal="Negative")
    assert await refresh_status(none, FakeTools(), NOW + timedelta(days=1), TODAY) == none


def serve(monkeypatch: pytest.MonkeyPatch, mcp: MCPServer) -> None:
    """Route URLs containing "down" nowhere and everything else to the in-process server."""

    def connector(url: Any, token: Any) -> Any:
        @asynccontextmanager
        async def connect() -> AsyncGenerator[Client]:
            if "down" in url.get_secret_value():
                raise ConnectionError(f"cannot reach {url.get_secret_value()}")
            async with Client(mcp) as client:
                yield client

        return connect

    monkeypatch.setattr(mcp_tools, "_connector", connector)


def allow(monkeypatch: pytest.MonkeyPatch, *tools: str) -> None:
    monkeypatch.setattr(
        mcp_tools,
        "ALLOWED_TOOLS",
        {server: names | set(tools) for server, names in mcp_tools.ALLOWED_TOOLS.items()},
    )


async def test_calls_failures_and_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mcp = MCPServer("nse")

    @mcp.tool()
    def cm_get_stock_quote(symbol: str) -> str:
        return json.dumps({"stock": {"symbol": symbol}, "list": list(range(10))})

    @mcp.tool()
    def broken(symbol: str) -> str:
        return json.dumps({"error": "SERVER-SECRET-TEXT"})

    @mcp.tool()
    def garbled(symbol: str) -> str:
        return "SERVER-SECRET-TEXT"

    serve(monkeypatch, mcp)
    allow(monkeypatch, "broken", "garbled", "missing")
    log = Log()
    options = settings(
        nse_live_mcp_url="https://live.example/mcp?key=URLKEY",
        nse_live_mcp_token="TOKENVALUE",
        nse_mcp_url="https://down.example/mcp?key=URLKEY",
        tickertape_mcp_url="https://tt.example/mcp",
        state_dir=tmp_path,
    )
    async with open_tools(options, log) as tools:
        assert tools.available("live")
        assert not tools.available("history")
        reply = await tools.call("live", "cm_get_stock_quote", {"symbol": "HDFCBANK"})
        assert len(reply["list"]) == 10
        for tool in ("broken", "garbled", "missing"):
            with pytest.raises(ToolError) as error:
                await tools.call("live", tool, {"symbol": "X"})
            assert "SERVER-SECRET" not in str(error.value)
        with pytest.raises(ToolError, match="not connected"):
            await tools.call("history", "get_stock_history", {})
    text = log.text()
    for secret in ("URLKEY", "TOKENVALUE", "SERVER-SECRET", "example"):
        assert secret not in text
    assert "cm_get_stock_quote(HDFCBANK)" in text
    assert "7 more of 10" in text
    assert "Could not connect to the history MCP server: ConnectionError" in text
    assert "finlab-quant tickertape-login" in text
    assert "broken" in text


async def test_missing_urls_are_named() -> None:
    log = Log()
    async with open_tools(settings(), log) as tools:
        assert not tools.available("live")
    for name in ("NSE_LIVE_MCP_URL", "NSE_MCP_URL", "TICKERTAPE_MCP_URL"):
        assert name in log.text()


@pytest.mark.parametrize(("slow_calls", "works"), [(1, True), (2, False)])
async def test_timeout_is_retried_once(
    monkeypatch: pytest.MonkeyPatch, slow_calls: int, works: bool
) -> None:
    mcp, calls = MCPServer("nse"), []

    @mcp.tool()
    async def quote(symbol: str) -> str:
        calls.append(symbol)
        if len(calls) <= slow_calls:
            await asyncio.sleep(2)
        return "{}"

    serve(monkeypatch, mcp)
    allow(monkeypatch, "quote")
    monkeypatch.setattr(mcp_tools, "CALL_TIMEOUT", 0.2)
    async with open_tools(settings(nse_mcp_url="https://h.example/mcp"), Log()) as tools:
        if works:
            assert await tools.call("history", "quote", {"symbol": "X"}) == {}
        else:
            with pytest.raises(ToolError, match="no reply in time"):
                await tools.call("history", "quote", {"symbol": "X"})
    assert len(calls) == 2


class QuoteTools:
    """NSE live and Tickertape, either of which can be switched off, with quotes of set times."""

    def __init__(
        self,
        *,
        live: bool,
        tickertape: bool,
        live_fails: bool = False,
        nse_stamp: str = "2026-12-30 11:28:31",
        tickertape_at: str = "2026-12-30T05:57:00.000Z",  # 11:27 IST
        tickertape_price: float = 1503.0,
    ) -> None:
        self.on = {"live": live, "tickertape": tickertape, "history": False}
        self.live_fails = live_fails
        self.nse_stamp, self.tickertape_at = nse_stamp, tickertape_at
        self.tickertape_price = tickertape_price
        self.calls: list[str] = []

    def available(self, server: Server) -> bool:
        return self.on[server]

    async def call(self, server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        self.calls.append(tool)
        if tool == "cm_get_stock_quote":
            if self.live_fails:
                raise ToolError("timed out")
            stock = {"symbol": arguments["symbol"], "lastTradedPrice": 1500.0}
            return {"stock": {**stock, "latestTimestamp": self.nse_stamp}}
        if tool == "in_resolve_sid_read":
            return {"text": "id:TCS|isin:INE467B01029|nseTicker:TCS|name:TCS"}
        if tool == "in_stock_overview_read":
            assert arguments == {"sids": ["TCS"]}
            quote = {"sid": "TCS", "price": self.tickertape_price, "date": self.tickertape_at}
            return {"quotes": [quote]}
        raise AssertionError(tool)


async def test_nse_gives_the_live_price_when_connected() -> None:
    tools = QuoteTools(live=True, tickertape=True)
    quote = await live_quote(tools, "TCS", NOW)
    assert (quote.price, quote.stamp, quote.source, quote.market_open) == (
        1500.0,
        "2026-12-30 11:28:31",
        "NSE",
        True,
    )
    assert quote.fields(NOW)["price_age_seconds"] == 89
    assert "in_stock_overview_read" not in tools.calls


@pytest.mark.parametrize("live", [False, True])
async def test_tickertape_gives_the_price_without_nse(live: bool) -> None:
    quote = await live_quote(QuoteTools(live=live, tickertape=True, live_fails=live), "TCS", NOW)
    assert (quote.price, quote.stamp, quote.source) == (1503.0, "2026-12-30 11:27:00", "Tickertape")


@pytest.mark.parametrize(
    ("stamp", "why"),
    [
        ("2026-12-30 11:19:31", "10 min old"),  # older than five minutes in market hours
        ("2026-12-29 15:29:59", "from 29 Dec, not today"),  # yesterday's last trade
        ("2026-12-30 11:45:00", "ahead of the clock"),
    ],
)
async def test_a_stale_nse_quote_falls_back_to_tickertape(stamp: str, why: str) -> None:
    quote = await live_quote(QuoteTools(live=True, tickertape=True, nse_stamp=stamp), "TCS", NOW)
    assert quote.source == "Tickertape"
    with pytest.raises(ToolError, match=why):
        await live_quote(QuoteTools(live=True, tickertape=False, nse_stamp=stamp), "TCS", NOW)


async def test_with_both_quotes_stale_there_is_no_price() -> None:
    tools = QuoteTools(
        live=True,
        tickertape=True,
        nse_stamp="2026-12-29 15:29:59",
        tickertape_at="2026-12-29T09:59:59.000Z",
    )
    with pytest.raises(ToolError, match=r"NSE: .*; Tickertape: .*not today"):
        await live_quote(tools, "TCS", NOW)


async def test_after_the_close_the_last_trade_is_used_and_labelled() -> None:
    evening = NOW.replace(hour=19)
    tools = QuoteTools(live=True, tickertape=False, nse_stamp="2026-12-30 15:29:59")
    quote = await live_quote(tools, "TCS", evening)
    assert not quote.market_open
    assert quote.fields(evening)["market_closed"] is True
    old = QuoteTools(live=True, tickertape=False, nse_stamp="2026-12-20 15:29:59")
    with pytest.raises(ToolError, match="from 20 Dec"):
        await live_quote(old, "TCS", evening)


async def test_a_closed_market_gives_no_live_buy_status() -> None:
    evening = NOW.replace(hour=19)
    tools = FakeTools()
    result = await run_agent2(stock(), catalyst(), tools, settings(), evening, Log())
    assert result.levels is not None
    assert (result.buy_status, result.market_closed) == ("Market closed", True)
    assert result.price_source == "NSE"


async def test_sources_that_disagree_by_over_1_percent_are_noted() -> None:
    near = QuoteTools(live=True, tickertape=True, tickertape_price=1505.0)
    assert await cross_check(near, "TCS", await live_quote(near, "TCS", NOW), NOW) is None
    far = QuoteTools(live=True, tickertape=True, tickertape_price=1530.0)
    note = await cross_check(far, "TCS", await live_quote(far, "TCS", NOW), NOW)
    assert note == "Tickertape shows ₹1,530.00, 2.0% above"


async def test_a_failed_re_price_says_so() -> None:
    result = await row(FakeTools())
    down = await refresh_status(result, FakeTools(down=("live", "tickertape")), NOW, TODAY)
    assert down.price == result.price
    assert down.price_note is not None
    assert down.price_note.startswith("re-price failed at 11:30")


async def test_no_price_server_is_an_error() -> None:
    with pytest.raises(ToolError, match="neither"):
        await live_quote(QuoteTools(live=False, tickertape=False), "TCS", NOW)


# ----------------------------------------------------------------------------- Tickertape history


async def test_tickertape_closes_stand_in_for_nse_history() -> None:
    tools = FakeTools(down=("history",), ratios={**RATIOS, "indpe": 20.0})
    rows = [*history(), {**history()[-1], "date": TODAY.isoformat(), "close": 999.0}]
    tools.rows = rows
    bars = await daily_bars(tools, "INFY", NOW)
    assert bars.index[-1].date() < TODAY  # today's unfinished session is left out
    assert (bars["open"] == bars["close"]).all()
    assert (bars["high"] == bars["low"]).all()
    result = await row(tools)
    assert result.technicals is not None
    assert result.technicals.summary.endswith("(from Tickertape daily closes)")
    assert (result.sector_pe, result.sector_index) == (20.0, "Tickertape sector average")
    assert result.view.verdict == "Good"
    assert result.levels is not None
    chart = [a for tool, a in tools.calls if tool == "in_stock_chart_read"]
    assert chart[0] == {"type": "historical", "historical": {"sids": ["INFY"], "duration": "1y"}}
    used = {tool for tool, _ in tools.calls}
    assert not used & {"get_stock_history", "get_corporate_actions", "get_index_valuation"}


async def test_nse_history_is_preferred_when_connected() -> None:
    tools = FakeTools(ratios={**RATIOS, "indpe": 99.0})
    result = await row(tools)
    assert (result.sector_pe, result.sector_index) == (20.0, "Nifty IT")
    assert "in_stock_chart_read" not in {tool for tool, _ in tools.calls}
    assert result.technicals is not None
    assert "Tickertape" not in result.technicals.summary


async def test_tickertape_closes_before_its_latest_200_are_asked_for_by_range() -> None:
    rows = history(sessions=300)
    tools = FakeTools(rows, down=("history",))

    async def capped(server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        if tool != "in_stock_chart_read":
            return await FakeTools.call(tools, server, tool, arguments)
        tools.calls.append((tool, arguments))
        asked = arguments["historical"]
        if "start" in asked:
            start, end = (datetime.fromtimestamp(asked[k] / 1000, UTC) for k in ("start", "end"))
            chosen = [
                r for r in rows if start.date() <= date.fromisoformat(r["date"]) <= end.date()
            ]
            hourly = [f"{chosen[0]['date']}T05:00:00.000Z,1.0,1"]  # an hourly point, not a close
        else:
            chosen, hourly = rows[-200:], []
        lines = [f"{r['date']}T00:00:00.000Z,{r['close']},{r['volume']}" for r in chosen]
        return [{"sid": "INFY", "points": "\n".join(["ts,lp,v", *lines, *hourly])}]

    tools.call = capped  # type: ignore[method-assign]
    bars = await daily_bars(tools, "INFY", NOW)
    charts = [a["historical"] for tool, a in tools.calls if tool == "in_stock_chart_read"]
    assert len(charts) == 2
    assert "duration" in charts[0]
    assert {"start", "end"} <= charts[1].keys()
    assert len(bars) > 200
    assert bars.index.is_unique
    assert bars["close"].min() > 1.0  # the hourly point was left out
    technicals = read_technicals(bars, None)
    assert "SMA_200" in technicals.values


async def test_malformed_tickertape_history_is_refused() -> None:
    tools = FakeTools(down=("history",))

    async def broken(server: Server, tool: str, arguments: dict[str, Any]) -> Any:
        if tool == "in_stock_chart_read":
            return [{"sid": "INFY", "points": "when,price\n2026-12-29,abc"}]
        return await FakeTools.call(tools, server, tool, arguments)

    tools.call = broken  # type: ignore[method-assign]
    with pytest.raises(ToolError, match="malformed"):
        await daily_bars(tools, "INFY", NOW)

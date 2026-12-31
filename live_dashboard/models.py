"""Data passed between the scan's steps. Everything is plain JSON when it leaves a step."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any, Literal

from pydantic import AwareDatetime, Field

from finlab_quant.schemas import Finite, SignalStrength, SignedUnit, StrictModel

Kind = Literal["COMPANY", "BANK", "NBFC", "OTHER_FINANCIAL"]
Signal = Literal["Positive", "Negative"]
Verdict = Literal["Good", "Mixed", "Weak", "Incomplete"]
Trend = Literal["Bullish", "Neutral", "Bearish"]
Quality = Literal["good", "neutral", "bad"]
BuyStatus = Literal[
    "In buy zone",
    "Wait for pullback",
    "Below buy zone",
    "Setup failed",
    "No buy setup",
    "Data incomplete",
    "Expired",
    "Market closed",  # levels are set, but a closed market's last trade says nothing live
]
QuoteSource = Literal["NSE", "Tickertape"]
EventKind = Literal["run", "graph", "feed", "agent1", "handoff", "mcp", "agent2", "result", "trade"]
Level = Literal["info", "warning", "error", "success"]

# emit(kind, message, data=None, level="info"): one line in the live log.
Emit = Callable[..., None]


class ScanError(RuntimeError):
    """A problem that stops the scan. The text is shown to the user, so it holds no secrets."""


class TrackedStock(StrictModel):
    """One company from the graph."""

    symbol: str
    name: str
    sector: str | None = None
    kind: Kind = "COMPANY"
    peers: tuple[str, ...] = ()  # same sector, same scanned index


class SourceRef(StrictModel):
    # "NSE filing", "SEBI", "RBI", "PIB" or "Sample data" for official sources; a paper's or
    # Tickertape's name for news. ``official`` says which.
    publisher: str
    official: bool = True
    title: str
    subject: str = ""
    url: str | None = None
    published_at: AwareDatetime


class Catalyst(StrictModel):
    """What Agent 1 hands to Agent 2: only material news from the last 24 hours."""

    symbol: str
    signal: Signal
    score: SignedUnit
    summary: str
    key_points: tuple[str, ...] = ()
    sources: tuple[SourceRef, ...] = Field(min_length=1)


class Fundamentals(StrictModel):
    """Percentages are percent, not fractions. None means the source did not provide it."""

    pe: Finite | None = None
    roce: Finite | None = None
    debt_to_equity: Finite | None = None
    roe: Finite | None = None
    promoter_pledge: Finite | None = None
    gnpa: Finite | None = None
    nim: Finite | None = None
    sector_pe: Finite | None = None  # Tickertape's sector average, used without NSE history
    source: str | None = None


class Check(StrictModel):
    """One judged metric, e.g. ("P/E", "good", "P/E 22.0 is below its sector's 25.0")."""

    metric: str
    quality: Quality
    text: str


class FundamentalView(StrictModel):
    verdict: Verdict
    checks: tuple[Check, ...] = ()
    missing: tuple[str, ...] = ()


class Technicals(StrictModel):
    trend: Trend
    score: SignedUnit
    summary: str
    atr: float = Field(gt=0, allow_inf_nan=False)
    last_close: float = Field(gt=0, allow_inf_nan=False)
    last_session: str
    values: dict[str, Finite] = Field(default_factory=dict)
    strength: SignalStrength | None = None  # None in results saved by an older version


class TradeLevels(StrictModel):
    buy_low: float
    buy_high: float
    target: float
    stop: float
    quantity: int = Field(default=0, ge=0)  # from the risk settings, for paper P&L


CheckResult = Literal["Passed", "Failed", "Not checked"]


class SetupCheck(StrictModel):
    """One of the conditions a buy setup needs, and how this stock fared on it."""

    name: str
    result: CheckResult
    detail: str


class ScanRow(StrictModel):
    symbol: str
    name: str
    sector: str | None
    kind: Kind
    catalyst: Catalyst
    price: float | None = None
    price_time: str | None = None  # the trade's own time, IST without an offset
    price_source: QuoteSource | None = None
    price_age_seconds: int | None = Field(default=None, ge=0)  # when it was fetched
    market_closed: bool = False  # the price is the last trade of a session that is over
    price_note: str | None = None  # a disagreement between sources, or a failed re-price
    buy_status: BuyStatus = "Data incomplete"
    levels: TradeLevels | None = None
    fundamentals: Fundamentals = Fundamentals()
    sector_pe: float | None = None
    sector_index: str | None = None
    technicals: Technicals | None = None
    view: FundamentalView = FundamentalView(verdict="Incomplete")
    why: str = ""
    peers: tuple[str, ...] = ()
    setup_checks: tuple[SetupCheck, ...] = ()  # empty in results saved by an older version


class StepTime(StrictModel):
    """How long one step of a scan took."""

    step: str
    ms: int = Field(ge=0)


class ScanResult(StrictModel):
    run_id: str
    mode: Literal["live", "mock"]
    index: str
    as_of: AwareDatetime
    finished_at: AwareDatetime
    reasoner: str
    stocks_scanned: int
    filings_in_window: int
    routine_dropped: int
    rows: tuple[ScanRow, ...]
    automatic: bool = False  # run by the live window rather than started by a person
    warnings: tuple[str, ...] = ()
    timings: tuple[StepTime, ...] = ()


class Event(StrictModel):
    seq: int
    time: AwareDatetime
    kind: EventKind
    level: Level
    message: str
    data: dict[str, Any] | None = None


TradeStatus = Literal[
    "Waiting",  # buy setup posted, price not yet in the buy zone
    "Open",  # entered at a live price inside the buy zone
    "Target hit",
    "Stop hit",
    "Closed at close",  # neither level reached: closed at the day's last price
    "Not entered",  # the day ended, or the stop was reached, before the price entered the zone
    "Exited",  # a person closed it, at the live price of that moment
    "Cancelled",  # a person dropped it before it was entered
    "Not tracked",  # the dashboard was not running, so entry and exit are unknown
]
ExitReason = Literal["target", "stop", "close", "person"]


class PaperTrade(StrictModel):
    """One buy setup followed as a paper trade on the day of its scan. No order is placed."""

    id: str  # "<scan_date>:<symbol>"
    mode: Literal["live", "mock"]
    symbol: str
    name: str
    sector: str | None
    kind: Kind
    signal_summary: str
    scan_run_id: str
    scan_date: date
    scanned_at: AwareDatetime
    levels: TradeLevels
    quantity: int = Field(ge=0)
    status: TradeStatus = "Waiting"
    entry_time: AwareDatetime | None = None
    entry_price: float | None = None
    exit_time: AwareDatetime | None = None
    exit_price: float | None = None
    exit_reason: ExitReason | None = None
    gross_pnl: float | None = None
    charges: float | None = None
    net_pnl: float | None = None
    last_seen: AwareDatetime | None = None  # newest live price applied
    last_price: float | None = None  # and that price
    # Live prices stopped for a while after entry, so a level may have been passed unseen.
    watch_gap: bool = False

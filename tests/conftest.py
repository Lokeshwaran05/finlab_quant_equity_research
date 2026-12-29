"""Shared harness: a complete engine on synthetic data, plus a scriptable fake Kite broker."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from kiteconnect.exceptions import KiteException
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import SecretStr

from finlab_quant.adapters import BacktestAdapter, BrokerAdapter, KiteLiveAdapter
from finlab_quant.approvals import ApproverRegistry, sign_decision
from finlab_quant.audit import AuditTrail
from finlab_quant.config import Settings
from finlab_quant.demo_data import synthetic_bars
from finlab_quant.feeds import StaticFeed
from finlab_quant.hitl_gateway import ApprovalGateway, TickWatcher
from finlab_quant.llm import ScreeningContext, StrategyContext
from finlab_quant.market_calendar import IST, MarketCalendar, now_ist
from finlab_quant.market_data import (
    HistoricalDataSource,
    KiteDataSource,
    KiteTickStream,
    Throttle,
)
from finlab_quant.orchestrator import StageController, Supervisor
from finlab_quant.risk import KillSwitch, RiskEngine
from finlab_quant.schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovedTicket,
    ExecutionBounds,
    ExecutionMode,
    RawDocument,
    RiskCheck,
    RiskReport,
    ScreenerOutput,
    StrategyVerdict,
    TradeProposal,
)
from finlab_quant.sectors import Universe
from finlab_quant.store import StateStore

AS_OF = datetime(2026, 12, 28, 11, 0, tzinfo=IST)  # a Monday session
APPROVER, KEY = "asha", SecretStr("approver-key-for-tests-0123456789")
AUDIT_KEY = SecretStr("audit-key-for-tests-0123456789abc")


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep a developer's real .env and credentials out of the tests."""
    monkeypatch.chdir(tmp_path)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    # The CLI installs a log handler on a stream that pytest closes when that test ends.
    monkeypatch.setattr(logging.getLogger(), "handlers", list(logging.getLogger().handlers))
    monkeypatch.setattr(BrokerAdapter, "reconcile_delays", (0.0, 0.0))
    monkeypatch.setattr(TickWatcher, "fill_poll_seconds", 0.0)
    monkeypatch.setattr(TickWatcher, "fill_timeout_seconds", 0.05)


@dataclass
class ScriptedReasoner:
    """Returns fixed answers and records exactly what an LLM would have been shown."""

    decision: str = "BUY"
    confidence: float = 0.8
    score: float = 0.6
    summary: str = "Solid quarter."
    rationale: str = "Catalyst and trend agree."
    name: str = "scripted"
    screened: list[ScreeningContext] = field(default_factory=list)
    synthesised: list[StrategyContext] = field(default_factory=list)

    async def screen(self, context: ScreeningContext) -> ScreenerOutput:
        self.screened.append(context)
        return ScreenerOutput(catalyst_score=self.score, summary=self.summary, key_points=[])

    async def synthesise(self, context: StrategyContext) -> StrategyVerdict:
        self.synthesised.append(context)
        return StrategyVerdict.model_validate(
            {
                "decision": self.decision,
                "confidence": self.confidence,
                "rationale": self.rationale,
            }
        )


def filing(title: str, body: str, *, hours_before: float = 5, source: str = "NSE") -> RawDocument:
    return RawDocument(
        source=source, title=title, body=body, published_at=AS_OF - timedelta(hours=hours_before)
    )


GOOD_NEWS = filing("Infosys Limited - Results", "Infosys revenue grew 9% and margins expanded.")


def rising_bars(start: float = 1_000.0) -> pd.DataFrame:
    return synthetic_bars(start, 0.0006, last_day=AS_OF.date(), seed=11)


def path(*prices: float, step: float = 1.0) -> list[tuple[datetime, float]]:
    """Ticks ``step`` seconds apart, starting just after the decision time."""
    return [(AS_OF + timedelta(seconds=1 + step * n), p) for n, p in enumerate(prices)]


@dataclass
class Engine:
    supervisor: Supervisor
    adapter: BacktestAdapter
    gateway: ApprovalGateway
    kill_switch: KillSwitch
    stages: StageController
    store: StateStore
    audit: AuditTrail
    risk: RiskEngine
    settings: Settings
    clock: Clock

    def orders(self) -> list[Any]:
        return self.store.all("SELECT * FROM orders")

    def events(self) -> list[str]:
        if not self.audit.path.exists():
            return []
        return [
            line.split('"event":"', 1)[1].split('"', 1)[0]
            for line in self.audit.path.read_text().splitlines()
        ]

    def sign(self, proposal: TradeProposal, action: str = "APPROVE") -> ApprovalDecision:
        return sign_decision(
            self.gateway.get(proposal.proposal_id),
            action,  # type: ignore[arg-type]
            approver_id=APPROVER,
            key=KEY,
            decided_at=self.clock(),
        )


class Clock:
    def __init__(self) -> None:
        self.offset = timedelta()

    def __call__(self) -> datetime:
        return now_ist() + self.offset


BuildEngine = Callable[..., Engine]


@pytest.fixture
def build(tmp_path: Path) -> BuildEngine:
    checkpointer = InMemorySaver()  # shared, so a second build() acts like a process restart

    def _build(
        *,
        reasoner: Any = None,
        documents: Sequence[RawDocument] = (GOOD_NEWS,),
        frames: dict[str, pd.DataFrame] | None = None,
        ticks: dict[str, list[tuple[datetime, float]]] | None = None,
        as_of: datetime = AS_OF,
        **overrides: Any,
    ) -> Engine:
        settings = Settings(_env_file=None, state_dir=tmp_path, **overrides)
        store, audit = StateStore(tmp_path / "s.db"), AuditTrail(tmp_path / "a.jsonl", AUDIT_KEY)
        kill_switch, stages = KillSwitch(store, audit), StageController(store, audit)
        approvers, clock = ApproverRegistry({APPROVER: KEY}), Clock()
        data = HistoricalDataSource(
            frames or {"NSE:INFY": rising_bars()}, as_of=as_of, interval="15minute", ticks=ticks
        )
        adapter = BacktestAdapter(
            data,
            settings=settings,
            store=store,
            approvers=approvers,
            kill_switch=kill_switch,
            audit=audit,
        )
        gateway = ApprovalGateway(store, approvers, audit, clock=clock)
        risk = RiskEngine(settings, MarketCalendar(), kill_switch)
        supervisor = Supervisor(
            mode="BACKTEST",
            settings=settings,
            universe=Universe.load(),
            feed=StaticFeed(documents),
            reasoner=reasoner or ScriptedReasoner(),
            adapter=adapter,
            risk=risk,
            gateway=gateway,
            stages=stages,
            audit=audit,
            checkpointer=checkpointer,
            clock=clock,
        )
        return Engine(
            supervisor, adapter, gateway, kill_switch, stages, store, audit, risk, settings, clock
        )

    return _build


# --------------------------------------------------------------------------- hand-made tickets


def make_request(
    *,
    mode: ExecutionMode = "BACKTEST",
    decision: str = "BUY",
    ticker: str = "NSE:INFY",
    market_time: datetime = AS_OF,
    quantity: int = 10,
) -> ApprovalRequest:
    """Zone 99-101; stop 95 and target 113 for a BUY, mirrored for a SELL."""
    stop, target = (95.0, 113.0) if decision == "BUY" else (105.0, 87.0)
    proposal = TradeProposal.model_validate(
        {
            "proposal_id": str(uuid.uuid4()),
            "company_name": "Infosys Limited",
            "ticker": ticker,
            "sector": "NIFTY_IT",
            "fundamental_summary": "x",
            "indicators_applied": ["RSI"],
            "indicator_values": {"RSI_14": 60.0},
            "algo_strategy": "TEST",
            "decision": decision,
            "entry_price_range": (99.0, 101.0),
            "stop_loss": stop,
            "target_price": target,
            "suggested_qty": quantity,
            "confidence_score": 0.7,
            "risk_checks_passed": True,
            "approval_status": "PENDING_HUMAN_APPROVAL",
            "execution_mode": mode,
        }
    )
    created = now_ist()
    return ApprovalRequest(
        proposal=proposal,
        rationale="because",
        bounds=ExecutionBounds(
            entry_zone=(99.0, 101.0), stop_loss=stop, target_price=target, quantity=quantity
        ),
        risk_report=RiskReport(
            checks=(RiskCheck(name="X", passed=True, detail=""),),
            passed=True,
            kill_switch_tripped=False,
            evaluated_at=market_time,
        ),
        signals={"RSI": 0.5},
        security_flags=(),
        market_time=market_time,
        created_at=created,
        expires_at=created + timedelta(minutes=15),
    )


def make_ticket(request: ApprovalRequest | None = None, **kwargs: Any) -> ApprovedTicket:
    request = request or make_request(**kwargs)
    decision = sign_decision(
        request, "APPROVE", approver_id=APPROVER, key=KEY, decided_at=now_ist()
    )
    return ApprovedTicket(request=request, decision=decision)


# --------------------------------------------------------------------------- fake Kite


class FakeKite:
    """Order book with injectable faults. Mirrors the KiteConnect methods the adapter calls."""

    def __init__(self) -> None:
        self.book: list[dict[str, Any]] = []
        self.placed: list[dict[str, Any]] = []
        self.modified: list[dict[str, Any]] = []
        self.price = 100.0
        self.m2m = 0.0
        self.entry_fill: int | None = None  # None fills the full quantity
        # Faults, consumed in order: ("drop" | "lost_reply", exc), or a KiteException.
        self.faults: list[Any] = []
        self.refuse: dict[str, KiteException] = {}  # by order_type
        self.market_exit_fills = True

    def place_order(self, **params: Any) -> str:
        fault = self.faults.pop(0) if self.faults else None
        if isinstance(fault, KiteException):
            raise fault
        if fault is not None and fault[0] == "drop":
            raise fault[1]
        if params["order_type"] in self.refuse:
            raise self.refuse[params["order_type"]]
        self.placed.append(params)
        order = {
            "order_id": f"K{len(self.book) + 1}",
            "tag": params["tag"],
            "quantity": params["quantity"],
            "status": "TRIGGER PENDING",
            "filled_quantity": 0,
            "average_price": 0.0,
        }
        if params["order_type"] != "SL-M":
            wanted = params["quantity"]
            filled = wanted if self.entry_fill is None else min(wanted, self.entry_fill)
            order |= {
                "status": "COMPLETE" if filled == wanted else "CANCELLED",
                "filled_quantity": filled,
                "average_price": self.price if filled else 0.0,
            }
        self.book.append(order)
        if fault is not None:  # "lost_reply": the exchange has it, but we never hear back
            raise fault[1]
        return str(order["order_id"])

    def modify_order(self, **params: Any) -> str:
        self.modified.append(params)
        if self.market_exit_fills:
            self.fill(params["order_id"])
        return str(params["order_id"])

    def fill(self, order_id: str) -> None:
        order = self._get(order_id)
        order |= {
            "status": "COMPLETE",
            "filled_quantity": order["quantity"],
            "average_price": self.price,
        }

    def _get(self, order_id: str) -> dict[str, Any]:
        return next(o for o in self.book if o["order_id"] == order_id)

    def orders(self) -> list[dict[str, Any]]:
        return [dict(order) for order in self.book]

    def order_history(self, order_id: str) -> list[dict[str, Any]]:
        return [dict(self._get(order_id))]

    def positions(self) -> dict[str, Any]:
        return {"net": [{"m2m": self.m2m}], "day": []}

    def instruments(self, exchange: str) -> list[dict[str, Any]]:
        return [{"tradingsymbol": "INFY", "instrument_token": 408065, "tick_size": 0.05}]

    def historical_data(self, *_: Any) -> list[dict[str, Any]]:
        frame = rising_bars()  # includes the bar that opened at AS_OF
        return [{"date": moment, **row} for moment, row in frame.to_dict("index").items()]

    def ltp(self, ticker: str) -> dict[str, Any]:
        return {ticker: {"last_price": self.price}}


class FakeTicker:
    """Stands in for KiteTicker; tests call its callbacks as the socket thread would."""

    MODE_FULL = "full"

    def __init__(self) -> None:
        self.on_connect: Any = None
        self.on_ticks: Any = None
        self.on_order_update: Any = None
        self.on_noreconnect: Any = None
        self.subscribed: list[int] = []
        self.connected = False

    def connect(self, threaded: bool = False) -> None:
        self.connected = True
        self.on_connect(self, None)

    def is_connected(self) -> bool:
        return self.connected

    def subscribe(self, tokens: list[int]) -> None:
        self.subscribed += tokens

    def unsubscribe(self, tokens: list[int]) -> None:
        self.subscribed = [t for t in self.subscribed if t not in tokens]

    def set_mode(self, mode: str, tokens: list[int]) -> None:
        assert mode == "full"

    def push(self, price: float, moment: datetime) -> None:
        naive_local = moment.astimezone().replace(tzinfo=None)  # as KiteTicker delivers it
        self.on_ticks(
            self,
            [{"instrument_token": 408065, "last_price": price, "exchange_timestamp": naive_local}],
        )


@dataclass
class LiveDesk:
    kite: FakeKite
    ticker: FakeTicker
    adapter: KiteLiveAdapter
    watcher: TickWatcher
    kill_switch: KillSwitch
    store: StateStore
    now: list[datetime]


@pytest.fixture
def live(tmp_path: Path) -> LiveDesk:
    settings = Settings(_env_file=None, state_dir=tmp_path)
    store, audit = StateStore(tmp_path / "s.db"), AuditTrail(tmp_path / "a.jsonl", AUDIT_KEY)
    kill_switch, kite, ticker, now = KillSwitch(store, audit), FakeKite(), FakeTicker(), [AS_OF]
    stream = KiteTickStream(lambda: ticker, call_in_ws_thread=lambda f, *a: f(*a))
    data = KiteDataSource(kite, stream, interval="15minute", lookback_days=30, clock=lambda: now[0])
    adapter = KiteLiveAdapter(
        kite,
        data,
        store=store,
        approvers=ApproverRegistry({APPROVER: KEY}),
        kill_switch=kill_switch,
        audit=audit,
    )
    adapter.poll_seconds = 0.0
    adapter._order_limit = adapter._query_limit = data._quote_limit = Throttle(1_000)
    watcher = TickWatcher(
        adapter, RiskEngine(settings, MarketCalendar(), kill_switch), audit, settings
    )
    return LiveDesk(kite, ticker, adapter, watcher, kill_switch, store, now)

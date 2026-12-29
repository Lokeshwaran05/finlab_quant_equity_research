"""Wires settings into a running ``Supervisor`` for one execution mode."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from kiteconnect import KiteConnect
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from .adapters import BacktestAdapter, BrokerAdapter, KiteLiveAdapter, PaperAdapter
from .approvals import ApproverRegistry
from .audit import AuditTrail
from .config import Settings
from .feeds import CompositeFeed, DocumentFeed, JsonlFeed, RssFeed
from .hitl_gateway import ApprovalGateway, Notifier, SlackNotifier, WebhookNotifier
from .kite_ticker import VerifiedKiteTicker
from .llm import build_reasoner
from .market_calendar import MarketCalendar
from .market_context import build_market_context
from .market_data import HistoricalDataSource, KiteDataSource, KiteTickStream
from .orchestrator import StageController, Supervisor
from .risk import KillSwitch, RiskEngine
from .schemas import ExecutionMode
from .sectors import Universe
from .store import StateStore


class ConfigurationError(RuntimeError):
    """A required setting is missing."""


@dataclass(frozen=True, slots=True)
class Core:
    """State shared by every command, including those that need no broker or LLM."""

    settings: Settings
    store: StateStore
    audit: AuditTrail
    approvers: ApproverRegistry
    kill_switch: KillSwitch
    stages: StageController
    gateway: ApprovalGateway


def open_core(settings: Settings) -> Core:
    if settings.audit_hmac_key is None:
        raise ConfigurationError("AUDIT_HMAC_KEY is not set; run `finlab-quant init-env`")
    if not settings.hitl_approver_keys:
        raise ConfigurationError("HITL_APPROVER_KEYS is not set; run `finlab-quant init-env`")
    audit = AuditTrail(settings.state_dir / "audit.jsonl", settings.audit_hmac_key)
    store = StateStore(settings.state_dir / "state.db")
    approvers = ApproverRegistry(settings.hitl_approver_keys)
    notifiers: list[Notifier] = []
    if settings.hitl_notify_url:
        notifiers.append(WebhookNotifier(settings.hitl_notify_url))
    if settings.slack_webhook_url:
        notifiers.append(SlackNotifier(settings.slack_webhook_url.get_secret_value()))
    return Core(
        settings=settings,
        store=store,
        audit=audit,
        approvers=approvers,
        kill_switch=KillSwitch(store, audit),
        stages=StageController(store, audit),
        gateway=ApprovalGateway(store, approvers, audit, notifiers=notifiers),
    )


@asynccontextmanager
async def open_supervisor(
    core: Core, mode: ExecutionMode, *, as_of: datetime | None = None
) -> AsyncIterator[Supervisor]:
    settings = core.settings
    core.stages.require(mode)
    universe = Universe.load(settings.universe_file)
    shared: dict[str, Any] = {
        "store": core.store,
        "approvers": core.approvers,
        "kill_switch": core.kill_switch,
        "audit": core.audit,
    }
    archive = JsonlFeed(settings.data_dir / "documents.jsonl")
    feed: DocumentFeed
    adapter: BrokerAdapter
    if mode == "BACKTEST":
        if as_of is None:
            raise ConfigurationError("BACKTEST needs --as-of")
        history = HistoricalDataSource.from_directory(
            settings.data_dir,
            [company.ticker for company in universe.all()],
            as_of=as_of,
            interval=settings.bar_interval,
        )
        adapter = BacktestAdapter(history, settings=settings, **shared)
        feed = archive  # live feeds would bring in documents published after ``as_of``
    else:
        kite, data = _connect_kite(settings)
        adapter = (
            PaperAdapter(data, settings=settings, **shared)
            if mode == "PAPER"
            else KiteLiveAdapter(kite, data, **shared)
        )
        feed = CompositeFeed([RssFeed(settings.feed_urls), archive])
    calendar = MarketCalendar(open_time=settings.market_open, close_time=settings.market_close)
    checkpoints = str(settings.state_dir / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(checkpoints) as checkpointer:
        yield Supervisor(
            mode=mode,
            settings=settings,
            universe=universe,
            feed=feed,
            reasoner=build_reasoner(settings),
            adapter=adapter,
            risk=RiskEngine(settings, calendar, core.kill_switch),
            gateway=core.gateway,
            stages=core.stages,
            audit=core.audit,
            checkpointer=checkpointer,
            market=build_market_context(settings),
        )


def _connect_kite(settings: Settings) -> tuple[Any, KiteDataSource]:
    if settings.kite_api_key is None or settings.kite_access_token is None:
        raise ConfigurationError(
            "KITE_API_KEY and KITE_ACCESS_TOKEN are required; run `finlab-quant kite-login`"
        )
    key = settings.kite_api_key.get_secret_value()
    token = settings.kite_access_token.get_secret_value()
    # Never pass debug=True to either client: it logs the Authorization header.
    kite = KiteConnect(api_key=key, access_token=token)
    stream = KiteTickStream(lambda: VerifiedKiteTicker(key, token))
    data = KiteDataSource(
        kite, stream, interval=settings.bar_interval, lookback_days=settings.bar_lookback_days
    )
    return kite, data

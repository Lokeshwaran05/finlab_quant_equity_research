"""Supervisor: two LangGraph workflows joined by a mandatory human gate.

* The **analysis graph** runs once per cycle and ends with proposals. It has no broker edge.
* The **ticket graph** runs once per actionable proposal. It stops at ``interrupt()`` and only
  a verified, signed decision can resume it. One thread per proposal means that approving one
  stock never waits for a decision on another.

Checkpoints hold plain JSON only, so resuming never deserialises Python objects.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .adapters import BrokerAdapter
from .agents import (
    FundamentalIntelligenceAgent,
    StrategyCoordinator,
    TechnicalIndicatorAgent,
    build_masker,
)
from .approvals import ApprovalError
from .audit import AuditTrail
from .config import Settings, assert_human_approval_lock
from .feeds import DocumentFeed
from .hitl_gateway import ApprovalGateway, TickWatcher
from .llm import Reasoner
from .market_calendar import now_ist
from .market_context import MarketContextError, MarketContextSource
from .risk import RiskEngine
from .schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    ApprovedTicket,
    Company,
    CompanyScreening,
    ExecutionMode,
    ExecutionReport,
    InstrumentSnapshot,
    MarketContext,
    RiskReport,
    TechnicalReport,
    TradeProposal,
    TradeThesis,
    from_plain,
    to_plain,
)
from .sectors import SECTOR_PROFILES, Universe
from .store import StateStore

log = logging.getLogger(__name__)
Json = dict[str, Any]
# Tickets that ended this way say nothing about whether the stage works.
INCOMPLETE_OUTCOMES = {"PRE_TRADE_CHECK_FAILED", "ENTRY_STATE_UNKNOWN", "UNPROTECTED_POSITION"}
STAGES: tuple[ExecutionMode, ...] = ("BACKTEST", "PAPER", "LIVE_HITL")


class StageLockedError(PermissionError):
    """The requested mode has not been unlocked yet."""


class StageController:
    """BACKTEST -> PAPER -> LIVE_HITL, one step at a time, each unlocked by a human."""

    def __init__(self, store: StateStore, audit: AuditTrail) -> None:
        self._store = store
        self._audit = audit
        store.run("INSERT OR IGNORE INTO stages (mode, unlocked_by) VALUES ('BACKTEST', 'default')")

    def is_unlocked(self, mode: ExecutionMode) -> bool:
        return self._store.one("SELECT 1 FROM stages WHERE mode = ?", mode) is not None

    def require(self, mode: ExecutionMode) -> None:
        if not self.is_unlocked(mode):
            raise StageLockedError(f"{mode} is locked; run `finlab-quant stage promote`")

    def record_completed(self, mode: ExecutionMode) -> None:
        self._store.run(
            "UPDATE stages SET completed_tickets = completed_tickets + 1 WHERE mode = ?", mode
        )

    def current(self) -> ExecutionMode:
        return next(mode for mode in reversed(STAGES) if self.is_unlocked(mode))

    def promote(self, approver_id: str) -> ExecutionMode:
        """Unlock the next stage. Callers must have authenticated ``approver_id`` first."""
        current = self.current()
        if current == STAGES[-1]:
            raise StageLockedError("LIVE_HITL is already unlocked")
        row = self._store.one("SELECT completed_tickets FROM stages WHERE mode = ?", current)
        if row is None or row["completed_tickets"] < 1:
            raise StageLockedError(f"complete at least one human-approved {current} ticket first")
        target = STAGES[STAGES.index(current) + 1]
        self._store.run("INSERT INTO stages (mode, unlocked_by) VALUES (?, ?)", target, approver_id)
        self._audit.append("STAGE_PROMOTED", target, {"approver_id": approver_id, "from": current})
        return target


class AnalysisState(TypedDict, total=False):
    cycle_id: str
    tickers: list[str]
    halted: str | None
    screenings: dict[str, Json]
    technicals: dict[str, Json]
    technical_errors: dict[str, str]
    market: Json | None
    theses: dict[str, Json]
    proposals: list[Json]
    requests: list[Json]


class TicketState(TypedDict, total=False):
    request: Json
    decision: Json
    approved: bool
    report: Json


class Supervisor:
    """Owns the workflow, the execution mode and the approval lock."""

    def __init__(
        self,
        *,
        mode: ExecutionMode,
        settings: Settings,
        universe: Universe,
        feed: DocumentFeed,
        reasoner: Reasoner,
        adapter: BrokerAdapter,
        risk: RiskEngine,
        gateway: ApprovalGateway,
        stages: StageController,
        audit: AuditTrail,
        checkpointer: BaseCheckpointSaver[Any],
        clock: Callable[[], datetime] = now_ist,
        market: MarketContextSource | None = None,
    ) -> None:
        assert_human_approval_lock()
        stages.require(mode)
        if adapter.mode != mode:
            raise ValueError(f"adapter is for {adapter.mode}, not {mode}")
        self.mode: ExecutionMode = mode
        self.gateway = gateway
        self._settings = settings
        self._universe = universe
        self._adapter = adapter
        self._risk = risk
        self._stages = stages
        self._audit = audit
        self._clock = clock
        self._market = market
        self._masker = build_masker(mode, universe.all())
        self._fundamentals = FundamentalIntelligenceAgent(feed, reasoner, audit, settings)
        self._technicals = TechnicalIndicatorAgent(adapter.data, audit)
        self._strategy = StrategyCoordinator(reasoner, audit, settings)
        self._watcher = TickWatcher(adapter, risk, audit, settings)
        self._analysis = self._build_analysis_graph().compile(checkpointer=checkpointer)
        self._tickets = self._build_ticket_graph().compile(checkpointer=checkpointer)

    # ------------------------------------------------------------- public API

    async def run_cycle(self, tickers: Sequence[str]) -> list[TradeProposal]:
        """Analyse ``tickers`` and park every actionable proposal at the human gate."""
        assert_human_approval_lock()
        unique = list(dict.fromkeys(tickers))
        for ticker in unique:
            self._universe.get(ticker)  # fail on an unknown ticker before spending anything
        cycle_id = str(uuid.uuid4())
        final = await self._analysis.ainvoke(
            {"cycle_id": cycle_id, "tickers": unique}, _thread(f"cycle:{cycle_id}")
        )
        for raw in final["requests"]:
            request = from_plain(ApprovalRequest, raw)
            await self._tickets.ainvoke({"request": raw}, _thread(request.proposal.proposal_id))
        return [from_plain(TradeProposal, raw) for raw in final["proposals"]]

    async def decide(self, decision: ApprovalDecision) -> ExecutionReport | None:
        """Record a signed decision, then carry it out. Returns None for a rejection."""
        self._check_mode(decision.proposal_id)
        self.gateway.record(decision)
        return await self.resume(decision)

    async def resume(self, decision: ApprovalDecision) -> ExecutionReport | None:
        """Continue a ticket whose decision the gateway has already recorded."""
        with self.gateway.exclusive(decision.proposal_id):
            return await self._resume(decision)

    async def _resume(self, decision: ApprovalDecision) -> ExecutionReport | None:
        final = await self._tickets.ainvoke(
            Command(resume=to_plain(decision)), _thread(decision.proposal_id)
        )
        if "__interrupt__" in final:
            raise ApprovalError("the decision was not accepted; the ticket is still waiting")
        return from_plain(ExecutionReport, final["report"]) if final.get("report") else None

    async def recover(self, proposal_id: str) -> ExecutionReport | None:
        """Pick up a decided ticket after a crash, from its last checkpoint."""
        self._check_mode(proposal_id)
        decision = self.gateway.decision(proposal_id)
        if decision is None:
            raise ApprovalError("this proposal has no human decision to act on")
        thread = _thread(proposal_id)
        with self.gateway.exclusive(proposal_id):
            snapshot = await self._tickets.aget_state(thread)
            if snapshot.next and not snapshot.interrupts:
                await self._tickets.ainvoke(None, thread)
                snapshot = await self._tickets.aget_state(thread)
            if snapshot.interrupts:
                return await self._resume(decision)
            return self.gateway.report(proposal_id)

    def _check_mode(self, proposal_id: str) -> None:
        mode = self.gateway.get(proposal_id).proposal.execution_mode
        if mode != self.mode:
            raise ApprovalError(f"proposal is for {mode}, but this engine is running {self.mode}")

    # ------------------------------------------------------------- analysis graph

    def _build_analysis_graph(self) -> StateGraph[AnalysisState]:
        analysts = ["fundamental_intelligence", "technical_indicators", "market_context"]
        graph = StateGraph(AnalysisState)
        graph.add_node("admission", self._admission)
        graph.add_node("fundamental_intelligence", self._run_fundamentals)
        graph.add_node("technical_indicators", self._run_technicals)
        graph.add_node("market_context", self._run_market_context)
        graph.add_node("strategy", self._run_strategy)
        graph.add_node("risk_gatekeeper", self._run_risk)
        graph.add_node("halted", self._emit_halted)
        graph.add_edge(START, "admission")
        graph.add_conditional_edges(
            "admission",
            lambda state: "halted" if state["halted"] else analysts,
            ["halted", *analysts],
        )
        graph.add_edge(analysts, "strategy")
        graph.add_edge("strategy", "risk_gatekeeper")
        graph.add_edge("risk_gatekeeper", END)
        graph.add_edge("halted", END)
        return graph

    async def _admission(self, state: AnalysisState) -> AnalysisState:
        """Check the kill switch before spending any LLM calls."""
        self._risk.check_drawdown(await self._adapter.day_pnl())
        self._audit.append(
            "CYCLE_STARTED",
            state["cycle_id"],
            {
                "mode": self.mode,
                "tickers": state["tickers"],
                "market_time": self._adapter.data.now().isoformat(),
            },
        )
        return {"halted": self._risk.kill_switch.reason}

    async def _emit_halted(self, state: AnalysisState) -> AnalysisState:
        reason = f"Halted by the global kill switch: {state['halted']}"
        proposals = [
            self._empty_proposal(self._universe.get(t), reason, "HALTED_BY_CIRCUIT_BREAKER")
            for t in state["tickers"]
        ]
        return self._publish(state["cycle_id"], proposals, [])

    async def _run_fundamentals(self, state: AnalysisState) -> AnalysisState:
        companies = [self._universe.get(t) for t in state["tickers"]]
        results = await self._fundamentals.run(companies, self._adapter.data.now(), self._masker)
        return {"screenings": {t: to_plain(s) for t, s in results.items()}}

    async def _run_technicals(self, state: AnalysisState) -> AnalysisState:
        tickers = state["tickers"]
        results = await asyncio.gather(
            *(self._technicals.run(self._universe.get(t)) for t in tickers), return_exceptions=True
        )
        computed: dict[str, Json] = {}
        errors: dict[str, str] = {}
        for ticker, result in zip(tickers, results, strict=True):
            if isinstance(result, BaseException):
                errors[ticker] = f"{type(result).__name__}: {result}"
                self._audit.append("TECHNICALS_FAILED", ticker, {"error": errors[ticker]})
            else:
                report, snapshot = result
                computed[ticker] = {"report": to_plain(report), "snapshot": to_plain(snapshot)}
        return {"technicals": computed, "technical_errors": errors}

    async def _run_market_context(self, state: AnalysisState) -> AnalysisState:
        """Optional backdrop. A failure is recorded and analysis continues without it."""
        if self._market is None:
            return {"market": None}
        sectors = {self._universe.get(t).sector for t in state["tickers"]}
        try:
            context = await self._market.fetch(sectors, self._adapter.data.now())
        except Exception as exc:
            reason = str(exc) if isinstance(exc, MarketContextError) else type(exc).__name__
            log.warning("market context unavailable: %s", reason)
            self._audit.append("MARKET_CONTEXT_FAILED", state["cycle_id"], {"error": reason})
            return {"market": None}
        self._audit.append("MARKET_CONTEXT", state["cycle_id"], to_plain(context))
        return {"market": to_plain(context)}

    async def _run_strategy(self, state: AnalysisState) -> AnalysisState:
        theses = await self._strategy.run(
            {t: self._universe.get(t) for t in state["tickers"]},
            {t: from_plain(CompanyScreening, s) for t, s in state["screenings"].items()},
            _parse_technicals(state),
            self._masker,
            _parse_market(state),
        )
        return {"theses": {t: to_plain(thesis) for t, thesis in theses.items()}}

    async def _run_risk(self, state: AnalysisState) -> AnalysisState:
        day_pnl = await self._adapter.day_pnl()
        exposure = await self._exposure()
        technicals, market = _parse_technicals(state), _parse_market(state)
        proposals: list[TradeProposal] = []
        requests: list[ApprovalRequest] = []
        for ticker in state["tickers"]:
            company = self._universe.get(ticker)
            screening = from_plain(CompanyScreening, state["screenings"][ticker])
            if ticker not in technicals:
                error = state["technical_errors"][ticker]
                proposals.append(self._empty_proposal(company, f"No analysis: {error}", "REJECTED"))
                continue
            report, snapshot = technicals[ticker]
            thesis = from_plain(TradeThesis, state["theses"][ticker])
            risk = self._risk.evaluate(
                mode=self.mode,
                decision=thesis.decision,
                bounds=thesis.bounds,
                snapshot=snapshot,
                day_pnl=day_pnl,
                moment=self._adapter.data.now(),
                exposure=exposure,
            )
            self._audit.append("RISK_CHECKS", ticker, to_plain(risk))
            proposal = self._proposal(company, screening, report, thesis, risk)
            proposals.append(proposal)
            if proposal.approval_status == "PENDING_HUMAN_APPROVAL":
                now = self._clock()
                requests.append(
                    ApprovalRequest(
                        proposal=proposal,
                        rationale=thesis.rationale,
                        bounds=thesis.bounds,
                        risk_report=risk,
                        signals=report.signals,
                        market_signals=market.signals_for(company.sector) if market else {},
                        security_flags=screening.security_flags,
                        market_time=self._adapter.data.now(),
                        created_at=now,
                        expires_at=now + timedelta(seconds=self._settings.approval_ttl_seconds),
                    )
                )
        return self._publish(state["cycle_id"], proposals, requests)

    async def _exposure(self, *, excluding: str = "") -> dict[str, float]:
        """Other open capital by ticker: the larger of our tickets and the broker's own view."""
        day = self._adapter.data.now().date()
        exposure = self.gateway.committed(self.mode, day, excluding=excluding)
        for ticker, value in (await self._adapter.open_positions()).items():
            exposure[ticker] = max(value, exposure.get(ticker, 0.0))
        return exposure

    def _publish(
        self, cycle_id: str, proposals: list[TradeProposal], requests: list[ApprovalRequest]
    ) -> AnalysisState:
        plain = [to_plain(p) for p in proposals]
        self._audit.append("PROPOSALS", cycle_id, {"proposals": plain})
        return {"proposals": plain, "requests": [to_plain(r) for r in requests]}

    def _proposal(
        self,
        company: Company,
        screening: CompanyScreening,
        report: TechnicalReport,
        thesis: TradeThesis,
        risk: RiskReport,
    ) -> TradeProposal:
        status: ApprovalStatus
        if risk.kill_switch_tripped:
            status = "HALTED_BY_CIRCUIT_BREAKER"
        elif thesis.decision == "HOLD" or not risk.passed:
            status = "REJECTED"  # nothing for a human to approve; no order can follow
        else:
            status = "PENDING_HUMAN_APPROVAL"
        summary = screening.summary
        if screening.key_points:
            summary += " Key points: " + "; ".join(screening.key_points)
        return TradeProposal(
            proposal_id=str(uuid.uuid4()),
            company_name=company.company_name,
            ticker=company.ticker,
            sector=company.sector,
            fundamental_summary=summary,
            indicators_applied=list(SECTOR_PROFILES[company.sector].indicators),
            indicator_values={k: round(v, 4) for k, v in report.values.items()},
            algo_strategy=thesis.algo_strategy,
            decision=thesis.decision,
            entry_price_range=thesis.bounds.entry_zone,
            stop_loss=thesis.bounds.stop_loss,
            target_price=thesis.bounds.target_price,
            suggested_qty=thesis.bounds.quantity,
            confidence_score=thesis.confidence,
            risk_checks_passed=risk.passed,
            approval_status=status,
            execution_mode=self.mode,
        )

    def _empty_proposal(
        self, company: Company, reason: str, status: ApprovalStatus
    ) -> TradeProposal:
        return TradeProposal(
            proposal_id=str(uuid.uuid4()),
            company_name=company.company_name,
            ticker=company.ticker,
            sector=company.sector,
            fundamental_summary=reason,
            indicators_applied=[],
            indicator_values={},
            algo_strategy=SECTOR_PROFILES[company.sector].algo_strategy,
            decision="HOLD",
            entry_price_range=(0.0, 0.0),
            stop_loss=0.0,
            target_price=0.0,
            suggested_qty=0,
            confidence_score=0.0,
            risk_checks_passed=False,
            approval_status=status,
            execution_mode=self.mode,
        )

    # ------------------------------------------------------------- ticket graph

    def _build_ticket_graph(self) -> StateGraph[TicketState]:
        graph = StateGraph(TicketState)
        graph.add_node("queue_for_approval", self._queue_for_approval)
        graph.add_node("human_gate", self._human_gate)
        graph.add_node("execute", self._execute)
        graph.add_edge(START, "queue_for_approval")
        graph.add_edge("queue_for_approval", "human_gate")
        graph.add_conditional_edges(
            "human_gate",
            lambda state: "execute" if state["approved"] is True else END,
            ["execute", END],
        )
        graph.add_edge("execute", END)
        return graph

    async def _queue_for_approval(self, state: TicketState) -> TicketState:
        await self.gateway.submit(from_plain(ApprovalRequest, state["request"]))
        return {}

    async def _human_gate(self, state: TicketState) -> TicketState:
        """Stops here until resumed with the recorded decision.

        LangGraph re-runs this node from the top on every resume and replays earlier answers, so
        nothing may precede the pause, and an invalid answer must pause again: raising would
        replay the bad answer forever and lock out the real approval.
        """
        request = from_plain(ApprovalRequest, state["request"])
        while True:
            answer = interrupt({"type": "trade_approval", "request": state["request"]})
            try:
                decision = from_plain(ApprovalDecision, answer)
                self.gateway.approvers.verify(request, decision)
            except (ApprovalError, ValueError):
                continue
            # Must also be the decision on record, not merely a well-signed one.
            if self.gateway.decision(request.proposal.proposal_id) == decision:
                return {"decision": to_plain(decision), "approved": decision.action == "APPROVE"}

    async def _execute(self, state: TicketState) -> TicketState:
        ticket = ApprovedTicket(
            request=from_plain(ApprovalRequest, state["request"]),
            decision=from_plain(ApprovalDecision, state["decision"]),
        )
        report = await self._pre_trade_block(ticket) or await self._watcher.execute(ticket)
        self.gateway.save_report(report)
        if report.outcome not in INCOMPLETE_OUTCOMES:
            self._stages.record_completed(self.mode)
        return {"report": to_plain(report)}

    async def _pre_trade_block(self, ticket: ApprovedTicket) -> ExecutionReport | None:
        """Minutes may have passed since the analysis, so run the risk checks again."""
        if await self._adapter.resolve_order(ticket, "ENTRY") is not None:
            return None  # already in the market: it must be managed whatever the checks say
        proposal = ticket.request.proposal
        risk = self._risk.evaluate(
            mode=self.mode,
            decision=proposal.decision,
            bounds=ticket.request.bounds,
            snapshot=await self._adapter.data.snapshot(ticket.ticker),
            day_pnl=await self._adapter.day_pnl(),
            moment=self._adapter.data.now(),
            exposure=await self._exposure(excluding=proposal.proposal_id),
        )
        self._audit.append("PRE_TRADE_RISK_CHECKS", proposal.proposal_id, to_plain(risk))
        if risk.passed:
            return None
        failed = "; ".join(f"{c.name}: {c.detail}" for c in risk.checks if not c.passed)
        return ExecutionReport(
            proposal_id=proposal.proposal_id,
            ticker=ticket.ticker,
            outcome="PRE_TRADE_CHECK_FAILED",
            detail=failed,
        )


def _thread(thread_id: str) -> Any:
    return {"configurable": {"thread_id": thread_id}}


def _parse_market(state: AnalysisState) -> MarketContext | None:
    raw = state.get("market")
    return from_plain(MarketContext, raw) if raw else None


def _parse_technicals(
    state: AnalysisState,
) -> dict[str, tuple[TechnicalReport, InstrumentSnapshot]]:
    return {
        ticker: (
            from_plain(TechnicalReport, item["report"]),
            from_plain(InstrumentSnapshot, item["snapshot"]),
        )
        for ticker, item in state["technicals"].items()
    }

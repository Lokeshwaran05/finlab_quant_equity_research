"""Human approval gate (CLI and webhook) and the non-LLM tick watcher that acts on approvals.

The two halves meet only through ``ApprovedTicket``. The gate can take minutes; the watcher
reacts to each tick in microseconds plus the broker round trip, and never calls a model.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from getpass import getpass
from typing import Any, Literal, Protocol

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr, ValidationError
from rich.console import Console

from .adapters import BrokerAdapter, OrderRejectedError, OrderStateUnknownError
from .approvals import ApprovalError, ApproverRegistry, sign_decision
from .audit import AuditTrail
from .config import Settings, assert_human_approval_lock
from .market_calendar import now_ist
from .market_data import MarketEvent
from .render import approval_panel, slack_message
from .risk import RiskEngine
from .schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovedTicket,
    ExecutionMode,
    ExecutionOutcome,
    ExecutionReport,
    OrderState,
    Tick,
    TradeProposal,
    to_plain,
)
from .store import StateStore

log = logging.getLogger(__name__)
Clock = Callable[[], datetime]
MAX_BODY_BYTES = 8_192


# --------------------------------------------------------------------------- approval queue


class AlreadyDecidedError(ApprovalError):
    """The proposal has been decided or has expired; decisions are final."""


class Notifier(Protocol):
    async def notify(self, request: ApprovalRequest) -> None: ...


class WebhookNotifier:
    """POSTs each approval request to ``HITL_NOTIFY_URL`` (chat bot, pager, dashboard)."""

    def __init__(self, url: str, client: httpx.AsyncClient | None = None) -> None:
        self._url = url
        self._client = client

    def _body(self, request: ApprovalRequest) -> dict[str, Any]:
        return {"content_digest": request.content_digest, "request": to_plain(request)}

    async def notify(self, request: ApprovalRequest) -> None:
        client = self._client or httpx.AsyncClient(timeout=10.0)
        body = self._body(request)
        try:
            (await client.post(self._url, json=body)).raise_for_status()
        except httpx.HTTPError as exc:
            # The request stays queued; a failed ping must not lose or approve it.
            log.error("approval notification failed: %s", type(exc).__name__)
        finally:
            if self._client is None:
                await client.aclose()


class SlackNotifier(WebhookNotifier):
    """Posts a readable summary to a Slack incoming webhook.

    Announces only: an incoming webhook cannot receive replies, so nothing in Slack approves.
    """

    def _body(self, request: ApprovalRequest) -> dict[str, Any]:
        return slack_message(request)


class ApprovalGateway:
    """Durable queue of proposals awaiting a human. Each gets exactly one final decision."""

    def __init__(
        self,
        store: StateStore,
        approvers: ApproverRegistry,
        audit: AuditTrail,
        *,
        notifiers: Sequence[Notifier] = (),
        clock: Clock = now_ist,
    ) -> None:
        self._store = store
        self.approvers = approvers
        self._audit = audit
        self._notifiers = tuple(notifiers)
        self.clock = clock

    async def submit(self, request: ApprovalRequest) -> None:
        assert_human_approval_lock()
        proposal = request.proposal
        added = self._store.run(
            "INSERT OR IGNORE INTO approvals (proposal_id, mode, request, status) "
            "VALUES (?, ?, ?, 'PENDING_HUMAN_APPROVAL')",
            proposal.proposal_id,
            proposal.execution_mode,
            request.model_dump_json(),
        )
        if not added:
            return
        self._audit.append(
            "APPROVAL_REQUESTED",
            proposal.proposal_id,
            {"content_digest": request.content_digest, "request": to_plain(request)},
        )
        await asyncio.gather(*(notifier.notify(request) for notifier in self._notifiers))

    def get(self, proposal_id: str) -> ApprovalRequest:
        return ApprovalRequest.model_validate_json(self._row(proposal_id)["request"])

    def pending(self, mode: ExecutionMode | None = None) -> list[ApprovalRequest]:
        self._expire_overdue()
        rows = self._store.all(
            "SELECT request FROM approvals WHERE status = 'PENDING_HUMAN_APPROVAL' "
            "AND (? IS NULL OR mode = ?) ORDER BY rowid",
            mode,
            mode,
        )
        return [ApprovalRequest.model_validate_json(row["request"]) for row in rows]

    def record(self, decision: ApprovalDecision) -> ApprovalRequest:
        """Authenticate and store a decision, exactly once. Raises ``ApprovalError`` otherwise."""
        request = self.get(decision.proposal_id)
        now = self.clock()
        try:
            self.approvers.verify(request, decision)
            if abs(now - decision.decided_at) > timedelta(minutes=5):
                raise ApprovalError("decision timestamp is not current")
            self._expire_overdue()
            changed = self._store.run(
                "UPDATE approvals SET status = ?, decision = ? "
                "WHERE proposal_id = ? AND status = 'PENDING_HUMAN_APPROVAL'",
                "APPROVED" if decision.action == "APPROVE" else "REJECTED",
                decision.model_dump_json(),
                decision.proposal_id,
            )
            if not changed:
                raise AlreadyDecidedError("proposal was already decided or has expired")
        except ApprovalError as exc:
            self._audit.append(
                "DECISION_REFUSED",
                decision.proposal_id,
                {"claimed_approver": decision.approver_id, "error": str(exc)},
            )
            raise
        self._audit.append(
            "HUMAN_DECISION",
            decision.proposal_id,
            {**to_plain(decision), "received_at": now.isoformat()},
        )
        return request

    def decision(self, proposal_id: str) -> ApprovalDecision | None:
        raw = self._row(proposal_id)["decision"]
        return ApprovalDecision.model_validate_json(raw) if raw else None

    def proposal(self, proposal_id: str) -> TradeProposal:
        """The proposal with its current approval status."""
        row = self._row(proposal_id)
        request = ApprovalRequest.model_validate_json(row["request"])
        return request.proposal.with_status(row["status"])

    def save_report(self, report: ExecutionReport) -> None:
        self._store.run(
            "UPDATE approvals SET report = ? WHERE proposal_id = ?",
            report.model_dump_json(),
            report.proposal_id,
        )
        self._audit.append("EXECUTION_REPORT", report.proposal_id, to_plain(report))

    def report(self, proposal_id: str) -> ExecutionReport | None:
        raw = self._row(proposal_id)["report"]
        return ExecutionReport.model_validate_json(raw) if raw else None

    def unfinished(self) -> list[TradeProposal]:
        """Approved tickets with no final report: running elsewhere, or cut off by a crash."""
        rows = self._store.all(
            "SELECT proposal_id FROM approvals WHERE status = 'APPROVED' AND report IS NULL "
            "ORDER BY rowid"
        )
        return [self.proposal(row["proposal_id"]) for row in rows]

    def committed(self, mode: ExecutionMode, day: date, *, excluding: str = "") -> dict[str, float]:
        """Capital in approved trades of ``day`` that are, or may still be, open, by ticker."""
        totals: dict[str, float] = {}
        for row in self._store.all(
            "SELECT request, report FROM approvals "
            "WHERE status = 'APPROVED' AND mode = ? AND proposal_id != ?",
            mode,
            excluding,
        ):
            request = ApprovalRequest.model_validate_json(row["request"])
            if row["report"]:
                outcome = ExecutionReport.model_validate_json(row["report"]).outcome
                if outcome not in ("ENTRY_STATE_UNKNOWN", "UNPROTECTED_POSITION"):
                    continue
            if request.trade_date == day:  # positions are intraday and closed the same day
                value = request.bounds.quantity * request.bounds.entry_zone[1]
                ticker = request.proposal.ticker
                totals[ticker] = totals.get(ticker, 0.0) + value
        return totals

    @contextmanager
    def exclusive(self, proposal_id: str) -> Iterator[None]:
        """Only one watcher, in any process, may act on a ticket at a time."""
        self._row(proposal_id)  # a known ID, hence a safe file name
        try:
            with self._store.exclusive(proposal_id):
                yield
        except BlockingIOError as exc:
            raise ApprovalError("this ticket is already being handled elsewhere") from exc

    def _row(self, proposal_id: str) -> Any:
        row = self._store.one("SELECT * FROM approvals WHERE proposal_id = ?", proposal_id)
        if row is None:
            raise ApprovalError("no such proposal")
        return row

    def _expire_overdue(self) -> None:
        """An unanswered proposal goes stale and is rejected. Silence is never consent."""
        now = self.clock()
        for row in self._store.all(
            "SELECT proposal_id, request FROM approvals WHERE status = 'PENDING_HUMAN_APPROVAL'"
        ):
            request = ApprovalRequest.model_validate_json(row["request"])
            if now > request.expires_at and self._store.run(
                "UPDATE approvals SET status = 'REJECTED' "
                "WHERE proposal_id = ? AND status = 'PENDING_HUMAN_APPROVAL'",
                row["proposal_id"],
            ):
                self._audit.append(
                    "APPROVAL_EXPIRED",
                    row["proposal_id"],
                    {"expired_at": request.expires_at.isoformat()},
                )


# --------------------------------------------------------------------------- CLI


def prompt_for_decision(
    request: ApprovalRequest,
    *,
    console: Console,
    clock: Clock = now_ist,
    ask: Callable[[str], str] = input,
    ask_secret: Callable[[str], str] = getpass,
    is_interactive: Callable[[], bool] = lambda: sys.stdin.isatty(),
) -> ApprovalDecision | None:
    """Show the whole payload and collect a typed, signed answer. ``None`` means "later".

    Refuses to run without a terminal so that piped input cannot approve a trade.
    """
    if not is_interactive():
        raise ApprovalError("interactive approval needs a terminal; use the webhook instead")
    console.print(approval_panel(request))
    code = request.content_digest[:8]
    console.print(f"Type  APPROVE {code}  or  REJECT  (Enter to decide later)", markup=False)
    answer = ask("decision> ").strip()
    action: Literal["APPROVE", "REJECT"]
    if answer == f"APPROVE {code}":
        action = "APPROVE"
    elif answer.upper() == "REJECT":
        action = "REJECT"
    else:
        console.print("No decision recorded.")
        return None
    return sign_decision(
        request,
        action,
        approver_id=ask("approver id> ").strip(),
        key=SecretStr(ask_secret("approver key> ").strip()),
        decided_at=clock(),
        reason=ask("reason (optional)> ").strip()[:500],
    )


# --------------------------------------------------------------------------- webhook


def create_webhook_app(
    gateway: ApprovalGateway,
    *,
    mode: ExecutionMode,
    on_decision: Callable[[ApprovalDecision], Awaitable[object]],
) -> FastAPI:
    """HTTP approval interface.

    ``POST /v1/approvals/{id}/decision`` takes a signed ``ApprovalDecision``. Reads need
    ``X-Approver-Id``, ``X-Timestamp`` and ``X-Signature`` (see ``approvals.sign_http_get``).
    """
    app = FastAPI(title="FinLab approval gate", docs_url=None, redoc_url=None, openapi_url=None)
    running: set[asyncio.Task[object]] = set()

    def authenticate(request: Request, approver: str, timestamp: str, signature: str) -> None:
        try:
            gateway.approvers.verify_http_get(
                approver, request.url.path, timestamp, signature, gateway.clock()
            )
        except ApprovalError as exc:
            raise HTTPException(401, str(exc)) from exc

    def finished(task: asyncio.Task[object]) -> None:
        running.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.critical("execution task failed; run `recover`", exc_info=error)

    @app.get("/v1/approvals")
    async def list_pending(
        request: Request,
        x_approver_id: str = Header(),
        x_timestamp: str = Header(),
        x_signature: str = Header(),
    ) -> JSONResponse:
        authenticate(request, x_approver_id, x_timestamp, x_signature)
        return JSONResponse(
            [
                {"content_digest": item.content_digest, "request": to_plain(item)}
                for item in gateway.pending(mode)
            ]
        )

    @app.get("/v1/approvals/{proposal_id}")
    async def show(
        request: Request,
        proposal_id: str,
        x_approver_id: str = Header(),
        x_timestamp: str = Header(),
        x_signature: str = Header(),
    ) -> JSONResponse:
        authenticate(request, x_approver_id, x_timestamp, x_signature)
        try:
            proposal, report = gateway.proposal(proposal_id), gateway.report(proposal_id)
        except ApprovalError as exc:
            raise HTTPException(404, str(exc)) from exc
        return JSONResponse(
            {"proposal": to_plain(proposal), "report": to_plain(report) if report else None}
        )

    @app.post("/v1/approvals/{proposal_id}/decision")
    async def decide(request: Request, proposal_id: str) -> JSONResponse:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                raise HTTPException(413, "body is too large")
        try:
            decision = ApprovalDecision.model_validate_json(body)
        except ValidationError as exc:
            raise HTTPException(422, "body is not a valid ApprovalDecision") from exc
        if decision.proposal_id != proposal_id:
            raise HTTPException(422, "proposal_id differs between path and body")
        try:
            if gateway.get(proposal_id).proposal.execution_mode != mode:
                raise HTTPException(409, f"this server only handles {mode}")
            gateway.record(decision)
        except AlreadyDecidedError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ApprovalError as exc:
            raise HTTPException(403, str(exc)) from exc
        # Execution can last until square-off, so it continues after the response is sent.
        task = asyncio.ensure_future(on_decision(decision))
        running.add(task)
        task.add_done_callback(finished)
        return JSONResponse(to_plain(gateway.proposal(proposal_id)), status_code=202)

    return app


# --------------------------------------------------------------------------- tick watcher


class TickWatcher:
    """Runs one approved ticket from armed to flat. Plain Python: no LLM, no approvals.

    Entry happens once, inside the approved zone. A protective stop then rests at the
    exchange, so the position stays covered if this process dies.
    """

    fill_poll_seconds = 0.2
    fill_timeout_seconds = 15.0
    max_exit_attempts = 10

    def __init__(
        self, adapter: BrokerAdapter, risk: RiskEngine, audit: AuditTrail, settings: Settings
    ) -> None:
        self._adapter = adapter
        self._risk = risk
        self._audit = audit
        self._settings = settings
        self._confirm = timedelta(seconds=settings.stop_confirm_seconds)
        self._next_drawdown_check: datetime | None = None
        self._drawdown_task: asyncio.Task[None] | None = None

    async def execute(self, ticket: ApprovedTicket) -> ExecutionReport:
        """Safe to call again after a crash: it resumes from the orders already recorded."""
        events = self._adapter.data.ticks(ticket.ticker, ticket.side)
        try:
            try:
                entered = await self._adapter.resolve_order(ticket, "ENTRY") is not None
            except Exception as exc:
                return self._unknown_entry(ticket, f"cannot check earlier entry: {exc}")
            if not entered:
                blocked = await self._await_entry(ticket, events)
                if blocked is not None:
                    return self._report(ticket, *blocked)
            fill = await self._enter(ticket, already_sent=entered)
            if isinstance(fill, ExecutionReport):
                return fill
            if not await self._protect(ticket, fill.filled_quantity):
                return await self._flatten(ticket, fill, fill.filled_quantity, already_out=0.0)
            return await self._manage_exit(ticket, fill, events)
        finally:
            await events.aclose()

    # ------------------------------------------------------------- before entry

    async def _await_entry(
        self, ticket: ApprovedTicket, events: AsyncGenerator[MarketEvent, None]
    ) -> tuple[ExecutionOutcome, str] | None:
        """Wait for the zone. Returns None to enter, or the reason the ticket is dead."""
        bounds, buying = ticket.request.bounds, ticket.side == "BUY"
        (low, high), stop = bounds.entry_zone, bounds.stop_loss
        window: deque[tuple[datetime, float]] = deque()
        async for event in events:
            await self._observe(event)
            moment = event.timestamp
            if self._risk.kill_switch.tripped:
                return "DISARMED_BY_KILL_SWITCH", self._risk.kill_switch.reason or ""
            if moment.time() >= self._settings.entry_cutoff:
                return "EXPIRED_NO_ENTRY", "entry cut-off reached"
            if not isinstance(event, Tick) or not self._is_fresh(event):
                continue
            price = event.last_price
            if price <= stop if buying else price >= stop:
                return "INVALIDATED_STOP_BREACHED", f"traded {price:.2f} beyond stop {stop:.2f}"
            window.append((moment, price))
            while moment - window[0][0] > timedelta(seconds=self._settings.flash_window_seconds):
                window.popleft()
            extreme = (max if buying else min)(p for _, p in window)
            move_pct = abs(extreme - price) / extreme * 100.0
            if move_pct >= self._settings.flash_move_pct:
                # The zone was approved for normal conditions, not for catching a falling knife.
                return "INVALIDATED_FLASH_MOVE", f"{move_pct:.2f}% adverse move in the window"
            if low <= price <= high:
                return None
        return "EXPIRED_NO_ENTRY", "tick stream ended before the entry zone traded"

    async def _enter(
        self, ticket: ApprovedTicket, *, already_sent: bool
    ) -> OrderState | ExecutionReport:
        try:
            # After a crash the entry may be in the market while the kill switch is tripped.
            # Asking for it again would be refused and would leave the position without a stop.
            if not already_sent:
                await self._adapter.place_order(ticket, "ENTRY", ticket.request.bounds.quantity)
        except OrderRejectedError as exc:
            return self._report(ticket, "ENTRY_REJECTED", str(exc))
        except OrderStateUnknownError as exc:
            return self._unknown_entry(ticket, str(exc))
        state = await self._await_terminal(ticket, "ENTRY")
        if state is None:
            return self._unknown_entry(ticket, "entry did not reach a final state")
        if state.filled_quantity > 0:
            self._audit.append("ENTRY_FILLED", ticket.request.proposal.proposal_id, to_plain(state))
            return state
        outcome: ExecutionOutcome = "ENTRY_REJECTED" if state.status == "REJECTED" else "NOT_FILLED"
        return self._report(ticket, outcome, state.message or f"entry order {state.status}")

    def _unknown_entry(self, ticket: ApprovedTicket, detail: str) -> ExecutionReport:
        if not self._adapter.simulated:
            # There may be a live, unprotected position. Stop until a human has looked.
            self._risk.kill_switch.trip(f"{ticket.ticker}: entry order state unknown; check Kite")
        return self._report(ticket, "ENTRY_STATE_UNKNOWN", detail)

    # ------------------------------------------------------------- after entry

    async def _protect(self, ticket: ApprovedTicket, quantity: int) -> bool:
        for _ in range(3):
            try:
                await self._adapter.place_order(ticket, "PROTECTIVE_STOP", quantity)
                return True
            except OrderStateUnknownError:
                continue  # place_order looks the tag up again before it resends
            except OrderRejectedError as exc:
                log.error("protective stop for %s rejected: %s", ticket.ticker, exc)
                return False  # typically the price is already through the stop
        # The caller will close the position, but a stop that did arrive would then be an orphan.
        self._risk.kill_switch.trip(
            f"{ticket.ticker}: protective stop unconfirmed; cancel any leftover stop in Kite"
        )
        return False

    async def _manage_exit(
        self,
        ticket: ApprovedTicket,
        fill: OrderState,
        events: AsyncGenerator[MarketEvent, None],
    ) -> ExecutionReport:
        reason: ExecutionOutcome = "STOP_LOSS_HIT"
        act_after: datetime | None = None  # when to convert (again) if the exit has not filled
        converted, attempts = False, 0
        async for event in events:
            await self._observe(event)
            closed = await self._if_closed(ticket, fill, reason)
            if closed is not None:
                return closed
            trigger = self._exit_trigger(ticket, event)
            if not converted and trigger is None:
                act_after = None  # nothing to do, or a stray print that has reverted
                continue
            if not converted and trigger is not None and act_after is None:
                reason = trigger
                # The resting stop normally handles a stop breach; allow it time to fill.
                act_after = event.timestamp + (
                    self._confirm if trigger == "STOP_LOSS_HIT" else timedelta(0)
                )
            if act_after is None or event.timestamp < act_after:
                continue
            if attempts == self.max_exit_attempts:
                self._risk.kill_switch.trip(f"{ticket.ticker}: exit is not filling; check Kite")
            if attempts < self.max_exit_attempts:
                await self._convert(ticket)
                converted = True
            attempts += 1
            act_after = event.timestamp + self._confirm
            closed = await self._if_closed(ticket, fill, reason)
            if closed is not None:
                return closed
        # Only a replay runs out of ticks; live streams continue until the position is closed.
        await self._convert(ticket)
        closed = await self._if_closed(ticket, fill, "SQUARED_OFF")
        return closed or self._report(
            ticket, "UNPROTECTED_POSITION", "no exit confirmation", fill=fill
        )

    def _exit_trigger(self, ticket: ApprovedTicket, event: MarketEvent) -> ExecutionOutcome | None:
        if event.timestamp.time() >= self._settings.square_off:
            return "SQUARED_OFF"
        if not isinstance(event, Tick) or event.last_price <= 0:
            return None
        bounds, price = ticket.request.bounds, event.last_price
        if ticket.side == "BUY":
            target, stop = price >= bounds.target_price, price <= bounds.stop_loss
        else:
            target, stop = price <= bounds.target_price, price >= bounds.stop_loss
        return "TARGET_HIT" if target else "STOP_LOSS_HIT" if stop else None

    async def _convert(self, ticket: ApprovedTicket) -> None:
        try:
            await self._adapter.exit_at_market(ticket)
        except Exception as exc:  # usually the stop has just filled; the state check decides
            log.warning("market exit for %s not accepted: %s", ticket.ticker, exc)

    async def _if_closed(
        self, ticket: ApprovedTicket, fill: OrderState, reason: ExecutionOutcome
    ) -> ExecutionReport | None:
        try:
            state = await self._adapter.order_state(ticket, "PROTECTIVE_STOP")
        except Exception as exc:  # a failed lookup is not evidence either way; ask again later
            log.warning("order lookup for %s failed: %s", ticket.ticker, type(exc).__name__)
            return None
        if not state.is_terminal:
            return None
        if state.filled_quantity >= fill.filled_quantity:
            return self._report(ticket, reason, fill=fill, exit_price=state.average_price)
        # Cancelled or rejected with shares still open: the position has lost its stop.
        remaining = fill.filled_quantity - state.filled_quantity
        proceeds = state.filled_quantity * state.average_price
        return await self._flatten(ticket, fill, remaining, already_out=proceeds)

    async def _flatten(
        self, ticket: ApprovedTicket, fill: OrderState, quantity: int, *, already_out: float
    ) -> ExecutionReport:
        """Last resort: sell what is open at market, and stop trading if even that fails."""
        self._audit.append(
            "EMERGENCY_EXIT", ticket.request.proposal.proposal_id, {"quantity": quantity}
        )
        detail = "emergency exit did not fill"
        for _ in range(3):
            try:
                await self._adapter.place_order(ticket, "EMERGENCY_EXIT", quantity)
            except (OrderRejectedError, OrderStateUnknownError) as exc:
                detail = str(exc)
                continue
            state = await self._await_terminal(ticket, "EMERGENCY_EXIT")
            if state is not None and state.filled_quantity >= quantity:
                average = (already_out + quantity * state.average_price) / fill.filled_quantity
                return self._report(ticket, "EMERGENCY_EXITED", fill=fill, exit_price=average)
            break
        self._risk.kill_switch.trip(f"{ticket.ticker}: UNPROTECTED position; close it in Kite now")
        return self._report(ticket, "UNPROTECTED_POSITION", detail, fill=fill)

    # ------------------------------------------------------------- shared

    async def _await_terminal(
        self, ticket: ApprovedTicket, leg: Literal["ENTRY", "EMERGENCY_EXIT"]
    ) -> OrderState | None:
        deadline = asyncio.get_running_loop().time() + self.fill_timeout_seconds
        while True:
            try:
                state = await self._adapter.order_state(ticket, leg)
                if state.is_terminal:
                    return state
            except Exception as exc:  # keep asking until the deadline
                log.warning("order lookup for %s failed: %s", ticket.ticker, type(exc).__name__)
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(self.fill_poll_seconds)

    async def _observe(self, event: MarketEvent) -> None:
        """Feed the simulator and keep the drawdown limit enforced between proposals."""
        if isinstance(event, Tick) and event.last_price > 0:
            await self._adapter.on_tick(event)
        if self._adapter.simulated:
            await self._check_drawdown()
        elif self._next_drawdown_check is None or event.timestamp >= self._next_drawdown_check:
            self._next_drawdown_check = event.timestamp + timedelta(
                seconds=self._settings.drawdown_poll_seconds
            )
            # In the background: a REST round trip must not delay the next tick.
            if self._drawdown_task is None or self._drawdown_task.done():
                self._drawdown_task = asyncio.create_task(self._check_drawdown())

    async def _check_drawdown(self) -> None:
        try:
            self._risk.check_drawdown(await self._adapter.day_pnl())
        except Exception as exc:
            log.warning("day P&L unavailable: %s", type(exc).__name__)

    def _is_fresh(self, tick: Tick) -> bool:
        age = (self._adapter.data.now() - tick.timestamp).total_seconds()
        return tick.last_price > 0 and age <= self._settings.max_tick_age_seconds

    def _report(
        self,
        ticket: ApprovedTicket,
        outcome: ExecutionOutcome,
        detail: str = "",
        *,
        fill: OrderState | None = None,
        exit_price: float | None = None,
    ) -> ExecutionReport:
        pnl = None
        if fill is not None and exit_price is not None:
            direction = 1 if ticket.side == "BUY" else -1
            pnl = round(direction * (exit_price - fill.average_price) * fill.filled_quantity, 2)
        return ExecutionReport(
            proposal_id=ticket.request.proposal.proposal_id,
            ticker=ticket.ticker,
            outcome=outcome,
            detail=detail,
            quantity=fill.filled_quantity if fill else 0,
            entry_price=fill.average_price if fill else None,
            exit_price=exit_price,
            gross_pnl=pnl,
        )

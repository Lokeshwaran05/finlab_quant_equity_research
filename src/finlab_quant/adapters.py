"""Broker adapters: historical backtest, paper sandbox and live Zerodha Kite.

``BrokerAdapter.place_order`` is the only way to create an order, in every mode. It takes a
signed ticket and a leg, not an order: the order itself is derived from what the human
approved, so no caller can ask for anything else. Subclasses cannot override it.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, final

from kiteconnect.exceptions import KiteException

from .approvals import ApproverRegistry
from .audit import AuditTrail
from .config import Settings, assert_human_approval_lock
from .market_data import KiteDataSource, MarketDataSource, Throttle
from .risk import KillSwitch
from .schemas import (
    ApprovedTicket,
    ExecutionMode,
    KiteOrderRequest,
    OrderLeg,
    OrderState,
    Tick,
    sha256_hex,
)
from .store import StateStore

log = logging.getLogger(__name__)


class OrderRejectedError(RuntimeError):
    """Definitive refusal: no order exists at the broker."""


class OrderStateUnknownError(RuntimeError):
    """The request may or may not have reached the broker. Never resend blindly."""


def order_key(ticket: ApprovedTicket, leg: OrderLeg) -> str:
    """The entry uses the ticket's idempotency key itself; other legs derive from it."""
    key = ticket.request.idempotency_key
    return key if leg == "ENTRY" else sha256_hex(f"{key}|{leg}")


def build_order(ticket: ApprovedTicket, leg: OrderLeg, quantity: int) -> KiteOrderRequest:
    bounds = ticket.request.bounds
    exchange, symbol = ticket.ticker.split(":", 1)
    common: dict[str, Any] = {
        "exchange": exchange,
        "tradingsymbol": symbol,
        "quantity": quantity,
        "product": bounds.product,
        "tag": order_key(ticket, leg)[:20],  # Kite caps tags at 20 alphanumeric characters
    }
    if leg == "ENTRY":
        low, high = bounds.entry_zone
        return KiteOrderRequest(
            **common,
            transaction_type=ticket.side,
            order_type="LIMIT",
            price=high if ticket.side == "BUY" else low,
            validity="IOC",  # fill now inside the zone or not at all; nothing left resting
        )
    if leg == "PROTECTIVE_STOP":
        return KiteOrderRequest(
            **common,
            transaction_type=ticket.exit_side,
            order_type="SL-M",
            trigger_price=bounds.stop_loss,
            market_protection=-1,
        )
    return KiteOrderRequest(
        **common, transaction_type=ticket.exit_side, order_type="MARKET", market_protection=-1
    )


class BrokerAdapter(ABC):
    mode: ClassVar[ExecutionMode]
    simulated: ClassVar[bool]
    reconcile_delays: tuple[float, ...] = (0.25, 0.5, 1.0, 2.0)

    def __init__(
        self,
        data: MarketDataSource,
        *,
        store: StateStore,
        approvers: ApproverRegistry,
        kill_switch: KillSwitch,
        audit: AuditTrail,
    ) -> None:
        assert_human_approval_lock()
        self.data = data
        self._store = store
        self._approvers = approvers
        self._kill_switch = kill_switch
        self._audit = audit
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for guarded in ("place_order", "exit_at_market", "_authorise"):
            if guarded in cls.__dict__:
                raise TypeError(f"{cls.__name__} may not override {guarded}")

    # ------------------------------------------------------------- guarded order entry

    @final
    async def place_order(self, ticket: ApprovedTicket, leg: OrderLeg, quantity: int) -> str:
        """Place one leg of an approved ticket, at most once, and return the broker order ID."""
        self._authorise(ticket, leg, quantity)
        if leg != "ENTRY" and quantity > await self._entry_fill(ticket):
            raise OrderRejectedError("exit exceeds the filled entry and would open a new position")
        order = build_order(ticket, leg, quantity)
        key, proposal_id = order_key(ticket, leg), ticket.request.proposal.proposal_id
        async with self._locks[key]:
            row = self._store.one("SELECT * FROM orders WHERE order_key = ?", key)
            if row is not None and row["status"] != "REJECTED":
                if row["proposal_id"] != proposal_id:
                    raise OrderRejectedError(
                        "duplicate: this ticker, date, strategy and decision was already traded"
                    )
                if row["status"] == "ACCEPTED":
                    return str(row["order_id"])
                # INTENT: an earlier attempt died before its outcome was recorded.
                try:
                    existing = await self._find_by_tag(order.tag)
                except Exception as exc:
                    raise OrderStateUnknownError(f"cannot look up the earlier {leg}") from exc
                if existing is not None:
                    return self._accept(key, existing, ticket, leg, recovered=True)
            # The intent is durable before the request leaves, so a crash cannot hide an order.
            self._store.run(
                "INSERT INTO orders (order_key, proposal_id, status) VALUES (?, ?, 'INTENT') "
                "ON CONFLICT (order_key) DO UPDATE SET proposal_id = excluded.proposal_id, "
                "status = 'INTENT', order_id = NULL",
                key,
                proposal_id,
            )
            try:
                order_id = await self._submit(order)
            except OrderRejectedError as exc:
                self._store.run("UPDATE orders SET status = 'REJECTED' WHERE order_key = ?", key)
                self._log_order("ORDER_REJECTED", ticket, leg, {"error": str(exc)})
                raise
            except Exception as exc:
                self._log_order("ORDER_UNCONFIRMED", ticket, leg, {"error": type(exc).__name__})
                found = await self._reconcile(order.tag)
                if found is None:
                    raise OrderStateUnknownError(
                        f"{leg} for {ticket.ticker} was sent but could not be confirmed"
                    ) from exc
                return self._accept(key, found, ticket, leg, recovered=True)
            return self._accept(key, order_id, ticket, leg, order=order)

    @final
    async def exit_at_market(self, ticket: ApprovedTicket) -> None:
        """Turn the resting protective stop into a market exit.

        Modifying the one existing order, rather than adding a second, means a position can
        never be sold twice when the stop and the target trade within the same instant.
        """
        self._approvers.verify(ticket.request, ticket.decision)
        order_id = self.recorded_order(ticket, "PROTECTIVE_STOP")
        if order_id is None:
            raise OrderRejectedError("there is no protective stop to convert")
        await self._convert_to_market(order_id)
        self._log_order("EXIT_AT_MARKET", ticket, "PROTECTIVE_STOP", {"order_id": order_id})

    def _authorise(self, ticket: ApprovedTicket, leg: OrderLeg, quantity: int) -> None:
        """The core lock. Everything here is re-derived; nothing upstream is trusted."""
        assert_human_approval_lock()
        request, proposal = ticket.request, ticket.request.proposal
        self._approvers.verify(request, ticket.decision)
        problems = {
            "the human did not approve this proposal": ticket.decision.action != "APPROVE",
            "ticket belongs to another execution mode": proposal.execution_mode != self.mode,
            "quantity exceeds what was approved": not 0 < quantity <= request.bounds.quantity,
            "approval is for another trading day": request.trade_date != self.data.now().date(),
            "bounds differ from the proposal": (
                request.bounds.entry_zone != proposal.entry_price_range
                or request.bounds.stop_loss != proposal.stop_loss
                or request.bounds.target_price != proposal.target_price
                or request.bounds.quantity != proposal.suggested_qty
            ),
        }
        if leg == "ENTRY":
            problems["kill switch is tripped"] = self._kill_switch.tripped
        else:
            problems["there is no entry to exit"] = self.recorded_order(ticket, "ENTRY") is None
        for problem, present in problems.items():
            if present:
                raise OrderRejectedError(problem)

    def _accept(
        self,
        key: str,
        order_id: str,
        ticket: ApprovedTicket,
        leg: OrderLeg,
        *,
        order: KiteOrderRequest | None = None,
        recovered: bool = False,
    ) -> str:
        self._store.run(
            "UPDATE orders SET status = 'ACCEPTED', order_id = ? WHERE order_key = ?", order_id, key
        )
        detail = {"order_id": order_id, "recovered": recovered, "idempotency_key": key}
        if order is not None:
            detail["order"] = order.to_kite_params()
        self._log_order("ORDER_ACCEPTED", ticket, leg, detail)
        return order_id

    async def _entry_fill(self, ticket: ApprovedTicket) -> int:
        try:
            return (await self.order_state(ticket, "ENTRY")).filled_quantity
        except Exception as exc:
            raise OrderStateUnknownError("cannot confirm how much of the entry filled") from exc

    async def _reconcile(self, tag: str) -> str | None:
        for delay in self.reconcile_delays:
            await asyncio.sleep(delay)
            try:
                if (found := await self._find_by_tag(tag)) is not None:
                    return found
            except Exception as exc:  # the order book may be unreachable too; keep trying
                log.warning("order book lookup failed: %s", type(exc).__name__)
        return None

    def _log_order(
        self, event: str, ticket: ApprovedTicket, leg: OrderLeg, detail: dict[str, Any]
    ) -> None:
        self._audit.append(event, ticket.request.proposal.proposal_id, {"leg": leg, **detail})

    # ------------------------------------------------------------- queries

    def recorded_order(self, ticket: ApprovedTicket, leg: OrderLeg) -> str | None:
        """Broker order ID this ticket already has for ``leg``, even from before a restart."""
        row = self._store.one(
            "SELECT order_id FROM orders WHERE order_key = ? AND proposal_id = ? "
            "AND status = 'ACCEPTED'",
            order_key(ticket, leg),
            ticket.request.proposal.proposal_id,
        )
        return row["order_id"] if row else None

    async def resolve_order(self, ticket: ApprovedTicket, leg: OrderLeg) -> str | None:
        """Like ``recorded_order``, but first settles an intent left open by a crash.

        Without this, an order that filled just before the crash would sit unprotected while
        the restarted watcher waited for a new entry.
        """
        key = order_key(ticket, leg)
        async with self._locks[key]:
            row = self._store.one("SELECT * FROM orders WHERE order_key = ?", key)
            ours = row is not None and row["proposal_id"] == ticket.request.proposal.proposal_id
            if row is None or not ours or row["status"] == "REJECTED":
                return None
            if row["status"] == "ACCEPTED":
                return str(row["order_id"])
            found = await self._find_by_tag(key[:20])
            return self._accept(key, found, ticket, leg, recovered=True) if found else None

    async def order_state(self, ticket: ApprovedTicket, leg: OrderLeg) -> OrderState:
        order_id = self.recorded_order(ticket, leg)
        if order_id is None:
            raise OrderStateUnknownError(f"no recorded {leg} order")
        return await self._fetch_state(order_id)

    async def on_tick(self, tick: Tick) -> None:
        """Lets simulated brokers match resting orders. Real exchanges need no help."""
        return None

    @abstractmethod
    async def day_pnl(self) -> float: ...

    async def open_positions(self) -> dict[str, float]:
        """Capital in positions the broker reports, by ticker. Tickets are counted separately."""
        return {}

    @abstractmethod
    async def _submit(self, order: KiteOrderRequest) -> str: ...

    @abstractmethod
    async def _convert_to_market(self, order_id: str) -> None: ...

    @abstractmethod
    async def _fetch_state(self, order_id: str) -> OrderState: ...

    @abstractmethod
    async def _find_by_tag(self, tag: str) -> str | None: ...


# --------------------------------------------------------------------------- simulation


@dataclass(slots=True)
class _SimOrder:
    order_id: str
    request: KiteOrderRequest
    status: str
    filled: int = 0
    price: float = 0.0


class SimulatedAdapter(BrokerAdapter):
    """In-memory fills with slippage and costs. Never holds a trading connection."""

    simulated = True

    def __init__(self, data: MarketDataSource, *, settings: Settings, **kwargs: Any) -> None:
        super().__init__(data, **kwargs)
        self._slippage = settings.sim_slippage_bps / 10_000.0
        self._cost_rate = settings.sim_cost_bps_per_side / 10_000.0
        self._orders: dict[str, _SimOrder] = {}
        self._marks: dict[str, float] = {}
        self._cash: defaultdict[str, float] = defaultdict(float)
        self._shares: defaultdict[str, int] = defaultdict(int)
        self._costs = 0.0

    async def on_tick(self, tick: Tick) -> None:
        self._marks[tick.ticker] = tick.last_price
        for order in self._orders.values():
            if order.status == "TRIGGER PENDING" and self._ticker(order) == tick.ticker:
                self._match_stop(order)

    async def day_pnl(self) -> float:
        open_value = sum(qty * self._marks[ticker] for ticker, qty in self._shares.items() if qty)
        return sum(self._cash.values()) + open_value - self._costs

    async def _submit(self, order: KiteOrderRequest) -> str:
        entry = _SimOrder(f"SIM{len(self._orders) + 1:06d}", order, "OPEN")
        mark = self._marks.get(self._ticker(entry))
        if mark is None:
            raise OrderRejectedError("no market price for this instrument yet")
        self._orders[entry.order_id] = entry
        if order.order_type == "MARKET":
            self._fill(entry, mark)
        elif order.order_type == "SL-M":
            entry.status = "TRIGGER PENDING"
            self._match_stop(entry)
        else:
            assert order.price is not None
            buying = order.transaction_type == "BUY"
            if mark <= order.price if buying else mark >= order.price:
                self._fill(entry, mark, limit=order.price)
            else:
                entry.status = "CANCELLED"  # IOC
        return entry.order_id

    async def _convert_to_market(self, order_id: str) -> None:
        order = self._orders[order_id]
        if order.status != "TRIGGER PENDING":
            raise OrderRejectedError(f"order is {order.status}")
        self._fill(order, self._marks[self._ticker(order)])

    async def _fetch_state(self, order_id: str) -> OrderState:
        order = self._orders.get(order_id)
        if order is None:
            raise OrderStateUnknownError("simulated orders do not survive a restart")
        return OrderState(
            order_id=order_id,
            status=order.status,
            filled_quantity=order.filled,
            average_price=order.price,
        )

    async def _find_by_tag(self, tag: str) -> str | None:
        return next((o.order_id for o in self._orders.values() if o.request.tag == tag), None)

    @staticmethod
    def _ticker(order: _SimOrder) -> str:
        return f"{order.request.exchange}:{order.request.tradingsymbol}"

    def _match_stop(self, order: _SimOrder) -> None:
        mark, trigger = self._marks[self._ticker(order)], order.request.trigger_price
        assert trigger is not None
        selling = order.request.transaction_type == "SELL"
        if mark <= trigger if selling else mark >= trigger:
            self._fill(order, mark)  # at the market, so a gap fills beyond the trigger

    def _fill(self, order: _SimOrder, mark: float, limit: float | None = None) -> None:
        sign = 1 if order.request.transaction_type == "BUY" else -1
        price = mark * (1.0 + sign * self._slippage)
        if limit is not None:
            price = min(price, limit) if sign > 0 else max(price, limit)
        ticker, quantity = self._ticker(order), order.request.quantity
        order.status, order.filled, order.price = "COMPLETE", quantity, round(price, 4)
        self._shares[ticker] += sign * quantity
        self._cash[ticker] -= sign * quantity * order.price
        self._costs += quantity * order.price * self._cost_rate


class BacktestAdapter(SimulatedAdapter):
    mode = "BACKTEST"


class PaperAdapter(SimulatedAdapter):
    """Live market data, simulated orders."""

    mode = "PAPER"


# --------------------------------------------------------------------------- live


class KiteLiveAdapter(BrokerAdapter):
    mode = "LIVE_HITL"
    simulated = False
    poll_seconds = 1.0

    def __init__(self, kite: Any, data: KiteDataSource, **kwargs: Any) -> None:
        super().__init__(data, **kwargs)
        self._kite = kite
        self._order_limit, self._query_limit = Throttle(8), Throttle(5)  # Kite allows 10/s each
        self._states: dict[str, OrderState] = {}
        self._polled_at: dict[str, float] = {}
        data.stream.on_order_update = self._on_order_update

    async def day_pnl(self) -> float:
        """Account-wide day P&L on open and closed positions, including manual trades."""
        positions = await self._query(self._kite.positions)
        return float(sum(position["m2m"] for position in positions["net"]))

    async def open_positions(self) -> dict[str, float]:
        """Account-wide, so manual trades count towards the group limit too."""
        totals: dict[str, float] = {}
        for position in (await self._query(self._kite.positions))["net"]:
            if position["quantity"]:
                ticker = f"{position['exchange']}:{position['tradingsymbol']}"
                value = abs(position["quantity"]) * float(position["last_price"])
                totals[ticker] = totals.get(ticker, 0.0) + value
        return totals

    async def _submit(self, order: KiteOrderRequest) -> str:
        async with self._order_limit:
            return str(await self._send(self._kite.place_order, **order.to_kite_params()))

    async def _convert_to_market(self, order_id: str) -> None:
        async with self._order_limit:
            await self._send(
                self._kite.modify_order,
                variety="regular",
                order_id=order_id,
                order_type="MARKET",
                market_protection=-1,
            )

    async def _fetch_state(self, order_id: str) -> OrderState:
        """Prefers pushed updates; polls at most once per ``poll_seconds`` as a safety net."""
        known, now = self._states.get(order_id), asyncio.get_running_loop().time()
        if known is not None and (
            known.is_terminal or now - self._polled_at.get(order_id, 0.0) < self.poll_seconds
        ):
            return known
        self._polled_at[order_id] = now
        history = await self._query(self._kite.order_history, order_id)
        self._remember(history[-1])
        return self._states[order_id]

    async def _find_by_tag(self, tag: str) -> str | None:
        for order in await self._query(self._kite.orders):
            if tag == order.get("tag") or tag in (order.get("tags") or ()):
                self._remember(order)
                return str(order["order_id"])
        return None

    def _on_order_update(self, data: dict[str, Any]) -> None:
        self._remember(data)

    def _remember(self, data: dict[str, Any]) -> None:
        order_id = str(data["order_id"])
        known = self._states.get(order_id)
        if known is not None and known.is_terminal:
            return  # pushes and polls can arrive out of order; a final state stays final
        self._states[order_id] = OrderState(
            order_id=order_id,
            status=str(data["status"]),
            filled_quantity=int(data.get("filled_quantity") or 0),
            average_price=float(data.get("average_price") or 0.0),
            message=str(data.get("status_message") or ""),
        )

    async def _query(self, function: Callable[..., Any], *args: Any) -> Any:
        async with self._query_limit:
            return await asyncio.to_thread(function, *args)

    @staticmethod
    async def _send(function: Callable[..., Any], **params: Any) -> Any:
        try:
            return await asyncio.to_thread(function, **params)
        except KiteException as exc:
            # Only a 4xx proves that the order was refused. A 5xx or a timeout proves nothing.
            if 400 <= exc.code < 500:
                raise OrderRejectedError(f"{type(exc).__name__}: {exc}") from exc
            raise

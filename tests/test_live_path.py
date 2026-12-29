"""The live broker path against a fake Kite: retries, timeouts, crashes, races and square-off."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from conftest import AS_OF, BuildEngine, LiveDesk, make_request, make_ticket
from kiteconnect.exceptions import InputException, NetworkException, TokenException

from finlab_quant.adapters import OrderRejectedError, OrderStateUnknownError, PaperAdapter
from finlab_quant.approvals import ApprovalError
from finlab_quant.config import Settings
from finlab_quant.hitl_gateway import TickWatcher
from finlab_quant.schemas import ApprovedTicket, ExecutionReport

TIMEOUT = TimeoutError("read timed out")


def ticket(**kwargs: Any) -> ApprovedTicket:
    return make_ticket(mode="LIVE_HITL", **kwargs)


async def until(condition: Any, what: str) -> None:
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.005)
    pytest.fail(f"timed out waiting for {what}")


async def drive(desk: LiveDesk, approved: ApprovedTicket) -> asyncio.Task[ExecutionReport]:
    task = asyncio.create_task(desk.watcher.execute(approved))
    await until(lambda: desk.ticker.subscribed or task.done(), "subscription")
    return task


def tick(desk: LiveDesk, price: float, after: float) -> None:
    """One exchange tick ``after`` seconds past the start; the broker's price follows it."""
    desk.now[0] = AS_OF + timedelta(seconds=after)
    desk.kite.price = price
    desk.ticker.push(price, desk.now[0])


def sent(desk: LiveDesk, order_type: str) -> list[dict[str, Any]]:
    return [order for order in desk.kite.placed if order["order_type"] == order_type]


class TestOrderPayloads:
    async def test_entry_and_stop_payloads(self, live: LiveDesk) -> None:
        approved = ticket()
        await live.adapter.place_order(approved, "ENTRY", 10)
        await live.adapter.place_order(approved, "PROTECTIVE_STOP", 10)
        entry, stop = live.kite.placed
        key = approved.request.idempotency_key
        assert entry == {
            "variety": "regular", "exchange": "NSE", "tradingsymbol": "INFY",
            "transaction_type": "BUY", "quantity": 10, "product": "MIS",
            "order_type": "LIMIT", "price": 101.0, "validity": "IOC", "tag": key[:20],
        }  # fmt: skip
        assert (stop["transaction_type"], stop["order_type"], stop["trigger_price"]) == (
            "SELL", "SL-M", 95.0,
        )  # fmt: skip
        assert stop["market_protection"] == -1  # Kite rejects SL-M orders without it
        assert stop["tag"] != entry["tag"]
        assert stop["tag"].isalnum()
        assert len(stop["tag"]) == 20

    def test_idempotency_key_is_the_specified_hash(self) -> None:
        import hashlib

        request = make_request()
        expected = hashlib.sha256(b"NSE:INFY|2026-12-28|TEST|BUY").hexdigest()
        assert request.idempotency_key == expected


class TestIdempotency:
    async def test_repeated_and_concurrent_calls_send_one_order(self, live: LiveDesk) -> None:
        approved = ticket()
        ids = await asyncio.gather(
            *(live.adapter.place_order(approved, "ENTRY", 10) for _ in range(5))
        )
        assert set(ids) == {"K1"}
        assert len(live.kite.placed) == 1

    async def test_second_approval_of_the_same_trade_is_blocked(self, live: LiveDesk) -> None:
        await live.adapter.place_order(ticket(), "ENTRY", 10)
        with pytest.raises(OrderRejectedError, match="duplicate"):
            await live.adapter.place_order(ticket(), "ENTRY", 10)
        assert len(live.kite.placed) == 1

    @pytest.mark.parametrize("error", [TIMEOUT, NetworkException("gateway", code=503)])
    async def test_lost_reply_is_found_by_tag_not_resent(
        self, live: LiveDesk, error: Exception
    ) -> None:
        live.kite.faults = [("lost_reply", error)]
        assert await live.adapter.place_order(ticket(), "ENTRY", 10) == "K1"
        assert len(live.kite.placed) == 1

    async def test_unconfirmed_entry_is_reported_and_trips_the_kill_switch(
        self, live: LiveDesk
    ) -> None:
        live.kite.faults = [("drop", TIMEOUT)]
        task = await drive(live, ticket())
        tick(live, 100, 1)
        assert (await task).outcome == "ENTRY_STATE_UNKNOWN"
        assert live.kill_switch.tripped
        assert live.kite.placed == []

    async def test_broker_refusal_is_final_not_unknown(self, live: LiveDesk) -> None:
        live.kite.faults = [TokenException("Incorrect access_token", code=403)]
        task = await drive(live, ticket())
        tick(live, 100, 1)
        report = await task
        assert report.outcome == "ENTRY_REJECTED"
        assert "access_token" in report.detail
        assert not live.kill_switch.tripped


class TestDataAndModes:
    async def test_kill_switch_blocks_entries_at_the_broker_itself(self, live: LiveDesk) -> None:
        live.kill_switch.trip("test")
        with pytest.raises(OrderRejectedError, match="kill switch"):
            await live.adapter.place_order(ticket(), "ENTRY", 10)
        assert live.kite.placed == []

    async def test_the_bar_still_forming_is_dropped(self, live: LiveDesk) -> None:
        live.now[0] = AS_OF + timedelta(minutes=5)
        frame = await live.adapter.data.history("NSE:INFY")
        assert frame.index[-1] == AS_OF - timedelta(minutes=15)

    async def test_paper_mode_uses_live_prices_but_never_sends_an_order(
        self, live: LiveDesk
    ) -> None:
        settings = Settings(_env_file=None)
        paper = PaperAdapter(
            live.adapter.data,
            settings=settings,
            store=live.store,
            approvers=live.adapter._approvers,
            kill_switch=live.kill_switch,
            audit=live.adapter._audit,
        )
        live.watcher = TickWatcher(paper, live.watcher._risk, live.adapter._audit, settings)
        task = await drive(live, make_ticket(mode="PAPER"))
        tick(live, 100, 1)
        await asyncio.sleep(0.02)
        tick(live, 113.5, 2)
        assert (await task).outcome == "TARGET_HIT"
        assert (live.kite.placed, live.kite.modified) == ([], [])


class TestPositionManagement:
    async def test_target_exit_modifies_the_stop_and_never_sends_a_second_sell(
        self, live: LiveDesk
    ) -> None:
        task = await drive(live, ticket())
        tick(live, 100, 1)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        tick(live, 113.5, 2)
        report = await task
        assert (report.outcome, report.entry_price, report.exit_price) == (
            "TARGET_HIT", 100.0, 113.5,
        )  # fmt: skip
        assert report.gross_pnl == pytest.approx(135.0)
        assert [o["transaction_type"] for o in live.kite.placed] == ["BUY", "SELL"]
        assert live.kite.modified[0]["order_type"] == "MARKET"

    async def test_exchange_fills_the_stop_without_our_help(self, live: LiveDesk) -> None:
        task = await drive(live, ticket())
        tick(live, 100, 1)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        live.kite.price = 94.5
        live.kite.fill("K2")
        live.ticker.on_order_update(live.ticker, live.kite._get("K2"))
        tick(live, 94.5, 2)
        report = await task
        assert (report.outcome, report.exit_price) == ("STOP_LOSS_HIT", 94.5)
        assert live.kite.modified == []

    async def test_stop_that_does_not_fill_is_forced_after_a_grace_period(
        self, live: LiveDesk
    ) -> None:
        task = await drive(live, ticket())
        tick(live, 100, 1)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        tick(live, 94, 2)
        await asyncio.sleep(0.05)
        assert live.kite.modified == []  # still inside the grace period
        tick(live, 93, 6)
        assert (await task).exit_price == 93.0

    async def test_partial_fill_is_protected_at_its_real_size(self, live: LiveDesk) -> None:
        live.kite.entry_fill = 4
        task = await drive(live, ticket())
        tick(live, 100, 1)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        assert sent(live, "SL-M")[0]["quantity"] == 4
        tick(live, 114, 2)
        assert (await task).quantity == 4

    async def test_unfilled_entry_ends_the_ticket(self, live: LiveDesk) -> None:
        live.kite.entry_fill = 0
        task = await drive(live, ticket())
        tick(live, 100, 1)
        assert (await task).outcome == "NOT_FILLED"
        assert len(live.kite.placed) == 1

    async def test_rejected_stop_means_immediate_market_exit(self, live: LiveDesk) -> None:
        live.kite.refuse["SL-M"] = InputException("trigger price", code=400)
        task = await drive(live, ticket())
        tick(live, 100, 1)
        report = await task
        assert report.outcome == "EMERGENCY_EXITED"
        assert sent(live, "MARKET")[0]["quantity"] == 10

    async def test_position_that_cannot_be_closed_raises_the_alarm(self, live: LiveDesk) -> None:
        live.kite.refuse = {
            kind: InputException("blocked", code=400) for kind in ("SL-M", "MARKET")
        }
        task = await drive(live, ticket())
        tick(live, 100, 1)
        assert (await task).outcome == "UNPROTECTED_POSITION"
        assert "UNPROTECTED" in (live.kill_switch.reason or "")

    async def test_unconfirmed_stop_closes_the_position_and_warns_about_a_leftover(
        self, live: LiveDesk
    ) -> None:
        live.kite.faults = [None, *[("drop", TIMEOUT)] * 3]
        task = await drive(live, ticket())
        tick(live, 100, 1)
        assert (await task).outcome == "EMERGENCY_EXITED"
        assert "leftover stop" in (live.kill_switch.reason or "")

    async def test_order_book_outage_while_placing_the_stop_is_survived(
        self, live: LiveDesk, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The retry looks the tag up first; that lookup failing must not strand the position."""
        live.kite.faults = [None, ("lost_reply", TIMEOUT)]
        real, failures = live.kite.orders, iter([TIMEOUT] * 3)

        def flaky() -> Any:
            if (error := next(failures, None)) is not None:
                raise error
            return real()

        monkeypatch.setattr(live.kite, "orders", flaky)
        approved = ticket()
        task = await drive(live, approved)
        tick(live, 100, 1)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        await until(
            lambda: live.adapter.recorded_order(approved, "PROTECTIVE_STOP"), "stop confirmation"
        )
        tick(live, 114, 2)
        assert (await task).outcome == "TARGET_HIT"
        assert len(sent(live, "SL-M")) == 1

    async def test_square_off_happens_even_without_ticks(self, live: LiveDesk) -> None:
        task = await drive(live, ticket())
        tick(live, 100, 1)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        live.now[0] = AS_OF.replace(hour=15, minute=5)  # the feed is silent; heartbeats are not
        assert (await task).outcome == "SQUARED_OFF"

    async def test_entry_window_closes(self, live: LiveDesk) -> None:
        task = await drive(live, ticket())
        live.now[0] = AS_OF.replace(hour=14, minute=45)
        assert (await task).outcome == "EXPIRED_NO_ENTRY"
        assert live.kite.placed == []

    async def test_stale_tick_does_not_trigger_an_entry(self, live: LiveDesk) -> None:
        task = await drive(live, ticket())
        live.now[0] = AS_OF + timedelta(seconds=60)
        live.ticker.push(100, AS_OF)
        await asyncio.sleep(0.05)
        assert live.kite.placed == []
        task.cancel()

    async def test_lost_socket_falls_back_to_polling(self, live: LiveDesk) -> None:
        task = await drive(live, ticket())
        tick(live, 100, 1)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        live.kite.price = 113.0
        live.ticker.on_noreconnect(live.ticker)
        assert (await task).outcome == "TARGET_HIT"

    async def test_live_loss_trips_the_kill_switch_while_watching(self, live: LiveDesk) -> None:
        live.kite.m2m = -20_000.0
        task = await drive(live, ticket())
        tick(live, 105, 1)
        await until(lambda: live.kill_switch.tripped, "kill switch")
        tick(live, 100, 2)
        assert (await task).outcome == "DISARMED_BY_KILL_SWITCH"
        assert live.kite.placed == []


class TestCrashRecovery:
    async def test_position_opened_just_before_a_crash_is_protected_on_restart(
        self, live: LiveDesk, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        approved = ticket()

        def crash(*_: Any, **__: Any) -> str:
            raise SystemExit("power cut")  # the order went out, but nothing was recorded after

        with monkeypatch.context() as patch:
            patch.setattr(live.adapter, "_accept", crash)
            with pytest.raises(SystemExit):
                await live.adapter.place_order(approved, "ENTRY", 10)
        assert live.store.one("SELECT status FROM orders")["status"] == "INTENT"  # type: ignore[index]

        live.kill_switch.trip("tripped meanwhile")  # must not stop us protecting the position
        task = await drive(live, approved)
        await until(lambda: sent(live, "SL-M"), "protective stop")
        tick(live, 113, 5)
        assert (await task).outcome == "TARGET_HIT"
        assert len(sent(live, "LIMIT")) == 1

    async def test_order_that_never_arrived_can_be_sent_later(self, live: LiveDesk) -> None:
        approved = ticket()
        live.kite.faults = [("drop", TIMEOUT)]
        with pytest.raises(OrderStateUnknownError):
            await live.adapter.place_order(approved, "ENTRY", 10)
        assert await live.adapter.resolve_order(approved, "ENTRY") is None
        assert await live.adapter.place_order(approved, "ENTRY", 10) == "K1"

    async def test_recover_finishes_a_ticket_that_died_after_approval(
        self, build: BuildEngine
    ) -> None:
        engine = build()
        [proposal] = await engine.supervisor.run_cycle(["NSE:INFY"])
        engine.gateway.record(engine.sign(proposal))  # then the process dies before resuming
        restarted = build()
        assert [p.proposal_id for p in restarted.gateway.unfinished()] == [proposal.proposal_id]
        report = await restarted.supervisor.recover(proposal.proposal_id)
        assert report is not None
        assert report.entry_price is not None
        assert restarted.gateway.unfinished() == []

    async def test_two_processes_cannot_run_the_same_ticket(self, build: BuildEngine) -> None:
        engine = build()
        [proposal] = await engine.supervisor.run_cycle(["NSE:INFY"])
        engine.gateway.record(engine.sign(proposal))
        with (
            engine.gateway.exclusive(proposal.proposal_id),
            pytest.raises(ApprovalError, match="handled elsewhere"),
        ):
            await build().supervisor.recover(proposal.proposal_id)
        assert engine.orders() == []

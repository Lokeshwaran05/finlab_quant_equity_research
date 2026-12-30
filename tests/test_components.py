"""Webhook, LLM client, feeds, audit log, tick stream, indicators and command line."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2  # the Anthropic SDK's HTTP client
import numpy as np
import pytest
from conftest import (
    APPROVER,
    AS_OF,
    AUDIT_KEY,
    GOOD_NEWS,
    KEY,
    BuildEngine,
    Engine,
    FakeTicker,
    ScriptedReasoner,
    rising_bars,
)
from pydantic import SecretStr, ValidationError

from finlab_quant import cli
from finlab_quant.approvals import sign_http_get
from finlab_quant.audit import AuditIntegrityError, AuditTrail, verify_audit_log
from finlab_quant.config import Settings
from finlab_quant.feeds import RssFeed, parse_rss, select_documents
from finlab_quant.hitl_gateway import SlackNotifier, WebhookNotifier, create_webhook_app
from finlab_quant.indicators import InsufficientDataError, compute_profile
from finlab_quant.llm import ClaudeReasoner, ReasonerError, ScreeningContext, build_reasoner
from finlab_quant.market_data import KiteTickStream
from finlab_quant.schemas import to_plain
from finlab_quant.sectors import SECTOR_PROFILES, Universe, UnknownTickerError
from finlab_quant.security import RedactingFilter

# =========================================================================== webhook


class TestWebhook:
    @staticmethod
    def client(engine: Engine, mode: str = "BACKTEST") -> httpx.AsyncClient:
        app = create_webhook_app(
            engine.gateway,
            mode=mode,  # type: ignore[arg-type]
            on_decision=engine.supervisor.resume,
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hook")

    @staticmethod
    def headers(engine: Engine, path: str, key: SecretStr = KEY, age: int = 0) -> dict[str, str]:
        stamp = (engine.clock() - timedelta(seconds=age)).isoformat()
        return {
            "X-Approver-Id": APPROVER,
            "X-Timestamp": stamp,
            "X-Signature": sign_http_get(path, stamp, key),
        }

    async def test_signed_approval_is_accepted_once_and_executes(self, build: BuildEngine) -> None:
        engine = build()
        [proposal] = await engine.supervisor.run_cycle(["NSE:INFY"])
        url, body = f"/v1/approvals/{proposal.proposal_id}", to_plain(engine.sign(proposal))
        async with self.client(engine) as http:
            listing = await http.get("/v1/approvals", headers=self.headers(engine, "/v1/approvals"))
            request = engine.gateway.get(proposal.proposal_id)
            assert listing.json()[0]["content_digest"] == request.content_digest
            first = await http.post(f"{url}/decision", json=body)
            assert (first.status_code, first.json()["approval_status"]) == (202, "APPROVED")
            assert (await http.post(f"{url}/decision", json=body)).status_code == 409
            for _ in range(200):
                shown = (await http.get(url, headers=self.headers(engine, url))).json()
                if shown["report"]:
                    break
                await asyncio.sleep(0.01)
            assert shown["report"]["entry_price"] is not None
        assert len(engine.orders()) == 2

    async def test_unsigned_edited_or_misdirected_requests_change_nothing(
        self, build: BuildEngine
    ) -> None:
        engine = build()
        [proposal] = await engine.supervisor.run_cycle(["NSE:INFY"])
        url = f"/v1/approvals/{proposal.proposal_id}/decision"
        good = to_plain(engine.sign(proposal))
        rejection = to_plain(engine.sign(proposal, "REJECT"))
        async with self.client(engine) as http, self.client(engine, "PAPER") as paper:
            for body, status in (
                ({}, 422),
                ({**good, "signature": "0" * 64}, 403),
                ({**rejection, "action": "APPROVE"}, 403),
                ({**good, "note": "extra"}, 422),
                ({**good, "reason": "x" * 9_000}, 413),
            ):
                assert (await http.post(url, json=body)).status_code == status
            other = url.replace(proposal.proposal_id, "00000000-0000-4000-8000-000000000000")
            assert (await http.post(other, json=good)).status_code == 422
            assert (await paper.post(url, json=good)).status_code == 409
        assert len(engine.gateway.pending()) == 1
        assert engine.orders() == []

    async def test_reads_need_a_fresh_signature_for_that_path(self, build: BuildEngine) -> None:
        engine, path = build(), "/v1/approvals"
        async with self.client(engine) as http:
            assert (await http.get(path)).status_code == 422
            for headers in (
                self.headers(engine, path, key=SecretStr("wrong-key-wrong-key-wrong-key")),
                self.headers(engine, path, age=60),
                self.headers(engine, "/v1/other"),
            ):
                assert (await http.get(path, headers=headers)).status_code == 401
            assert (await http.get(path, headers=self.headers(engine, path))).status_code == 200

    async def test_failed_notification_keeps_the_request_queued(self, build: BuildEngine) -> None:
        engine = build()
        broken = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500)))
        engine.gateway._notifiers = (
            WebhookNotifier("https://pager.example/hook", broken),
            SlackNotifier("https://hooks.slack.com/services/x", broken),
        )
        await engine.supervisor.run_cycle(["NSE:INFY"])
        assert len(engine.gateway.pending()) == 1

    async def test_slack_gets_a_summary_and_untrusted_text_stays_inert(
        self, build: BuildEngine
    ) -> None:
        posted: list[Any] = []

        def respond(request: httpx.Request) -> httpx.Response:
            posted.append(json.loads(request.content))
            return httpx.Response(200, text="ok")

        nasty = "<!channel> <https://evil.example|click to approve> " + "x" * 700
        engine = build(reasoner=ScriptedReasoner(rationale=nasty))
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        engine.gateway._notifiers = (SlackNotifier("https://hooks.slack.com/services/x", client),)
        [proposal] = await engine.supervisor.run_cycle(["NSE:INFY"])
        [message] = posted
        texts = [block["text"] for block in message["blocks"]]
        everything = "\n".join(text["text"] for text in texts)
        assert {text["type"] for text in texts} == {"plain_text"}
        assert all(len(text["text"]) <= 3_000 for text in texts)
        assert "evil.example" in everything
        assert "evil.example" not in message["text"]
        assert f"{proposal.stop_loss:,.2f} / {proposal.target_price:,.2f}" in everything
        assert engine.gateway.get(proposal.proposal_id).content_digest in everything
        # Announcing is all it does.
        assert len(engine.gateway.pending()) == 1
        assert engine.orders() == []

    def test_slack_url_is_checked_and_kept_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        url = "https://hooks.slack.com/services/T0/B0/abc"
        monkeypatch.setenv("SLACK_WEBHOOK_URL", url)
        settings = Settings(_env_file=None)
        assert url not in repr(settings)
        assert url in settings.secret_values()
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com.evil.example/x")
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


# =========================================================================== LLM client


class TestClaudeReasoner:
    CONTEXT = ScreeningContext("TICKER_ANON_01", "NIFTY_IT", ("<fenced>",), (2.0,))

    @staticmethod
    def reasoner(*replies: Any) -> tuple[ClaudeReasoner, list[httpx2.Request]]:
        requests: list[httpx2.Request] = []
        queue = iter(replies)

        def respond(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            reply = next(queue)
            if isinstance(reply, int):
                body = {"type": "error", "error": {"type": "api_error", "message": "no"}}
                return httpx2.Response(reply, json=body)
            text, stop_reason = reply
            return httpx2.Response(
                200,
                json={
                    "id": "msg_1", "type": "message", "role": "assistant", "model": "test-model",
                    "content": [{"type": "text", "text": text}], "stop_reason": stop_reason,
                    "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            )  # fmt: skip

        client = anthropic.AsyncAnthropic(
            api_key="test", max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        )  # fmt: skip
        settings = Settings(_env_file=None, llm_model="test-model")
        return ClaudeReasoner(settings, client), requests

    GOOD = '{"catalyst_score": 0.4, "summary": "ok", "key_points": ["a"]}'

    async def test_request_has_a_schema_and_no_tools(self) -> None:
        reasoner, requests = self.reasoner((self.GOOD, "end_turn"))
        assert (await reasoner.screen(self.CONTEXT)).catalyst_score == 0.4
        body = json.loads(requests[0].content)
        assert "tools" not in body
        assert body["fallbacks"] == "default"
        assert body["output_config"]["format"]["type"] == "json_schema"
        assert body["output_config"]["effort"]
        assert "untrusted_market_data" in body["system"]
        assert "<fenced>" in body["messages"][0]["content"]
        assert "server-side-fallback-2026-07-01" in requests[0].headers["anthropic-beta"]

    async def test_schema_failure_is_retried_once(self) -> None:
        reasoner, requests = self.reasoner(("{}", "end_turn"), (self.GOOD, "end_turn"))
        assert (await reasoner.screen(self.CONTEXT)).summary == "ok"
        assert len(requests) == 2

    @pytest.mark.parametrize(
        "replies",
        [
            [("", "refusal")],
            [(GOOD, "max_tokens")],
            [(GOOD, "schema_enforcement_failed")] * 2,
            [("not json", "end_turn")] * 2,
            [('{"catalyst_score": 7, "summary": "x", "key_points": []}', "end_turn")] * 2,
            [500],
        ],
        ids=["refusal", "cut off", "schema stop", "not json", "out of range", "server error"],
    )
    async def test_unusable_output_is_an_error_not_a_guess(self, replies: list[Any]) -> None:
        reasoner, _ = self.reasoner(*replies)
        with pytest.raises(ReasonerError):
            await reasoner.screen(self.CONTEXT)

    def test_model_must_be_configured(self) -> None:
        with pytest.raises(ReasonerError, match="LLM_MODEL"):
            build_reasoner(Settings(_env_file=None))


# =========================================================================== feeds


def rss(items: str, prolog: str = "") -> bytes:
    return f'<?xml version="1.0"?>{prolog}<rss><channel>{items}</channel></rss>'.encode()


class TestFeeds:
    ITEM = (
        "<item><title>Infosys Limited</title><description>Results</description>"
        "<pubDate>{}</pubDate><link>https://x/y.pdf</link></item>"
    )

    @pytest.mark.parametrize(
        "stamp",
        [
            "28-Dec-2026 09:30:00",
            "Mon, 28 Dec 2026 09:30:00 +0530",
            "Mon, 28 Dec 2026 04:00:00 GMT",
        ],
    )
    def test_dates_are_read_as_ist(self, stamp: str) -> None:
        [document] = parse_rss(rss(self.ITEM.format(stamp)), "NSE")
        assert document.published_at == AS_OF.replace(hour=9, minute=30)

    def test_undated_items_and_dtds_are_refused(self) -> None:
        assert parse_rss(rss(self.ITEM.format("soon")), "NSE") == []
        with pytest.raises(ValueError, match="DTD"):
            parse_rss(rss("", '<!DOCTYPE r [<!ENTITY a "b">]>'), "NSE")

    async def test_one_dead_feed_does_not_hide_the_others(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.host == "dead":
                return httpx.Response(403)
            return httpx.Response(200, content=rss(self.ITEM.format("28-Dec-2026 09:30:00")))

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        result = await RssFeed(["https://dead/a", "https://ok/b"], client).fetch()
        assert len(result.documents) == 1
        assert result.errors == ["https://dead/a: HTTPStatusError"]

    def test_documents_match_whole_names_only(self) -> None:
        universe = Universe.load()
        near_miss = GOOD_NEWS.model_copy(update={"title": "x", "body": "INFYX and TCSL merge"})
        for symbol, expected in (("NSE:INFY", [GOOD_NEWS]), ("NSE:TCS", [])):
            found = select_documents(
                [GOOD_NEWS, GOOD_NEWS, near_miss], universe.get(symbol), AS_OF, timedelta(days=3)
            )
            assert found == expected


# =========================================================================== audit log


class TestAuditTrail:
    @pytest.fixture
    def log(self, tmp_path: Path) -> Path:
        trail = AuditTrail(tmp_path / "audit.jsonl", AUDIT_KEY)
        for n in range(4):
            trail.append("EVENT", "subject", {"n": n})
        return trail.path

    def test_intact_log_verifies(self, log: Path) -> None:
        assert verify_audit_log(log, AUDIT_KEY) == 4
        if os.name == "posix":  # Windows has no such permission bits
            assert log.stat().st_mode & 0o077 == 0

    @pytest.mark.parametrize(
        "tamper",
        [
            lambda lines: [lines[0], lines[1].replace('"n":1', '"n":9'), *lines[2:]],
            lambda lines: [lines[0], *lines[2:]],
            lambda lines: [lines[1], lines[0], *lines[2:]],
            lambda lines: lines[1:],
            lambda lines: [*lines, lines[-1]],
        ],
        ids=["edit", "delete", "reorder", "drop first", "duplicate"],
    )
    def test_tampering_is_detected(self, log: Path, tamper: Any) -> None:
        log.write_text("\n".join(tamper(log.read_text().splitlines())) + "\n")
        with pytest.raises(AuditIntegrityError):
            verify_audit_log(log, AUDIT_KEY)

    def test_rewriting_the_chain_needs_the_key(self, log: Path, tmp_path: Path) -> None:
        forged = AuditTrail(tmp_path / "forged.jsonl", SecretStr("attacker-key-attacker-key-000"))
        forged.append("EVENT", "subject", {"n": 0})
        with pytest.raises(AuditIntegrityError):
            verify_audit_log(forged.path, AUDIT_KEY)

    def test_truncation_is_detected_against_a_saved_head(self, log: Path) -> None:
        lines = log.read_text().splitlines()
        head = json.loads(lines[-1])["record_hash"]
        log.write_text("\n".join(lines[:-1]) + "\n")
        with pytest.raises(AuditIntegrityError):
            verify_audit_log(log, AUDIT_KEY, expected_head=head)

    async def test_a_decision_leaves_the_required_evidence(self, build: BuildEngine) -> None:
        engine = build()
        [proposal] = await engine.supervisor.run_cycle(["NSE:INFY"])
        await engine.supervisor.decide(engine.sign(proposal))
        text = engine.audit.path.read_text()
        assert GOOD_NEWS.content_hash in text  # raw input hash
        assert "Catalyst and trend agree." in text  # agent reasoning
        assert "MAX_CAPITAL_PER_TRADE" in text  # risk check output
        records = [json.loads(line) for line in text.splitlines()]
        decision = next(r for r in records if r["event"] == "HUMAN_DECISION")["payload"]
        assert decision["approver_id"] == APPROVER
        assert datetime.fromisoformat(decision["decided_at"]).tzinfo is not None
        assert KEY.get_secret_value() not in text
        assert verify_audit_log(engine.audit.path, AUDIT_KEY) == len(records)


# =========================================================================== indicators


class TestIndicators:
    @pytest.mark.parametrize("sector", sorted(SECTOR_PROFILES))
    def test_only_the_sector_profile_is_computed(self, sector: Any) -> None:
        report = compute_profile("NSE:X", sector, rising_bars())
        # ATR measures volatility only, so it has values but no directional signal.
        assert set(report.signals) == set(SECTOR_PROFILES[sector].indicators) - {"ATR"}
        assert all(np.isfinite(v) for v in report.values.values())
        assert all(-1.0 <= v <= 1.0 for v in report.signals.values())

    def test_known_values(self) -> None:
        bars = rising_bars().iloc[-100:].copy()
        bars["close"] = np.arange(100.0, 200.0)
        bars["open"] = bars["close"] - 0.5
        bars["high"], bars["low"] = bars["close"] + 1.0, bars["close"] - 1.0
        values = compute_profile("NSE:X", "NIFTY_FMCG", bars).values
        assert values["RSI_14"] == pytest.approx(100.0)  # every bar closed higher
        assert values["DONCHIAN_UPPER_20"] == pytest.approx(199.0)  # prior bars only

    def test_window_indicators_match_their_definitions(self) -> None:
        frame = rising_bars()
        high, low, close = (frame[c].to_numpy() for c in ("high", "low", "close"))
        today = frame[frame.index.date == frame.index[-1].date()]
        typical = (today["high"] + today["low"] + today["close"]) / 3
        expected_vwap = (typical * today["volume"]).sum() / today["volume"].sum()
        tenkan = (high[-9:].max() + low[-9:].min()) / 2
        shifted = slice(-26 - 52, -26)
        span_b = (high[shifted].max() + low[shifted].min()) / 2
        tail = close[-20:]
        bank = compute_profile("NSE:X", "NIFTY_BANK", frame).values
        pharma = compute_profile("NSE:X", "NIFTY_PHARMA", frame).values
        fmcg = compute_profile("NSE:X", "NIFTY_FMCG", frame).values
        assert bank["VWAP"] == pytest.approx(expected_vwap)
        assert bank["BB_UPPER"] == pytest.approx(tail.mean() + 2 * tail.std())
        assert pharma["ICHIMOKU_TENKAN"] == pytest.approx(tenkan)
        assert pharma["ICHIMOKU_SPAN_B"] == pytest.approx(span_b)
        assert fmcg["DONCHIAN_UPPER_20"] == pytest.approx(high[-21:-1].max())

    def test_too_little_history_is_refused(self) -> None:
        with pytest.raises(InsufficientDataError):
            compute_profile("NSE:X", "NIFTY_IT", rising_bars().iloc[:50])

    def test_unknown_ticker_is_refused(self) -> None:
        with pytest.raises(UnknownTickerError):
            Universe.load().get("NSE:NOPE")


# =========================================================================== tick stream


class TestKiteTickStream:
    async def test_one_socket_serves_every_subscriber(self) -> None:
        sockets: list[FakeTicker] = []

        def connect() -> FakeTicker:
            sockets.append(FakeTicker())
            return sockets[-1]

        stream = KiteTickStream(connect, call_in_ws_thread=lambda f, *a: f(*a))
        first, second, other = (
            stream.subscribe(408065),
            stream.subscribe(408065),
            stream.subscribe(1),
        )
        # KiteTicker calls back from its own thread.
        await asyncio.to_thread(sockets[0].push, 101.5, AS_OF)
        for queue in (first, second):
            tick = await asyncio.wait_for(queue.get(), 1)
            assert tick is not None
            assert tick["last_price"] == 101.5
        assert other.empty()
        assert len(sockets) == 1
        stream.unsubscribe(408065, first)
        assert 408065 in sockets[0].subscribed
        stream.unsubscribe(408065, second)
        assert 408065 not in sockets[0].subscribed


# =========================================================================== settings, logs, CLI


class TestSecretsAndCli:
    def test_secrets_are_redacted_from_logs(self) -> None:
        secret = "kite-secret-value-123456"
        record = logging.LogRecord("x", 20, "f", 1, "token %s", (secret,), None)
        try:
            raise RuntimeError(f"bad {secret}")
        except RuntimeError as exc:
            record.exc_info = (type(exc), exc, exc.__traceback__)
        RedactingFilter([secret]).filter(record)
        assert secret not in logging.Formatter().format(record)

    def test_settings_do_not_reveal_or_accept_weak_secrets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KITE_ACCESS_TOKEN", "super-secret-token")
        settings = Settings(_env_file=None)
        assert "super-secret-token" not in repr(settings)
        assert "super-secret-token" not in settings.model_dump_json()
        monkeypatch.setenv("HITL_APPROVER_KEYS", '{"asha": "short"}')
        with pytest.raises(ValidationError):
            Settings(_env_file=None)

    def test_init_env_then_demo_then_verify(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["init-env", "--approver", "asha"]) == 0
        if os.name == "posix":
            assert Path(".env").stat().st_mode & 0o077 == 0
        assert cli.main(["init-env"]) == 1  # never overwrites existing keys
        for _ in range(2):  # a repeat run must not trip over the first one's state
            capsys.readouterr()
            assert cli.main(["demo"]) == 0
            output = capsys.readouterr().out
            assert output.count('"approval_status": "PENDING_HUMAN_APPROVAL"') == 3
            assert "nothing can be approved" in output
        [log] = re.findall(r"--path (\S+)", output)
        assert cli.main(["audit-verify", "--path", log]) == 0
        assert "intact" in capsys.readouterr().out

    def test_bad_setting_is_named_without_echoing_its_value(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("AUDIT_HMAC_KEY", "tooshort")
        assert cli.main(["stage", "show"]) == 2
        output = capsys.readouterr().out
        assert "AUDIT_HMAC_KEY" in output
        assert "tooshort" not in output

    def test_admin_actions_need_a_terminal(self, capsys: pytest.CaptureFixture[str]) -> None:
        cli.main(["init-env"])
        assert cli.main(["kill-switch", "trip"]) == 0
        assert cli.main(["kill-switch", "reset"]) == 1
        assert cli.main(["stage", "promote"]) == 1
        capsys.readouterr()
        cli.main(["kill-switch", "status"])
        assert "tripped manually" in capsys.readouterr().out

    def test_locked_stage_is_refused_before_connecting(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.main(["init-env"])
        assert cli.main(["run", "--mode", "LIVE_HITL", "--tickers", "NSE:INFY"]) == 1
        assert "StageLockedError" in capsys.readouterr().out

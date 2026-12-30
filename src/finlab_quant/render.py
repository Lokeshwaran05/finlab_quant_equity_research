"""Terminal rendering. All text is printed literally: LLM or feed text gets no markup."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import pandas as pd
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .indicators import signal_strength
from .schemas import ApprovalRequest, ExecutionReport, TradeProposal, to_plain
from .security import sanitize
from .strategy_test import summarise, verdict

_DECISION_STYLE = {"BUY": "bold green", "SELL": "bold red", "HOLD": "dim"}


def _plain(text: str) -> Text:
    """Collapse whitespace and strip control codes so untrusted text cannot fake the UI."""
    return Text(" ".join(sanitize(text).split()))


def _lean(request: ApprovalRequest) -> str:
    if not request.signals:
        return "n/a"
    return signal_strength(request.signals.values()).text


def proposals_table(proposals: Sequence[TradeProposal]) -> Table:
    """Two-line cells, so that no price is ever truncated on an 80-column terminal."""
    modes = ", ".join(dict.fromkeys(p.execution_mode for p in proposals)) or "none"
    table = Table(
        title=f"Trade proposals ({modes})",
        title_justify="left",
        header_style="bold",
        show_lines=True,
    )
    table.add_column("Ticker\nSector", no_wrap=True)
    table.add_column("Decision\nConfidence", no_wrap=True)
    for column in ("Entry low\nEntry high", "Stop\nTarget", "Qty"):
        table.add_column(column, justify="right", no_wrap=True)
    table.add_column("Risk", no_wrap=True)
    table.add_column("Status")
    for p in proposals:
        hold = p.decision == "HOLD"
        low, high = p.entry_price_range
        table.add_row(
            f"{p.ticker}\n{p.sector}",
            Text(f"{p.decision}\n{p.confidence_score:.2f}", style=_DECISION_STYLE[p.decision]),
            "-" if hold else f"{low:,.2f}\n{high:,.2f}",
            "-" if hold else f"{p.stop_loss:,.2f}\n{p.target_price:,.2f}",
            "-" if hold else str(p.suggested_qty),
            "pass" if p.risk_checks_passed else "FAIL",
            p.approval_status.replace("_", " "),
        )
    return table


def proposals_json(proposals: Sequence[TradeProposal]) -> str:
    return json.dumps([to_plain(p) for p in proposals], indent=2, ensure_ascii=False)


def _market_line(request: ApprovalRequest) -> str:
    return ", ".join(f"{k} {v:+.2f}" for k, v in request.market_signals.items())


def approval_panel(request: ApprovalRequest) -> Panel:
    p, bounds = request.proposal, request.bounds
    live = p.execution_mode == "LIVE_HITL"
    low, high = bounds.entry_zone
    worst_entry = high if p.decision == "BUY" else low
    at_risk = bounds.quantity * abs(worst_entry - bounds.stop_loss)
    facts = Table.grid(padding=(0, 2))
    facts.add_column(style="dim", no_wrap=True)
    facts.add_column()
    rows: list[tuple[str, RenderableType]] = [
        ("Mode", Text(p.execution_mode, style="bold red" if live else "")),
        ("Decision", Text(f"{p.decision} {bounds.quantity} x {p.ticker}", style="bold")),
        ("Entry zone", f"{low:,.2f} - {high:,.2f} ({bounds.order_type} IOC, {bounds.product})"),
        ("Stop / target", f"{bounds.stop_loss:,.2f} / {bounds.target_price:,.2f}"),
        ("Capital", f"INR {bounds.quantity * high:,.2f}"),
        ("Loss at stop", f"INR {at_risk:,.2f} (a price gap can make it larger)"),
        ("Confidence", f"{p.confidence_score:.2f}"),
        ("Strategy", p.algo_strategy),
        ("Fundamentals", _plain(p.fundamental_summary)),
        ("Rationale", _plain(request.rationale)),
        ("Indicator lean", _lean(request)),
        ("Signals", ", ".join(f"{k} {v:+.2f}" for k, v in request.signals.items())),
        ("Indicators", ", ".join(f"{k}={v:,.2f}" for k, v in p.indicator_values.items())),
        ("Proposal", p.proposal_id),
        ("Digest", Text(request.content_digest, overflow="fold")),
        ("Expires", f"{request.expires_at:%Y-%m-%d %H:%M:%S %Z}"),
    ]
    if request.market_signals:
        rows.insert(-4, ("Market (prev. day)", _market_line(request)))
    for label, value in rows:
        facts.add_row(label, value)
    checks = Table(title="Risk checks", title_justify="left", show_header=False, box=None)
    for check in request.risk_report.checks:
        verdict = "FAIL" if not check.passed else "WARN" if check.warning else "pass"
        checks.add_row(verdict, check.name, _plain(check.detail))
    parts: list[RenderableType] = [facts, Text(), checks]
    if request.security_flags:
        warning = "Security flags: " + "; ".join(request.security_flags)
        parts += [Text(), Text(" ".join(sanitize(warning).split()), style="bold yellow")]
    company = " ".join(sanitize(p.company_name).split())
    return Panel(Group(*parts), title=Text(f"Approval required: {company}"), title_align="left")


def slack_message(request: ApprovalRequest) -> dict[str, Any]:
    """Slack Block Kit summary of an approval request.

    LLM and feed text goes only into ``plain_text`` objects, where Slack does not expand
    mentions or links. The top-level ``text`` is parsed as markup, so it holds no such text.
    """
    p, bounds = request.proposal, request.bounds
    low, high = bounds.entry_zone
    worst_entry = high if p.decision == "BUY" else low
    at_risk = bounds.quantity * abs(worst_entry - bounds.stop_loss)
    title = f"[{p.execution_mode}] {p.decision} {bounds.quantity} x {p.ticker}"

    def section(text: str) -> dict[str, Any]:
        clean = sanitize(text)
        if len(clean) > 2_900:  # Slack rejects a section over 3,000 characters
            clean = clean[:2_900] + "... (cut; full text in the review command)"
        return {"type": "section", "text": {"type": "plain_text", "text": clean, "emoji": False}}

    checks = request.risk_report.checks
    failed = [check.name for check in checks if not check.passed]
    risk = f"FAILED: {', '.join(failed)}" if failed else f"all {len(checks)} passed"
    risk += "".join(f"\nWARNING {c.name}: {c.detail}" for c in checks if c.passed and c.warning)
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": title, "emoji": False}},
        section(
            f"Entry zone: {low:,.2f} - {high:,.2f}\n"
            f"Stop / target: {bounds.stop_loss:,.2f} / {bounds.target_price:,.2f}\n"
            f"Capital: INR {bounds.quantity * high:,.2f}\n"
            f"Loss at stop: INR {at_risk:,.2f} (a price gap can make it larger)\n"
            f"Confidence: {p.confidence_score:.2f}\n"
            f"Indicator lean: {_lean(request)}\n"
            f"Risk checks: {risk}"
        ),
        section(f"Fundamentals: {p.fundamental_summary}"),
        section(f"Rationale: {request.rationale}"),
    ]
    if request.market_signals:
        blocks.append(section(f"Market (previous session): {_market_line(request)}"))
    if request.security_flags:
        blocks.append(section("Security flags: " + "; ".join(request.security_flags)))
    blocks.append(
        section(
            f"Expires: {request.expires_at:%Y-%m-%d %H:%M:%S %Z}\n"
            f"Proposal: {p.proposal_id}\n"
            f"Digest: {request.content_digest}\n"
            "Replies here do nothing. To decide, run: finlab-quant review"
        )
    )
    return {"text": f"Approval required: {title}", "blocks": blocks}


def report_line(report: ExecutionReport) -> str:
    line = f"{report.ticker}: {report.outcome}"
    if report.entry_price is not None and report.exit_price is not None:
        line += f"  {report.quantity} @ {report.entry_price:,.2f} -> {report.exit_price:,.2f}"
        line += f"  gross P&L INR {report.gross_pnl:,.2f}"
    return f"{line}  {report.detail}".rstrip()


def strategy_table(results: Mapping[str, pd.DataFrame]) -> Table:
    table = Table(title="Average result of a trade, percent of the money in it, after costs")
    for heading in ("Strategy", "Trades", "Won", "Win", "Loss", "Average", "Likely between",
                    "Against market", "Half 1", "Half 2", "Reading"):  # fmt: skip
        table.add_column(heading, justify="left" if heading in ("Strategy", "Reading") else "right")
    for name, trades in results.items():
        s = summarise(trades)
        table.add_row(
            name, f"{s.trades:,}", f"{s.won:.0f}%", f"{s.average_win:+.2f}",
            f"{s.average_loss:+.2f}", f"{s.average:+.2f}", f"{s.low:+.2f} to {s.high:+.2f}",
            f"{s.against_market:+.2f}", f"{s.first_half:+.2f}", f"{s.second_half:+.2f}",
            verdict(s),
        )  # fmt: skip
    return table

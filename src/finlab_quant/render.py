"""Terminal rendering. All text is printed literally: LLM or feed text gets no markup."""

from __future__ import annotations

import json
from collections.abc import Sequence

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .schemas import ApprovalRequest, ExecutionReport, TradeProposal, to_plain
from .security import sanitize

_DECISION_STYLE = {"BUY": "bold green", "SELL": "bold red", "HOLD": "dim"}


def _plain(text: str) -> Text:
    """Collapse whitespace and strip control codes so untrusted text cannot fake the UI."""
    return Text(" ".join(sanitize(text).split()))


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
        ("Signals", ", ".join(f"{k} {v:+.2f}" for k, v in request.signals.items())),
        ("Indicators", ", ".join(f"{k}={v:,.2f}" for k, v in p.indicator_values.items())),
        ("Proposal", p.proposal_id),
        ("Digest", Text(request.content_digest, overflow="fold")),
        ("Expires", f"{request.expires_at:%Y-%m-%d %H:%M:%S %Z}"),
    ]
    for label, value in rows:
        facts.add_row(label, value)
    checks = Table(title="Risk checks", title_justify="left", show_header=False, box=None)
    for check in request.risk_report.checks:
        checks.add_row("pass" if check.passed else "FAIL", check.name, _plain(check.detail))
    parts: list[RenderableType] = [facts, Text(), checks]
    if request.security_flags:
        warning = "Security flags: " + "; ".join(request.security_flags)
        parts += [Text(), Text(" ".join(sanitize(warning).split()), style="bold yellow")]
    company = " ".join(sanitize(p.company_name).split())
    return Panel(Group(*parts), title=Text(f"Approval required: {company}"), title_align="left")


def report_line(report: ExecutionReport) -> str:
    line = f"{report.ticker}: {report.outcome}"
    if report.entry_price is not None and report.exit_price is not None:
        line += f"  {report.quantity} @ {report.entry_price:,.2f} -> {report.exit_price:,.2f}"
        line += f"  gross P&L INR {report.gross_pnl:,.2f}"
    return f"{line}  {report.detail}".rstrip()

"""Command-line interface. Run ``finlab-quant --help``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import sys
from datetime import date, datetime, timedelta
from getpass import getpass
from pathlib import Path

from pydantic import SecretStr, ValidationError
from rich.console import Console

from .approvals import ApprovalError
from .audit import AuditIntegrityError, verify_audit_log
from .config import EngineLockError, Settings
from .demo_data import DEMO_AS_OF, DEMO_TICKERS, write_demo
from .hitl_gateway import create_webhook_app, prompt_for_decision
from .llm import ReasonerError
from .market_calendar import IST, now_ist
from .nse_history import FIRST_DAY, HistoryError, download, load
from .orchestrator import StageLockedError, Supervisor
from .render import proposals_json, proposals_table, report_line, strategy_table
from .runtime import ConfigurationError, Core, open_core, open_supervisor
from .schemas import ExecutionMode, TradeProposal
from .sectors import UnknownTickerError
from .security import configure_logging
from .strategy_test import (
    COMBINATION,
    account,
    by_strategy,
    combined,
    market_account,
    run_daily,
    run_intraday,
)

console = Console()
USER_ERRORS = (
    ApprovalError,
    AuditIntegrityError,
    ConfigurationError,
    EngineLockError,
    HistoryError,
    ReasonerError,
    StageLockedError,
    UnknownTickerError,
)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "init-env":
        return init_env(args.path, args.approver)
    try:
        settings = Settings()
        configure_logging(settings.secret_values())
        return int(args.handler(args, settings) or 0)
    except ValidationError as exc:
        # Show only field names and reasons: pydantic would otherwise echo the input values.
        for error in exc.errors(include_input=False, include_url=False):
            field = ".".join(str(part) for part in error["loc"]).upper()
            console.print(f"Invalid setting {field}: {error['msg']}", style="red", markup=False)
        return 2
    except USER_ERRORS as exc:
        console.print(f"{type(exc).__name__}: {exc}", style="red", markup=False)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="finlab-quant", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init-env", help="create .env with fresh approver and audit keys")
    init.add_argument("--path", type=Path, default=Path(".env"))
    init.add_argument("--approver", default="owner")

    demo = commands.add_parser("demo", help="offline walk-through on synthetic data")
    demo.set_defaults(handler=lambda _a, s: asyncio.run(_demo(s)))

    run = commands.add_parser("run", help="analyse tickers and queue proposals for approval")
    run.add_argument("--mode", required=True, choices=["BACKTEST", "PAPER", "LIVE_HITL"])
    run.add_argument("--tickers", required=True, help="comma-separated, e.g. NSE:INFY,NSE:TCS")
    run.add_argument("--as-of", type=_ist, help="BACKTEST decision time in IST, ISO 8601")
    run.add_argument("--review", action="store_true", help="go straight to the approval prompt")
    run.set_defaults(handler=lambda a, s: asyncio.run(_run(a, s)))

    rules = commands.add_parser(
        "test-strategies", help="test the rule-based strategies on NSE prices; no orders"
    )
    rules.add_argument("--first", type=date.fromisoformat, default=FIRST_DAY)
    rules.add_argument("--last", type=date.fromisoformat, help="yesterday, if left out")
    rules.add_argument("--shares", type=int, default=200, help="most traded shares each month")
    rules.add_argument("--offline", action="store_true", help="use only prices already stored")
    rules.add_argument("--bars", type=Path, help="folder of 15-minute NSE_*.csv files instead")
    rules.set_defaults(handler=_test_strategies)

    review = commands.add_parser("review", help="approve or reject queued proposals here")
    review.set_defaults(handler=lambda _a, s: asyncio.run(_review(s)))

    serve = commands.add_parser("serve", help="run the approval webhook and execute approvals")
    serve.add_argument("--mode", required=True, choices=["PAPER", "LIVE_HITL"])
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.set_defaults(handler=lambda a, s: asyncio.run(_serve(a, s)))

    recover = commands.add_parser("recover", help="resume an approved ticket after a crash")
    recover.add_argument("proposal_id", nargs="?", help="omit to list unfinished tickets")
    recover.set_defaults(handler=lambda a, s: asyncio.run(_recover(a, s)))

    stage = commands.add_parser("stage", help="show or promote the unlocked execution stage")
    stage.add_argument("action", choices=["show", "promote"])
    stage.set_defaults(handler=_stage)

    kill = commands.add_parser("kill-switch", help="show, trip or reset the global halt")
    kill.add_argument("action", choices=["status", "trip", "reset"])
    kill.set_defaults(handler=_kill_switch)

    audit = commands.add_parser("audit-verify", help="check the audit log's hash chain")
    audit.add_argument("--path", type=Path, help="log to check, if not the one in STATE_DIR")
    audit.add_argument("--expected-head", help="head hash recorded elsewhere earlier")
    audit.set_defaults(handler=_audit_verify)

    scan = commands.add_parser("daily-scan", help="open the daily scan dashboard; no orders")
    scan.add_argument("--port", type=int, default=8000)
    scan.set_defaults(handler=_daily_scan)

    check = commands.add_parser(
        "scan-check", help="time every connection of the daily scan, then two scans; saves nothing"
    )
    check.add_argument("--index", help="index to scan, if not SCAN_INDEX")
    check.set_defaults(handler=_scan_check)

    tickertape = commands.add_parser(
        "tickertape-login", help="sign in to Tickertape in your browser (market data only)"
    )
    tickertape.set_defaults(handler=_tickertape_login)

    login = commands.add_parser("kite-login", help="exchange a request token for today's session")
    login.add_argument("--env-file", type=Path, default=Path(".env"))
    login.set_defaults(handler=_kite_login)
    return parser


def _test_strategies(args: argparse.Namespace, settings: Settings) -> int:
    folder = settings.data_dir / "nse_daily"
    if args.bars:
        trades = run_intraday(args.bars)
    else:
        last = args.last or now_ist().date() - timedelta(days=1)
        if not args.offline:
            console.print("Fetching NSE's daily files; the first time takes a few minutes.")
            download(folder, args.first, last)
        universe = load(folder, args.first, last, most_traded=args.shares)
        trades = run_daily(universe)
    if trades.empty:
        console.print("No trades. The rules need at least 60 bars per share.", style="yellow")
        return 1
    console.print(strategy_table(by_strategy(trades)))
    if not args.bars:
        days = universe.days[universe.days >= trades["entry_day"].min()]
        console.print(
            f"Trades from {days[0].date()} to {days[-1].date()}. An account holding ten at most:"
        )
        results = {
            **{name: account(rows, universe, days) for name, rows in by_strategy(trades).items()},
            " + ".join(COMBINATION): account(combined(trades), universe, days),
            "Always holding the average share, before costs": market_account(universe, days),
        }
        for name, result in results.items():
            console.print(
                f"  {name}: {result.yearly:+.1f}% a year, worst fall {result.worst_fall:.1f}%"
                + (f", {result.taken:,} trades" if result.taken else ""),
                markup=False,
            )
        for note in universe.breaks:
            console.print(f"History cut: {note}", style="dim", markup=False)
    folder.mkdir(parents=True, exist_ok=True)
    kept = folder / "trades.csv"
    trades.to_csv(kept, index=False)
    console.print(f"All {len(trades):,} trades: {kept}", markup=False)
    console.print("Past results of simple rules. Not a forecast and not advice.")
    return 0


def _ist(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment.replace(tzinfo=IST) if moment.tzinfo is None else moment.astimezone(IST)


def _daily_scan(args: argparse.Namespace, _settings: Settings) -> None:
    from live_dashboard.server import serve  # imported here so trading commands never load it

    serve(args.port)


def _scan_check(args: argparse.Namespace, _settings: Settings) -> int:
    from live_dashboard.checkup import main  # imported here so trading commands never load it

    return main(args.index)


def _tickertape_login(_args: argparse.Namespace, _settings: Settings) -> int:
    # Imported here so trading commands never load them.
    from live_dashboard.graph import load_settings
    from live_dashboard.models import ScanError
    from live_dashboard.tickertape_auth import sign_in

    try:
        settings = load_settings()  # the same files the dashboard reads
        url = settings.tickertape_mcp_url
        if url is None:
            raise ScanError("set TICKERTAPE_MCP_URL=https://mcp.tickertape.in/mcp in .env first")
        configure_logging([*settings.secret_values()])
        asyncio.run(sign_in(settings, url.get_secret_value()))
    except ScanError as exc:
        console.print(str(exc), style="red", markup=False)
        return 1
    except Exception as exc:  # the message could quote a token, so only its kind is shown
        console.print(f"Tickertape sign-in failed ({type(exc).__name__})", style="red")
        return 1
    console.print("Signed in to Tickertape. The daily scan will use it.")
    return 0


# --------------------------------------------------------------------------- trading commands


def _print_proposals(proposals: list[TradeProposal]) -> None:
    console.print(proposals_table(proposals))
    print(proposals_json(proposals))


async def _run(args: argparse.Namespace, settings: Settings) -> None:
    core = open_core(settings)
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    async with open_supervisor(core, args.mode, as_of=args.as_of) as supervisor:
        proposals = await supervisor.run_cycle(tickers)
        _print_proposals(proposals)
        waiting = [p for p in proposals if p.approval_status == "PENDING_HUMAN_APPROVAL"]
        if args.review and waiting:
            await _decide(supervisor, [p.proposal_id for p in waiting])
        elif waiting:
            how = "`review`" if args.mode == "BACKTEST" else "`review` or `serve`"
            console.print(f"{len(waiting)} waiting for approval: use finlab-quant {how}.")


async def _review(settings: Settings) -> None:
    core = open_core(settings)
    _print_unfinished(core)
    queue = core.gateway.pending()
    if not queue:
        console.print("Nothing is waiting for approval.")
    # Each group shares a mode and a decision time, so it can share one engine.
    groups: dict[tuple[ExecutionMode, datetime | None], list[str]] = {}
    for request in queue:
        mode = request.proposal.execution_mode
        as_of = request.market_time if mode == "BACKTEST" else None
        groups.setdefault((mode, as_of), []).append(request.proposal.proposal_id)
    for (mode, as_of), proposal_ids in groups.items():
        async with open_supervisor(core, mode, as_of=as_of) as supervisor:
            await _decide(supervisor, proposal_ids)


async def _decide(supervisor: Supervisor, proposal_ids: list[str]) -> None:
    """Prompt in a worker thread, so tickets already approved keep watching the market."""
    tasks = []
    for proposal_id in proposal_ids:
        try:
            decision = await asyncio.to_thread(
                prompt_for_decision, supervisor.gateway.get(proposal_id), console=console
            )
            if decision is not None:
                supervisor.gateway.record(decision)
                tasks.append(asyncio.create_task(supervisor.resume(decision)))
                await asyncio.sleep(0)
        except ApprovalError as exc:
            console.print(f"Not accepted: {exc}", style="red", markup=False)
    if tasks:
        console.print("Watching approved tickets until they are closed. Keep this running.")
    for outcome in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(outcome, BaseException):
            console.print(
                f"Execution failed: {outcome!r}; use `recover`", style="red", markup=False
            )
        elif outcome is not None:
            console.print(report_line(outcome), markup=False)
    console.print(proposals_table([supervisor.gateway.proposal(i) for i in proposal_ids]))


def _print_unfinished(core: Core) -> bool:
    unfinished = core.gateway.unfinished()
    if unfinished:
        console.print(
            "Approved but not finished. If no other process is running these, "
            "`finlab-quant recover <id>` now: a position may be open.",
            style="yellow",
        )
    for proposal in unfinished:
        print(proposal.proposal_id, proposal.execution_mode, proposal.decision, proposal.ticker)
    return bool(unfinished)


async def _serve(args: argparse.Namespace, settings: Settings) -> None:
    import uvicorn

    core = open_core(settings)
    _print_unfinished(core)
    async with open_supervisor(core, args.mode) as supervisor:
        app = create_webhook_app(core.gateway, mode=args.mode, on_decision=supervisor.resume)
        await uvicorn.Server(
            uvicorn.Config(app, host=args.host, port=args.port, log_config=None)
        ).serve()


async def _recover(args: argparse.Namespace, settings: Settings) -> None:
    core = open_core(settings)
    if args.proposal_id is None:
        if not _print_unfinished(core):
            console.print("No unfinished tickets.")
        return
    request = core.gateway.get(args.proposal_id)
    mode = request.proposal.execution_mode
    as_of = request.market_time if mode == "BACKTEST" else None
    async with open_supervisor(core, mode, as_of=as_of) as supervisor:
        report = await supervisor.recover(args.proposal_id)
    console.print(report_line(report) if report else "Rejected; nothing to do.", markup=False)


async def _demo(settings: Settings) -> None:
    # A fresh folder each time: the duplicate-order guard would otherwise block a second run.
    root = settings.state_dir / "demo" / now_ist().strftime("%Y%m%d-%H%M%S-%f")
    write_demo(root / "data")
    offline = settings.model_copy(
        update={
            "state_dir": root,
            "data_dir": root / "data",
            "llm_provider": "rules",
            "universe_file": None,
            "hitl_notify_url": None,
            "slack_webhook_url": None,
            "nse_mcp_url": None,
            "group_table": root / "company_groups.csv",
        }
    )
    console.print("Offline demo: synthetic prices and filings, keyword rules instead of an LLM.\n")
    core = open_core(offline)
    async with open_supervisor(core, "BACKTEST", as_of=DEMO_AS_OF) as supervisor:
        proposals = await supervisor.run_cycle(DEMO_TICKERS)
        _print_proposals(proposals)
        waiting = [p for p in proposals if p.approval_status == "PENDING_HUMAN_APPROVAL"]
        if waiting and sys.stdin.isatty():
            await _decide(supervisor, [p.proposal_id for p in waiting])
        elif waiting:
            console.print("No terminal attached, so nothing can be approved. Stopping here.")
    console.print("Check this run's audit log with:")
    print(f"finlab-quant audit-verify --path {root / 'audit.jsonl'}")


# --------------------------------------------------------------------------- administration


def _authenticate(core: Core) -> str:
    if not sys.stdin.isatty():
        raise ApprovalError("this action needs a human at a terminal")
    approver = input("approver id> ").strip()
    core.approvers.authenticate(approver, SecretStr(getpass("approver key> ").strip()))
    return approver


def _stage(args: argparse.Namespace, settings: Settings) -> None:
    core = open_core(settings)
    if args.action == "promote":
        console.print(f"Unlocked {core.stages.promote(_authenticate(core))}.")
    else:
        console.print(f"Highest unlocked stage: {core.stages.current()}")


def _kill_switch(args: argparse.Namespace, settings: Settings) -> None:
    core = open_core(settings)
    if args.action == "trip":
        core.kill_switch.trip("tripped manually from the command line")
    elif args.action == "reset":
        core.kill_switch.reset(_authenticate(core))
    console.print(f"Kill switch: {core.kill_switch.reason or 'not tripped'}", markup=False)


def _audit_verify(args: argparse.Namespace, settings: Settings) -> None:
    if settings.audit_hmac_key is None:
        raise ConfigurationError("AUDIT_HMAC_KEY is not set")
    path = args.path or settings.state_dir / "audit.jsonl"
    if not path.exists():
        raise ConfigurationError(f"no audit log at {path}")
    count = verify_audit_log(path, settings.audit_hmac_key, args.expected_head)
    head = json.loads(path.read_text("utf-8").splitlines()[-1])["record_hash"] if count else "-"
    console.print(f"Audit log is intact: {count} records, head {head}", soft_wrap=True)


def _kite_login(args: argparse.Namespace, settings: Settings) -> None:
    from kiteconnect import KiteConnect

    if settings.kite_api_key is None or settings.kite_api_secret is None:
        raise ConfigurationError("set KITE_API_KEY and KITE_API_SECRET first")
    kite = KiteConnect(api_key=settings.kite_api_key.get_secret_value())
    console.print("Log in here, then copy request_token from the redirect URL:")
    print(kite.login_url())
    session = kite.generate_session(
        getpass("request_token> ").strip(), settings.kite_api_secret.get_secret_value()
    )
    _set_env_value(args.env_file, "KITE_ACCESS_TOKEN", session["access_token"])
    console.print(f"Saved today's KITE_ACCESS_TOKEN to {args.env_file}.")


def _set_env_value(path: Path, name: str, value: str) -> None:
    lines = path.read_text("utf-8").splitlines() if path.exists() else []
    kept = [line for line in lines if not line.startswith(f"{name}=")]
    _write_private(path, "\n".join([*kept, f"{name}={value}"]) + "\n")


def _write_private(path: Path, text: str) -> None:
    """Replace ``path`` atomically with a file only its owner can read."""
    temporary = path.with_name(f"{path.name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    temporary.replace(path)


def init_env(path: Path, approver: str) -> int:
    if path.exists():
        console.print(f"{path} already exists; not touching it.", style="red", markup=False)
        return 1
    approver_key = secrets.token_urlsafe(32)
    _write_private(
        path,
        f"HITL_APPROVER_KEYS={json.dumps({approver: approver_key})}\n"
        f"AUDIT_HMAC_KEY={secrets.token_urlsafe(32)}\n"
        "# See .env.example for every other setting.\n"
        "LLM_PROVIDER=anthropic\nLLM_MODEL=\nANTHROPIC_API_KEY=\n"
        "KITE_API_KEY=\nKITE_API_SECRET=\nKITE_ACCESS_TOKEN=\n",
    )
    console.print(f"Wrote {path}. Keep the approver key for {approver!r} in a password manager:")
    print(approver_key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

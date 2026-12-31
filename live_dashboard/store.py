"""Everything the dashboard keeps, in SQLite files under ``daily_scan/db``.

Each day has its own file with its scans and scan logs, named after the day and the time of the
first thing saved in it: ``dashboard_2026-12-31_125210.db``. The page loads the newest
SCAN_LOG_DAYS of them; older files stay where they are and are opened only when their day is asked
for. Paper trades are few and needed as a whole, for open trades and all-time figures, so they
share one file, ``trades.db``.

What earlier versions kept in JSON files is copied in once. Those files are only read, so they
stay as a backup. Every call opens and closes its own connections.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST

from .models import Event, PaperTrade, ScanResult, ScanRow

log = logging.getLogger(__name__)

Mode = Literal["live", "mock"]
SCAN_DIR = "daily_scan"
VERSION = 1
_DAY_FILE = re.compile(r"dashboard_(\d{4}-\d{2}-\d{2})_\d{6}\.db")
_DAY_SCHEMA = (
    # Every kept scan, whole.
    """CREATE TABLE scans (
        id TEXT PRIMARY KEY, mode TEXT NOT NULL, day TEXT NOT NULL, time TEXT NOT NULL,
        run_id TEXT NOT NULL, idx TEXT NOT NULL, automatic INTEGER NOT NULL,
        stocks INTEGER NOT NULL, setups INTEGER NOT NULL, result TEXT NOT NULL
    )""",
    "CREATE INDEX scans_by_mode ON scans (mode, id)",
    # A day's scans joined: a stock's first row, and a new one whenever something changed.
    """CREATE TABLE lines (
        n INTEGER PRIMARY KEY, scan_id TEXT NOT NULL REFERENCES scans (id),
        mode TEXT NOT NULL, symbol TEXT NOT NULL, search TEXT NOT NULL,
        change TEXT NOT NULL, state TEXT NOT NULL, stock TEXT NOT NULL
    )""",
    "CREATE INDEX lines_by_symbol ON lines (mode, symbol, search, scan_id)",
    # The newest scan of each index, also when it added nothing to the log.
    """CREATE TABLE latest (
        mode TEXT NOT NULL, idx TEXT NOT NULL, run_id TEXT NOT NULL,
        as_of TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY (mode, idx)
    )""",
    # What each scan reported while it ran, MCP calls included.
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY, mode TEXT NOT NULL, started TEXT NOT NULL,
        idx TEXT NOT NULL, automatic INTEGER NOT NULL, events INTEGER NOT NULL, failure TEXT
    )""",
    """CREATE TABLE events (
        run_id TEXT NOT NULL REFERENCES runs (id), seq INTEGER NOT NULL, event TEXT NOT NULL,
        PRIMARY KEY (run_id, seq)
    ) WITHOUT ROWID""",
)

_TRADES_SCHEMA = (
    """CREATE TABLE trades (
        n INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, status TEXT NOT NULL, trade TEXT NOT NULL
    )""",
)


def history_id(result: ScanResult) -> str:
    return f"{result.as_of.astimezone(IST):%Y-%m-%d_%H%M%S}_{result.mode}"


def _day(result: ScanResult) -> str:
    return result.as_of.astimezone(IST).date().isoformat()


def _what_changed(row: ScanRow) -> list[Any]:
    """What makes a stock worth a new line in the day's log, price first. The price's time is
    left out, so a stock seen again at the same price, status and levels is not logged twice."""
    levels = row.levels
    return [
        None if row.price is None else round(row.price, 2),
        row.buy_status,
        row.catalyst.signal,
        row.view.verdict,
        None if levels is None else [levels.buy_low, levels.buy_high, levels.target, levels.stop],
    ]


def _new_rows(
    db: sqlite3.Connection, result: ScanResult
) -> list[tuple[ScanRow, Literal["New", "Changed"], list[Any]]]:
    """The rows that are new or changed since the day's last line for the stock. For an automatic
    scan a moved price alone is no change: there are too many of them in a day."""
    query = "SELECT symbol, state FROM lines WHERE mode = ? ORDER BY n"
    last = dict(db.execute(query, (result.mode,)).fetchall())
    skip = 1 if result.automatic else 0
    found: list[tuple[ScanRow, Literal["New", "Changed"], list[Any]]] = []
    for row in result.rows:
        state, before = _what_changed(row), last.get(row.symbol)
        if before is None:
            found.append((row, "New", state))
        elif json.loads(before)[skip:] != state[skip:]:
            found.append((row, "Changed", state))
    return found


def _keep(db: sqlite3.Connection, result: ScanResult) -> None:
    scan_id, day = history_id(result), _day(result)
    if db.execute("SELECT 1 FROM scans WHERE id = ?", (scan_id,)).fetchone():
        return
    added = _new_rows(db, result)
    if result.automatic and not added:
        return
    db.execute(
        "INSERT INTO scans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            scan_id,
            result.mode,
            day,
            f"{result.as_of.astimezone(IST):%H:%M:%S}",
            result.run_id,
            result.index,
            result.automatic,
            len(result.rows),
            sum(1 for row in result.rows if row.levels),
            result.model_dump_json(),
        ),
    )
    db.executemany(
        "INSERT INTO lines (scan_id, mode, symbol, search, change, state, stock) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                scan_id,
                result.mode,
                row.symbol,
                f"{row.symbol}\n{row.name}".casefold(),
                change,
                json.dumps(state),
                row.model_dump_json(),
            )
            for row, change, state in added
        ],
    )


def _set_latest(db: sqlite3.Connection, result: ScanResult) -> None:
    db.execute(
        "INSERT INTO latest VALUES (?, ?, ?, ?, ?) ON CONFLICT (mode, idx) DO UPDATE SET "
        "run_id = excluded.run_id, as_of = excluded.as_of, "
        "result = excluded.result WHERE excluded.as_of >= latest.as_of",
        (
            result.mode,
            result.index,
            result.run_id,
            result.as_of.astimezone(IST).isoformat(timespec="microseconds"),
            result.model_dump_json(),
        ),
    )


def _add_trades(db: sqlite3.Connection, trades: Iterable[PaperTrade]) -> int:
    return sum(
        db.execute(
            "INSERT OR IGNORE INTO trades (id, status, trade) VALUES (?, ?, ?)",
            (trade.id, trade.status, trade.model_dump_json()),
        ).rowcount
        for trade in trades
    )


def _scan(text: str) -> ScanResult | None:
    try:
        return ScanResult.model_validate_json(text)
    except ValueError:  # written by an older version: left out, not shown wrong
        return None


class ScanStore:
    def __init__(self, settings: Settings) -> None:
        self._files = settings.state_dir / SCAN_DIR  # where earlier versions kept JSON files
        self.folder = self._files / "db"
        self._trades = self.folder / "trades.db"
        self._shown = settings.scan_log_days
        if not self._trades.exists():
            self._import_files()

    # --- files

    def _days(self) -> dict[str, Path]:
        """Every day that has a file, newest first. Only names are read."""
        found: dict[str, Path] = {}
        for path in sorted(self.folder.glob("dashboard_*.db")):
            if match := _DAY_FILE.fullmatch(path.name):
                found.setdefault(match[1], path)
        return dict(sorted(found.items(), reverse=True))

    def _recent(self) -> list[Path]:
        """The files the page loads by itself, newest first."""
        return list(self._days().values())[: self._shown]

    def _of_day(self, day: date | str) -> list[Path]:
        """The file of one day, however old, if it has one."""
        path = self._days().get(str(day))
        return [path] if path else []

    @contextmanager
    def _day_to_write(self, first: datetime) -> Iterator[sqlite3.Connection]:
        """The file of a day, made with the first thing saved on it."""
        at = first.astimezone(IST)
        found = self._of_day(at.date())
        path = found[0] if found else self.folder / f"dashboard_{at:%Y-%m-%d_%H%M%S}.db"
        with self._open(path, write=True) as db:
            yield db

    @contextmanager
    def _open(self, path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """A connection. With ``write``, all of it is saved or, after an error, none of it."""
        self.folder.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._create(db, path)
            elif version != VERSION:
                raise sqlite3.DatabaseError(f"{path.name} is from a newer version")
            if write:
                with self._transaction(db):
                    yield db
            else:
                yield db
        finally:
            db.close()

    @staticmethod
    @contextmanager
    def _transaction(db: sqlite3.Connection) -> Iterator[None]:
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def _create(self, db: sqlite3.Connection, path: Path) -> None:
        db.execute("PRAGMA journal_mode=WAL")
        with self._transaction(db):
            if db.execute("PRAGMA user_version").fetchone()[0]:
                return  # another process was first
            for statement in _TRADES_SCHEMA if path == self._trades else _DAY_SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {VERSION}")
        path.chmod(0o600)

    def _import_files(self) -> None:
        """Copy what earlier versions kept as files, scans first: the trades file marks the end, so
        an import that was cut short starts again, and what is already there is not doubled."""
        old = self._files
        for path in [*sorted(old.glob("results/*.json")), *sorted(old.glob("latest_*.json"))]:
            result = _scan(path.read_text("utf-8", errors="replace"))
            if result is None:
                log.warning("could not import %s: it stays as a file", path.name)
                continue
            self.save_scan(result)
        trades = []
        source = old / "trades_live.json"
        text = source.read_text("utf-8", errors="replace") if source.exists() else ""
        for line in filter(str.strip, text.split("\n")):
            try:
                trades.append(PaperTrade.model_validate_json(line))
            except ValueError:
                log.warning("skipped a damaged line in %s: it stays in the file", source.name)
        self.add_trades(trades)

    # --- scans

    def save_scan(self, result: ScanResult) -> None:
        """Keep a scan for the log, once, and as the newest of its index. An automatic scan is
        logged only if it adds something to the day, not for prices that moved."""
        with self._day_to_write(result.as_of) as db:
            _keep(db, result)
            _set_latest(db, result)

    def latest(self, mode: Mode) -> ScanResult | None:
        """The newest scan of a mode, whatever its index."""
        query = "SELECT result FROM latest WHERE mode = ? ORDER BY as_of DESC LIMIT 1"
        for path in self._recent():
            with self._open(path) as db:
                if found := db.execute(query, (mode,)).fetchone():
                    return _scan(found[0])
        return None

    def latest_of_day(self, mode: Mode, day: date) -> list[ScanResult]:
        """The newest scan of every index scanned that day, newest first."""
        query = "SELECT result FROM latest WHERE mode = ? ORDER BY as_of DESC"
        found: list[ScanResult] = []
        for path in self._of_day(day):
            with self._open(path) as db:
                texts = db.execute(query, (mode,)).fetchall()
            found += [result for (text,) in texts if (result := _scan(text)) is not None]
        return found

    def by_run(self, run_id: str, day: date) -> ScanResult | None:
        """A live scan of that day by its run id."""
        for path in self._of_day(day):
            with self._open(path) as db:
                for table in ("latest", "scans"):
                    query = f"SELECT result FROM {table} WHERE run_id = ? AND mode = 'live'"  # noqa: S608
                    if found := db.execute(query, (run_id,)).fetchone():
                        return _scan(found[0])
        return None

    def scan(self, scan_id: str) -> ScanResult | None:
        for path in self._of_day(scan_id[:10]):  # an id starts with its day
            with self._open(path) as db:
                query = "SELECT result FROM scans WHERE id = ?"
                if found := db.execute(query, (scan_id,)).fetchone():
                    return _scan(found[0])
        return None

    def scans(self, mode: Mode, day: date | None = None) -> dict[str, Any]:
        """The kept scans of the recent days, or of one day, newest first: when, which index, and
        how many rows and setups. ``days`` lists every day with a file, also those not loaded."""
        names = ("id", "date", "time", "index", "automatic", "rows", "setups")
        scans: list[dict[str, Any]] = []
        for path in self._of_day(day) if day else self._recent():
            with self._open(path) as db:
                found = db.execute(
                    "SELECT id, day, time, idx, automatic, stocks, setups FROM scans "
                    "WHERE mode = ? ORDER BY id DESC",
                    (mode,),
                ).fetchall()
            scans += [{**dict(zip(names, r, strict=True)), "automatic": bool(r[4])} for r in found]
        return {"scans": scans, "days": list(self._days())}

    def results_log(
        self, mode: Mode, day: date | None = None, query: str = "", limit: int = 300
    ) -> dict[str, Any]:
        """The kept scans of the recent days, or of one day, joined into one list, newest first.
        Within a day a stock is added the first time it appears and again only when it changed.
        Each scan is also kept whole."""
        wanted = query.strip().casefold()
        scans = stocks = lines = total = 0
        entries: list[dict[str, Any]] = []
        for path in self._of_day(day) if day else self._recent():
            with self._open(path) as db:
                counted = db.execute(
                    "SELECT count(*), coalesce(sum(stocks), 0) FROM scans WHERE mode = ?", (mode,)
                ).fetchone()
                scans, stocks = scans + counted[0], stocks + counted[1]
                counted = db.execute(
                    "SELECT count(*), coalesce(sum(instr(search, ?) > 0), 0) "
                    "FROM lines INDEXED BY lines_by_symbol WHERE mode = ?",
                    (wanted, mode),
                ).fetchone()
                lines, total = lines + counted[0], total + counted[1]
                if len(entries) < limit:
                    entries += self._lines(db, mode, wanted, limit - len(entries))
        return {"scans": scans, "repeats": stocks - lines, "total": total, "entries": entries}

    @staticmethod
    def _lines(db: sqlite3.Connection, mode: Mode, wanted: str, limit: int) -> list[dict[str, Any]]:
        """The newest lines of one day's file."""
        found = db.execute(
            "WITH found AS (SELECT n FROM lines INDEXED BY lines_by_symbol "
            "WHERE mode = ?1 AND instr(search, ?2) > 0 ORDER BY scan_id DESC, n LIMIT ?3) "
            "SELECT l.stock, l.scan_id, s.run_id, s.day, s.time, s.idx, s.automatic, l.change, "
            "l.n = (SELECT max(n) FROM lines m WHERE m.mode = l.mode AND m.symbol = l.symbol) "
            "FROM found JOIN lines l ON l.n = found.n JOIN scans s ON s.id = l.scan_id "
            "ORDER BY l.scan_id DESC, l.n",
            (mode, wanted, limit),
        ).fetchall()
        return [
            {
                **json.loads(stock),
                "logged_scan": scan_id,
                "logged_run_id": run_id,
                "logged_date": on,
                "logged_time": time,
                "logged_index": index,
                "logged_automatic": bool(automatic),
                "logged_change": change,
                "logged_latest": bool(latest),  # the stock's newest line of that day
            }
            for stock, scan_id, run_id, on, time, index, automatic, change, latest in found
        ]

    # --- paper trades

    def trades(self) -> list[PaperTrade]:
        with self._open(self._trades) as db:
            found = db.execute("SELECT id, trade FROM trades ORDER BY n").fetchall()
        trades = []
        for trade_id, text in found:
            try:
                trades.append(PaperTrade.model_validate_json(text))
            except ValueError:
                log.warning("skipped a damaged trade: %s", trade_id)
        return trades

    def add_trades(self, trades: Iterable[PaperTrade]) -> int:
        """Keeps the first trade per id. Returns how many were new."""
        with self._open(self._trades, write=True) as db:
            return _add_trades(db, trades)

    def update_trades(self, changed: Iterable[PaperTrade], unsettled: Sequence[str]) -> None:
        """Replace trades that are still unsettled; a settled trade is never overwritten."""
        marks = ", ".join("?" * len(unsettled))
        with self._open(self._trades, write=True) as db:
            db.executemany(
                f"UPDATE trades SET status = ?, trade = ? WHERE id = ? AND status IN ({marks})",  # noqa: S608
                [(t.status, t.model_dump_json(), t.id, *unsettled) for t in changed],
            )

    # --- scan logs

    def save_run(
        self,
        run_id: str,
        mode: Mode,
        index: str,
        events: Sequence[Event],
        *,
        automatic: bool,
        failure: str | None,
    ) -> None:
        if not events:
            return
        began = events[0].time
        with self._day_to_write(began) as db:
            db.execute(
                "INSERT OR IGNORE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    mode,
                    f"{began.astimezone(IST):%H:%M:%S}",
                    index,
                    automatic,
                    len(events),
                    failure,
                ),
            )
            db.executemany(
                "INSERT OR IGNORE INTO events VALUES (?, ?, ?)",
                [(run_id, event.seq, event.model_dump_json()) for event in events],
            )

    def runs(self, mode: Mode, day: date | None = None) -> dict[str, Any]:
        """One day's scan logs, by default those of the newest day that has any, and every day with
        a file, also those not loaded."""
        names = ("id", "time", "index", "automatic", "events", "failure")
        days = self._days()
        recent = list(days)[: self._shown]
        for chosen in [day.isoformat()] if day else recent:
            if chosen not in days:
                break
            with self._open(days[chosen]) as db:
                found = db.execute(
                    "SELECT id, started, idx, automatic, events, failure FROM runs "
                    "WHERE mode = ? ORDER BY started DESC",
                    (mode,),
                ).fetchall()
            if found or day:
                runs = [
                    {**dict(zip(names, r, strict=True)), "automatic": bool(r[3])} for r in found
                ]
                return {"days": list(days), "day": chosen, "runs": runs}
        return {"days": list(days), "day": day.isoformat() if day else None, "runs": []}

    def events(self, run_id: str, day: date | None = None) -> list[dict[str, Any]]:
        """A scan's log, looked for in the recent days unless its day is given."""
        query = "SELECT event FROM events WHERE run_id = ? ORDER BY seq"
        for path in self._of_day(day) if day else self._recent():
            with self._open(path) as db:
                if found := db.execute(query, (run_id,)).fetchall():
                    return [json.loads(text) for (text,) in found]
        return []

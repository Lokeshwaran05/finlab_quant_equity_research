"""Read-only access to the company graph: which stocks to scan and what kind each one is."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from pydantic import ValidationError

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST

from .models import Kind, ScanError, TrackedStock

MAX_PEERS = 8
BANK_INDICES = frozenset({"Nifty Bank", "Nifty PSU Bank", "Nifty Private Bank"})

# Names the patterns below cannot place.
_LENDERS = frozenset(
    {
        "ABCAPITAL",
        "AIIL",
        "BAJAJFINSV",
        "CANFINHOME",
        "CGCL",
        "CHOLAHLDNG",
        "CREDITACC",
        "IFCI",
        "IIFL",
        "IRFC",
        "IREDA",
        "HUDCO",
        "MANAPPURAM",
        "MUTHOOTFIN",
        "PFC",
        "RECLTD",
        "SAMMAANCAP",
        "SBICARD",
        "TATACAP",
    }
)
# Brokers, holding companies, fintechs and the like, whose names can look like a lender's.
_NON_LENDERS = frozenset(
    {
        "BAJAJHLDNG",
        "CHOICEIN",
        "MFSL",
        "MOTILALOFS",
        "PAYTM",
        "POLICYBZR",
        "TATAINVEST",
    }
)
_NON_LENDER_NAME = re.compile(
    r"insurance|assurance|asset management|\bamc\b|\bwam\b|wealth|exchange|depositor|brok|"
    r"securities|\bstock",
    re.IGNORECASE,
)
_LENDER_NAME = re.compile(
    r"financ|finserv|fincorp|housing|credit|\bcards?\b|\bleasing\b", re.IGNORECASE
)

# A link holds from its `from` day until the day before `to`.
_CURRENT = "r.`from` <= $today AND (r.`to` IS NULL OR r.`to` > $today)"
_TRACKED_QUERY = f"""
MATCH (c:Company)-[m:MEMBER_OF]->(:`Index` {{name: $index}})
WHERE m.`from` <= $today AND (m.`to` IS NULL OR m.`to` > $today) AND c.symbol IS NOT NULL
RETURN DISTINCT c.symbol AS symbol, c.name AS name,
  [(c)-[r:IN_SECTOR]->(s:Sector) WHERE {_CURRENT} | s.name] AS sectors,
  [(c)-[r:MEMBER_OF]->(i:`Index`) WHERE {_CURRENT} | i.name] AS indices
ORDER BY symbol
"""
_INDICES_QUERY = f"""
MATCH (:Company)-[r:MEMBER_OF]->(i:`Index`)
WHERE {_CURRENT}
RETURN DISTINCT i.name AS name
"""


def load_settings() -> Settings:
    """The PC's master.env, then the working folder's .env, which wins."""
    files = (Path.home() / ".secrets" / "master.env", Path(".env"))
    try:
        return Settings(_env_file=files)  # type: ignore[call-arg]
    except ValidationError as exc:
        # Name the settings only: the error's own text can quote a secret value.
        names = sorted({".".join(map(str, e["loc"])).upper() or "SETTINGS" for e in exc.errors()})
        raise ScanError(f"invalid settings: {', '.join(names)}") from None


def classify(symbol: str, name: str, sector: str | None, indices: Collection[str]) -> Kind:
    """Which fundamental yardsticks fit: lenders are not judged on debt to equity."""
    if BANK_INDICES.intersection(indices):
        return "BANK"
    if sector != "Financial Services":
        return "COMPANY"
    if re.search(r"\bbank\b", name, re.IGNORECASE):
        return "BANK"
    if symbol in _LENDERS:
        return "NBFC"
    if symbol in _NON_LENDERS or _NON_LENDER_NAME.search(name):
        return "OTHER_FINANCIAL"
    return "NBFC" if _LENDER_NAME.search(name) else "OTHER_FINANCIAL"


# The open driver, with the address and sign-in it was made for. Connecting takes longer than the
# queries, so it is kept between scans.
_kept: list[tuple[tuple[str, str, str], Any]] = []
_kept_lock = Lock()


def close_graph() -> None:
    """Close the kept connection. The next read opens a new one."""
    with _kept_lock:
        while _kept:
            _kept.pop()[1].close()


def _forget(driver: Any) -> None:
    """Close a driver that failed, unless another thread has already replaced it."""
    with _kept_lock:
        if _kept and _kept[0][1] is driver:
            _kept.pop()[1].close()


def _driver(connect: Callable[..., Any], uri: str, auth: tuple[str, str]) -> tuple[Any, bool]:
    """The driver, and whether it was already open."""
    key = (uri, *auth)
    with _kept_lock:
        if _kept and _kept[0][0] == key:
            return _kept[0][1], True
        while _kept:
            _kept.pop()[1].close()
        driver = connect(uri, auth=auth)
        _kept.append((key, driver))
        return driver, False


def _read(settings: Settings, query: str, **parameters: Any) -> list[dict[str, Any]]:
    """The rows of one read-only query."""
    try:
        from neo4j import GraphDatabase, exceptions
    except ImportError:
        raise ScanError("the neo4j driver is not installed; run: uv sync --extra graph") from None
    if settings.neo4j_password is None:
        raise ScanError("NEO4J_PASSWORD is not set in ~/.secrets/master.env or .env")
    # Neo4j warns that no link has a `to` yet, which is expected.
    logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
    auth = (settings.neo4j_user, settings.neo4j_password.get_secret_value())

    def rows(driver: Any) -> list[dict[str, Any]]:
        with driver.session(
            database=settings.neo4j_database, default_access_mode="READ"
        ) as session:
            return [dict(row) for row in session.run(query, **parameters)]

    try:
        driver, reused = _driver(GraphDatabase.driver, settings.neo4j_uri, auth)
        try:
            return rows(driver)
        except Exception:
            _forget(driver)
            if not reused:
                raise
        # Neo4j may have been restarted since the last read: try once on a new connection.
        driver, _ = _driver(GraphDatabase.driver, settings.neo4j_uri, auth)
        try:
            return rows(driver)
        except Exception:
            _forget(driver)
            raise
    except exceptions.AuthError:
        raise ScanError("Neo4j refused NEO4J_USER or NEO4J_PASSWORD") from None
    except (exceptions.DriverError, exceptions.Neo4jError, OSError, ValueError) as exc:
        detail = getattr(exc, "code", None) or type(exc).__name__
        raise ScanError(
            f"cannot read the graph ({detail}). Is the Neo4j instance started, "
            f"and does the database {settings.neo4j_database!r} exist?"
        ) from None


def read_tracked(settings: Settings, index: str, today: date) -> list[TrackedStock]:
    """Current members of ``index``, by symbol. Peers share a sector within that index."""
    rows = {row["symbol"]: row for row in _read(settings, _TRACKED_QUERY, index=index, today=today)}
    if not rows:
        raise ScanError(f"the graph has no current members of an index called {index!r}")
    sectors = {symbol: min(row["sectors"], default=None) for symbol, row in rows.items()}
    same_sector: dict[str, list[str]] = {}
    for symbol, sector in sorted(sectors.items()):
        if sector is not None:
            same_sector.setdefault(sector, []).append(symbol)
    stocks = []
    for symbol, row in sorted(rows.items()):
        sector = sectors[symbol]
        peers = [p for p in same_sector.get(sector or "", []) if p != symbol]
        stocks.append(
            TrackedStock(
                symbol=symbol,
                name=row["name"],
                sector=sector,
                kind=classify(symbol, row["name"], sector, row["indices"]),
                peers=tuple(peers[:MAX_PEERS]),
            )
        )
    return stocks


def read_index_names(settings: Settings) -> list[str]:
    """Indices with at least one current member."""
    today = datetime.now(IST).date()
    return sorted(row["name"] for row in _read(settings, _INDICES_QUERY, today=today))

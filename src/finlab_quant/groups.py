"""Which business group a stock belongs to, read from the table exported by the company graph.

Trading never talks to Neo4j: if the graph is switched off, the last exported table still works.
"""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from .schemas import StrictModel


class GroupTableError(RuntimeError):
    """The table exists but cannot be trusted."""


class Membership(StrictModel):
    symbol: str
    group: str
    since: date
    exported_on: date


def load_memberships(path: Path) -> list[Membership] | None:
    """``None`` when no table has been exported yet."""
    if not path.exists():
        return None
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            return [
                Membership(
                    symbol=row["symbol"],
                    group=row["group"],
                    since=date.fromisoformat(row["since"]),
                    exported_on=date.fromisoformat(row["exported_on"]),
                )
                for row in csv.DictReader(handle)
            ]
    except (OSError, KeyError, TypeError, ValueError, csv.Error) as exc:
        raise GroupTableError(f"cannot read {path.name}: {type(exc).__name__}") from exc

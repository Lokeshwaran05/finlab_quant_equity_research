"""Shared by every graph script: the source CSVs, the graph, and the comparison between them.

Both sides are read into the same ``Snapshot`` shape, so loading, verifying and exporting all
rest on one comparison. No LLM is involved anywhere.
"""

from __future__ import annotations

import csv
import hashlib
import itertools
import json
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from finlab_quant.config import Settings

GRAPH_DIR = Path(__file__).resolve().parents[1]
REPO = GRAPH_DIR.parent
SOURCE = GRAPH_DIR / "source"
SCHEMA = GRAPH_DIR / "schema"
EXPORTS = GRAPH_DIR / "exports"
BATCH = 1_000


class GraphError(RuntimeError):
    """A problem the user can act on. Shown without a traceback."""


# ----------------------------------------------------------------------------- source rows


def _iso(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("dates must look like 2026-12-31")
    return value


IsoDate = Annotated[str, AfterValidator(_iso)]
Text = Annotated[str, Field(min_length=1)]
CapName = Literal["Large", "Mid", "Small", "Micro", "Unclassified"]
Category = Literal["Broad based", "Sectoral", "Thematic", "Strategy"]


class Row(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)


class CompanyRow(Row):
    company_id: Text
    name: Text
    symbol: str | None = None
    isin: str | None = Field(default=None, pattern=r"^IN[A-Z0-9]{9}\d$")
    listed: bool

    @model_validator(mode="after")
    def _listed_needs_isin(self) -> CompanyRow:
        if self.listed != (self.isin is not None):
            raise ValueError("listed companies need an ISIN and unlisted ones must not have one")
        return self


class IsinRow(Row):
    """Every ISIN a company has had. A split or restructuring can change it."""

    company_id: Text
    isin: str = Field(pattern=r"^IN[A-Z0-9]{9}\d$")
    first_seen: IsoDate


class SectorRow(Row):
    name: Text
    app_sector: Text


class GroupRow(Row):
    name: Text


class Period(Row):
    company_id: Text
    start: IsoDate = Field(alias="from")
    end: IsoDate | None = Field(default=None, alias="to")
    source: Text

    @model_validator(mode="after")
    def _ends_after_start(self) -> Period:
        if self.end is not None and self.end < self.start:
            raise ValueError("'to' is before 'from'")
        return self


class InSectorRow(Period):
    sector: Text


class CapRow(Period):
    cap: CapName


class IndexRow(Row):
    """One NSE equity index. Without a ``file`` NSE publishes no members, so it is not loaded."""

    name: Text
    category: Category
    file: str | None = None
    companies: int | None = Field(default=None, gt=0)
    note: str | None = None

    @model_validator(mode="after")
    def _file_needs_a_size(self) -> IndexRow:
        if (self.file is None) != (self.companies is None):
            raise ValueError("file and companies must both be filled in, or both empty")
        return self


class MemberRow(Period):
    index: Text


class Reviewed(Row):
    reviewed: Literal["yes", "no"]
    note: str | None = None


class PartOfRow(Reviewed, Period):
    group: Text


class OwnsRow(Reviewed):
    """A draft may be incomplete. ``reviewed=yes`` requires every field."""

    owner_id: Text
    owned_id: Text
    percent: float | None = Field(default=None, gt=0, le=100)
    as_of: IsoDate | None = None
    source: str | None = None

    @model_validator(mode="after")
    def _reviewed_rows_are_complete(self) -> OwnsRow:
        if self.owner_id == self.owned_id:
            raise ValueError("a company cannot own itself")
        if self.reviewed == "yes" and None in (self.percent, self.as_of, self.source):
            raise ValueError("a reviewed row needs percent, as_of and source")
        return self


FILES: dict[str, type[Row]] = {
    "companies": CompanyRow,
    "isins": IsinRow,
    "sectors": SectorRow,
    "groups": GroupRow,
    "indices": IndexRow,
    "in_sector": InSectorRow,
    "caps": CapRow,
    "index_members": MemberRow,
    "group_members": PartOfRow,
    "ownership": OwnsRow,
}


def columns(model: type[Row]) -> list[str]:
    order = {"company_id": 0, "owner_id": 0, "owned_id": 1}
    names = [info.alias or name for name, info in model.model_fields.items()]
    last = {"from": 5, "to": 6, "source": 7, "reviewed": 8, "note": 9}
    return sorted(names, key=lambda n: order.get(n, last.get(n, 0)))


def read_rows(name: str, folder: Path = SOURCE) -> list[Any]:
    path = folder / f"{name}.csv"
    if not path.exists():
        raise GraphError(f"missing source file {path}")
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for line, raw in enumerate(csv.DictReader(handle), start=2):
            cells = {k: (v.strip() or None) if v is not None else None for k, v in raw.items()}
            try:
                rows.append(FILES[name].model_validate(cells))
            except ValidationError as exc:
                first = exc.errors(include_url=False)[0]
                where = ".".join(str(part) for part in first["loc"])
                raise GraphError(f"{path.name} line {line}: {where} {first['msg']}") from None
    return rows


def write_rows(name: str, rows: Iterable[Row], folder: Path = SOURCE) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    fields = columns(FILES[name])
    plain = [row.model_dump(by_alias=True) for row in rows]
    with (folder / f"{name}.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(fields)
        for item in plain:
            writer.writerow([_cell(item[f]) for f in fields])


def _cell(value: object) -> str:
    if value is None:
        return ""
    return str(value).lower() if isinstance(value, bool) else str(value)


# ----------------------------------------------------------------------------- snapshot

Key = tuple[str, ...]
Props = dict[str, Any]


@dataclass(frozen=True)
class NodeSpec:
    key: str
    props: tuple[str, ...] = ()


@dataclass(frozen=True)
class LinkSpec:
    start: str
    end: str
    key: str  # the relationship property that tells two periods of one link apart
    props: tuple[str, ...]
    dates: tuple[str, ...]


NODES = {
    "Company": NodeSpec("company_id", ("name", "symbol", "isin", "listed")),
    "Group": NodeSpec("name"),
    "Sector": NodeSpec("name", ("app_sector",)),
    "Cap": NodeSpec("name"),
    "Index": NodeSpec("name", ("category",)),
}
_PERIOD = ("to", "source")
LINKS = {
    "OWNS": LinkSpec("Company", "Company", "as_of", ("percent", "source"), ("as_of",)),
    "PART_OF": LinkSpec("Company", "Group", "from", _PERIOD, ("from", "to")),
    "IN_SECTOR": LinkSpec("Company", "Sector", "from", _PERIOD, ("from", "to")),
    "HAS_CAP": LinkSpec("Company", "Cap", "from", _PERIOD, ("from", "to")),
    "MEMBER_OF": LinkSpec("Company", "Index", "from", _PERIOD, ("from", "to")),
}


@dataclass
class Snapshot:
    """Everything in the graph: ``kind -> key -> properties`` (empty values left out)."""

    items: dict[str, dict[Key, Props]] = field(
        default_factory=lambda: {kind: {} for kind in (*NODES, *LINKS)}
    )

    def add(self, kind: str, key: Key, props: Props) -> None:
        if key in self.items[kind]:
            raise GraphError(f"duplicate {kind}: {' / '.join(key)}")
        self.items[kind][key] = {k: v for k, v in props.items() if v is not None}

    def counts(self) -> dict[str, int]:
        return {kind: len(found) for kind, found in self.items.items()}

    def fingerprint(self) -> str:
        """The same for two graphs exactly when their contents are the same."""
        plain = {k: sorted([list(key), p] for key, p in v.items()) for k, v in self.items.items()}
        return hashlib.sha256(json.dumps(plain, sort_keys=True).encode()).hexdigest()[:16]


@dataclass
class Difference:
    missing: list[tuple[str, Key, Props]] = field(default_factory=list)
    changed: list[tuple[str, Key, Props]] = field(default_factory=list)
    only_in_graph: list[tuple[str, Key]] = field(default_factory=list)

    @property
    def same(self) -> bool:
        return not (self.missing or self.changed or self.only_in_graph)


def compare(source: Snapshot, graph: Snapshot) -> Difference:
    result = Difference()
    for kind in (*NODES, *LINKS):
        wanted, found = source.items[kind], graph.items[kind]
        for key, props in wanted.items():
            if key not in found:
                result.missing.append((kind, key, props))
            elif found[key] != props:
                result.changed.append((kind, key, props))
        result.only_in_graph += [(kind, key) for key in found if key not in wanted]
    return result


def read_source(folder: Path = SOURCE) -> Snapshot:
    """The master copy. Rows that are not reviewed are left out."""
    snap = Snapshot()
    for c in read_rows("companies", folder):
        snap.add("Company", (c.company_id,), c.model_dump(exclude={"company_id"}))
    for s in read_rows("sectors", folder):
        snap.add("Sector", (s.name,), {"app_sector": s.app_sector})
    for g in read_rows("groups", folder):
        snap.add("Group", (g.name,), {})
    for name in CapName.__args__:  # type: ignore[attr-defined]
        snap.add("Cap", (name,), {})
    for i in read_rows("indices", folder):
        if i.file:
            snap.add("Index", (i.name,), {"category": i.category})

    def period(kind: str, end: str, row: Any) -> None:
        snap.add(kind, (row.company_id, end, row.start), {"to": row.end, "source": row.source})

    for row in read_rows("in_sector", folder):
        period("IN_SECTOR", row.sector, row)
    for row in read_rows("caps", folder):
        period("HAS_CAP", row.cap, row)
    for row in read_rows("index_members", folder):
        period("MEMBER_OF", row.index, row)
    for row in read_rows("group_members", folder):
        if row.reviewed == "yes":
            period("PART_OF", row.group, row)
    for row in read_rows("ownership", folder):
        if row.reviewed == "yes":
            props = {"percent": row.percent, "source": row.source}
            snap.add("OWNS", (row.owner_id, row.owned_id, row.as_of), props)
    _check_links(snap)
    _check_isins(snap, read_rows("isins", folder))
    return snap


def _check_links(snap: Snapshot) -> None:
    periods: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for kind, spec in LINKS.items():
        for key, props in snap.items[kind].items():
            for label, identity in ((spec.start, key[0]), (spec.end, key[1])):
                if (identity,) not in snap.items[label]:
                    raise GraphError(f"{kind} mentions unknown {label} {identity!r}")
            if kind != "OWNS":
                # A company has one sector and one cap at a time, but many indices and groups.
                scope = "" if kind in ("IN_SECTOR", "HAS_CAP") else f" {key[1]}"
                span = (key[2], props.get("to", "9999-12-31"))
                periods.setdefault((f"{kind}{scope}", key[0]), []).append(span)
    for (kind, company), spans in periods.items():
        spans.sort()
        if any(later[0] < earlier[1] for earlier, later in itertools.pairwise(spans)):
            raise GraphError(f"{company} has overlapping {kind} periods")


def _check_isins(snap: Snapshot, history: list[IsinRow]) -> None:
    owner: dict[str, str] = {}
    for row in history:
        if owner.setdefault(row.isin, row.company_id) != row.company_id:
            raise GraphError(f"ISIN {row.isin} belongs to two companies")
    for (company,), props in snap.items["Company"].items():
        if "isin" in props and owner.get(props["isin"]) != company:
            raise GraphError(f"{company}: ISIN {props['isin']} is missing from isins.csv")


# ----------------------------------------------------------------------------- Neo4j


def settings() -> Settings:
    """Reads the repository's own .env, whatever folder the script is started from."""
    return Settings(_env_file=REPO / ".env")  # type: ignore[call-arg]


@contextmanager
def connect() -> Iterator[Any]:
    try:
        from neo4j import GraphDatabase
        from neo4j.exceptions import AuthError, DriverError, Neo4jError
    except ImportError:
        raise GraphError("the neo4j driver is not installed; run: uv sync --extra graph") from None
    config = settings()
    if config.neo4j_password is None:
        raise GraphError("NEO4J_PASSWORD is not set in .env")
    auth = (config.neo4j_user, config.neo4j_password.get_secret_value())
    try:
        with (
            GraphDatabase.driver(config.neo4j_uri, auth=auth) as driver,
            driver.session(database=config.neo4j_database) as session,
        ):
            driver.verify_connectivity()
            yield session
    except AuthError:
        raise GraphError("Neo4j refused NEO4J_USER or NEO4J_PASSWORD") from None
    except (DriverError, Neo4jError) as exc:
        detail = getattr(exc, "code", None) or type(exc).__name__
        raise GraphError(
            f"Neo4j problem at {config.neo4j_uri}: {detail}. Is the instance started in Desktop?"
        ) from exc


def apply_schema(session: Any) -> None:
    for path in sorted(SCHEMA.glob("*.cypher")):
        lines = path.read_text("utf-8").splitlines()
        text = "\n".join(line for line in lines if not line.strip().startswith("//"))
        for statement in filter(None, (part.strip() for part in text.split(";"))):
            session.run(statement).consume()


def read_graph(session: Any) -> Snapshot:
    snap = Snapshot()
    known = [*NODES]
    odd = session.run(
        "MATCH (n) WHERE size(labels(n)) <> 1 OR NOT labels(n)[0] IN $known RETURN count(n) AS n",
        known=known,
    ).single()["n"]
    strange = session.run(
        "MATCH ()-[r]->() WHERE NOT type(r) IN $known RETURN count(r) AS n", known=[*LINKS]
    ).single()["n"]
    if odd or strange:
        raise GraphError(
            f"Neo4j holds {odd} nodes and {strange} links of kinds that are not in the source"
        )
    for label, node in NODES.items():
        for row in session.run(f"MATCH (n:`{label}`) RETURN properties(n) AS p"):
            props = dict(row["p"])
            snap.add(label, (str(props.pop(node.key, None)),), props)
    for kind, link in LINKS.items():
        query = (
            f"MATCH (a)-[r:{kind}]->(b) RETURN labels(a)[0] AS la, labels(b)[0] AS lb, "
            f"a.{NODES[link.start].key} AS a, b.{NODES[link.end].key} AS b, properties(r) AS p"
        )
        for row in session.run(query):
            if (row["la"], row["lb"]) != (link.start, link.end):
                raise GraphError(f"Neo4j has a {kind} link between {row['la']} and {row['lb']}")
            props = {k: str(v) if k in link.dates else v for k, v in dict(row["p"]).items()}
            snap.add(kind, (row["a"], row["b"], props.pop(link.key, "None")), props)
    return snap


def write_graph(tx: Any, changes: list[tuple[str, Key, Props]]) -> None:
    """Creates or updates only what differs. Never deletes a node or a link."""
    by_kind: dict[str, list[Props]] = {}
    for kind, key, props in changes:
        by_kind.setdefault(kind, []).append({"key": list(key), "props": props})
    for kind in (*NODES, *LINKS):  # nodes first
        rows = by_kind.get(kind, [])
        for at in range(0, len(rows), BATCH):
            tx.run(_write_query(kind), rows=rows[at : at + BATCH]).consume()


def _write_query(kind: str) -> str:
    if kind in NODES:
        node = NODES[kind]
        sets = ", ".join(f"n.{p} = row.props.{p}" for p in node.props)
        return f"UNWIND $rows AS row MERGE (n:`{kind}` {{{node.key}: row.key[0]}})" + (
            f" SET {sets}" if sets else ""
        )
    link = LINKS[kind]
    sets = ", ".join(
        f"r.{p} = date(row.props.{p})" if p in link.dates else f"r.{p} = row.props.{p}"
        for p in link.props
    )
    return (
        "UNWIND $rows AS row "
        f"MATCH (a:`{link.start}` {{{NODES[link.start].key}: row.key[0]}}) "
        f"MATCH (b:`{link.end}` {{{NODES[link.end].key}: row.key[1]}}) "
        f"MERGE (a)-[r:{kind} {{{link.key}: date(row.key[2])}}]->(b) SET {sets}"
    )


# ----------------------------------------------------------------------------- reporting


def report(source: Snapshot, graph: Snapshot) -> bool:
    difference = compare(source, graph)
    print(f"{'':12}{'source':>8}{'Neo4j':>8}")
    in_graph = graph.counts()
    for kind, count in source.counts().items():
        print(f"{kind:12}{count:>8}{in_graph[kind]:>8}")
    print(f"{'fingerprint':12} {source.fingerprint()}  {graph.fingerprint()}")
    for title, entries in (
        ("missing from Neo4j", [(k, key) for k, key, _ in difference.missing]),
        ("different in Neo4j", [(k, key) for k, key, _ in difference.changed]),
        ("ONLY in Neo4j", difference.only_in_graph),
    ):
        if entries:
            print(f"\n{len(entries)} {title}:")
            for kind, key in entries[:20]:
                print(f"  {kind} {' / '.join(key)}")
            if len(entries) > 20:
                print(f"  ... and {len(entries) - 20} more")
    print("\nOK: Neo4j matches the source files." if difference.same else "\nNOT the same.")
    return difference.same


def cli(main: Any) -> None:
    try:
        sys.exit(main())
    except GraphError as exc:
        sys.exit(f"Stopped: {exc}")

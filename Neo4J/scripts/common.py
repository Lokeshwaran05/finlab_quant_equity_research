"""Shared by every graph script: the source CSVs, the graphs, and the comparison between them.

There are two graphs, each in its own Neo4j database: companies and mutual funds.

Both sides are read into the same ``Snapshot`` shape, so loading, verifying and exporting all
rest on one comparison. No LLM is involved anywhere.
"""

from __future__ import annotations

import argparse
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
MASTER_ENV = Path.home() / ".secrets" / "master.env"
EQUITY_DIR = GRAPH_DIR / "equity"
SOURCE = EQUITY_DIR / "source"
EXPORTS = EQUITY_DIR / "exports"
FUND_DIR = GRAPH_DIR / "mutual_funds"
FUND_SOURCE = FUND_DIR / "source"
FUND_RAW = FUND_DIR / "raw"
FUND_EXPORTS = FUND_DIR / "exports"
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


class Span(Row):
    start: IsoDate = Field(alias="from")
    end: IsoDate | None = Field(default=None, alias="to")
    source: Text

    @model_validator(mode="after")
    def _ends_after_start(self) -> Span:
        if self.end is not None and self.end < self.start:
            raise ValueError("'to' is before 'from'")
        return self


class Period(Span):
    company_id: Text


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


class InSectorRow(Reviewed, Period):
    """NSE's own sectors need no review. A sector added by hand waits as ``reviewed=no``."""

    sector: Text
    reviewed: Literal["yes", "no"] = "yes"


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


# Mutual funds. ``source`` names the raw file, which raw_manifest.csv describes.

FundIsin = Annotated[str, Field(pattern=r"^INF[A-Z0-9]{8}\d$")]
AmfiCode = Annotated[str, Field(pattern=r"^\d+$")]


class RawFileRow(Row):
    """One official file, exactly as downloaded into raw/."""

    file: Text
    url: Text
    publisher: Text
    as_of: IsoDate
    downloaded_at: Text
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    rows: int = Field(gt=0)
    note: str | None = None


class FundHouseRow(Row):
    name: Text
    company: Text
    first_seen: IsoDate
    source: Text


class FundCategoryRow(Row):
    """A SEBI scheme category. "Small Cap Fund" is not the company size "Small"."""

    name: Text
    asset_class: Literal["Equity"]
    mandate_rule: str | None = None
    as_of: IsoDate
    source: Text
    note: str | None = None


class CategoryLabelRow(Row):
    """AMFI's wording of a category, old or new, and the category it stands for."""

    amfi_label: Text
    category: Text


class SchemeRow(Row):
    """``scheme_id`` never changes. It starts as the lowest AMFI code first seen."""

    scheme_id: str = Field(pattern=r"^MF-\d+(-\d+)?$")
    name: Text
    inception_date: IsoDate | None = None
    first_seen: IsoDate
    source: Text


class PlanRow(Reviewed):
    """What an investor buys. AMFI's own words are kept in the two ``_label`` columns."""

    amfi_code: AmfiCode
    name: Text
    plan: Literal["Direct", "Regular"] | None = None
    option: Literal["Growth", "IDCW", "Bonus"] | None = None
    plan_label: str | None = None
    option_label: str | None = None
    isin: FundIsin | None = None
    isin_reinvestment: FundIsin | None = None
    first_seen: IsoDate
    source: Text

    @model_validator(mode="after")
    def _reviewed_rows_are_complete(self) -> PlanRow:
        # A reinvestment-only plan has just the second ISIN.
        if self.reviewed == "yes" and not (
            self.plan and self.option and (self.isin or self.isin_reinvestment)
        ):
            raise ValueError("a reviewed plan needs plan, option and an ISIN")
        return self


class OffersRow(Span):
    fund_house: Text
    scheme_id: Text


class InCategoryRow(Span):
    scheme_id: Text
    category: Text
    amfi_label: Text


class HasPlanRow(Span):
    scheme_id: Text
    amfi_code: AmfiCode


class SchemeHistoryRow(Row):
    """What changed: old names, codes and labels, and which scheme took over a merged one."""

    scheme_id: Text
    what: Literal[
        "name",
        "plan name",
        "plan",
        "option",
        "isin",
        "isin_reinvestment",
        "launch date",
        "category label",
        "code moved",
        "merged",  # old = the scheme that ended, new = the scheme that continues
        "split",  # old = the scheme that keeps its ID, new = the name of the new scheme
        "unclear",  # new = why a loaded plan is no longer clear; its last clear values stay
    ]
    old: str | None = None
    new: str | None = None
    date: IsoDate
    source: Text


AssetType = Literal[
    "Equity",
    "Unlisted equity",
    "Foreign security",
    "REIT",
    "InvIT",
    "Preference share",
    "Corporate bond",
    "Securitised debt",
    "Government bond",
    "Treasury bill",
    "Commercial paper",
    "Certificate of deposit",
    "Mutual fund unit",
    "AIF unit",
    "Future",
    "Option",
    "Deposit",
    "TREPS",
    "Cash",
]
# Kept in holdings.csv only: they are not something that two funds can both hold.
CSV_ONLY = ("Future", "Option", "Deposit", "TREPS", "Cash")


class PortfolioSheetRow(Row):
    """Where one scheme is in a fund house's monthly file. Written by hand, checked on reading."""

    scheme_id: Text
    layout: Text
    sheet: Text
    fund_name: Text  # exactly as the sheet writes it


class PortfolioRow(Row):
    """One scheme's portfolio on one month-end. ``aum_lakh`` is the file's own grand total."""

    scheme_id: Text
    as_of: IsoDate
    aum_lakh: float = Field(gt=0)
    rows: int = Field(gt=0)
    source: Text


class HoldingRow(Row):
    """One line of a portfolio. Money is in lakh rupees and percent is of net assets."""

    scheme_id: Text
    as_of: IsoDate
    line: int = Field(gt=0)  # the row number in the sheet
    name: Text
    isin: str | None = Field(default=None, pattern=r"^[A-Z]{2}[A-Z0-9]{9}\d$")
    asset_type: AssetType
    section: Text  # the file's own headings
    industry: str | None = None
    credit_rating: str | None = None
    quantity: int | float | None = None
    market_value: float
    percent: float | None = None  # empty if the file only says "less than 0.005%"
    in_total: bool  # false for futures that the file lists below its grand total
    source: Text

    @model_validator(mode="after")
    def _securities_have_an_isin(self) -> HoldingRow:
        if self.asset_type not in CSV_ONLY and not (self.isin and self.quantity):
            raise ValueError(f"{self.name!r} needs an ISIN and a quantity")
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
    "raw_manifest": RawFileRow,
    "fund_houses": FundHouseRow,
    "fund_categories": FundCategoryRow,
    "fund_category_labels": CategoryLabelRow,
    "schemes": SchemeRow,
    "scheme_plans": PlanRow,
    "scheme_houses": OffersRow,
    "scheme_categories": InCategoryRow,
    "scheme_plan_links": HasPlanRow,
    "scheme_history": SchemeHistoryRow,
    "portfolio_sheets": PortfolioSheetRow,
    "portfolios": PortfolioRow,
    "holdings": HoldingRow,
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
    dates: tuple[str, ...] = ()


@dataclass(frozen=True)
class LinkSpec:
    start: str
    end: str
    key: str  # the relationship property that tells two periods of one link apart
    props: tuple[str, ...]
    dates: tuple[str, ...]
    single: Literal["", "start", "end"] = ""  # the end that has one such link at a time


NODES = {
    "Company": NodeSpec("company_id", ("name", "symbol", "isin", "listed")),
    "Group": NodeSpec("name"),
    "Sector": NodeSpec("name", ("app_sector",)),
    "Cap": NodeSpec("name"),
    "Index": NodeSpec("name", ("category",)),
    "FundHouse": NodeSpec("name", ("company",)),
    "Scheme": NodeSpec(
        "scheme_id",
        ("name", "inception_date", "aum_cr", "aum_as_of"),
        ("inception_date", "aum_as_of"),
    ),
    "FundCategory": NodeSpec("name", ("asset_class", "mandate_rule")),
    "Plan": NodeSpec("amfi_code", ("name", "plan", "option", "isin", "isin_reinvestment")),
    "Security": NodeSpec("isin", ("name", "asset_type")),
}
_PERIOD = ("to", "source")
LINKS = {
    "OWNS": LinkSpec("Company", "Company", "as_of", ("percent", "source"), ("as_of",)),
    "PART_OF": LinkSpec("Company", "Group", "from", _PERIOD, ("from", "to")),
    "IN_SECTOR": LinkSpec("Company", "Sector", "from", _PERIOD, ("from", "to"), "start"),
    "HAS_CAP": LinkSpec("Company", "Cap", "from", _PERIOD, ("from", "to"), "start"),
    "MEMBER_OF": LinkSpec("Company", "Index", "from", _PERIOD, ("from", "to")),
    "OFFERS": LinkSpec("FundHouse", "Scheme", "from", _PERIOD, ("from", "to"), "end"),
    "IN_CATEGORY": LinkSpec(
        "Scheme", "FundCategory", "from", (*_PERIOD, "amfi_label"), ("from", "to"), "start"
    ),
    "HAS_PLAN": LinkSpec("Scheme", "Plan", "from", _PERIOD, ("from", "to"), "end"),
    "HOLDS": LinkSpec(
        "Scheme",
        "Security",
        "as_of",
        ("percent", "quantity", "market_value", "credit_rating", "source"),
        ("as_of",),
    ),
    "ISSUED_BY": LinkSpec("Security", "Company", "from", ("source",), ("from",), "start"),
}


@dataclass(frozen=True)
class Graph:
    """One Neo4j database: which setting names it, and which kinds of NODES and LINKS it holds.

    ``folder`` has its source/, schema/, queries/ and exports/.
    """

    name: str
    setting: str
    folder: Path
    nodes: tuple[str, ...]
    links: tuple[str, ...]

    @property
    def kinds(self) -> tuple[str, ...]:
        return (*self.nodes, *self.links)


COMPANIES = Graph(
    "companies",
    "neo4j_database",
    EQUITY_DIR,
    ("Company", "Group", "Sector", "Cap", "Index"),
    ("OWNS", "PART_OF", "IN_SECTOR", "HAS_CAP", "MEMBER_OF"),
)
FUNDS = Graph(
    "funds",
    "neo4j_fund_database",
    FUND_DIR,
    ("FundHouse", "Scheme", "FundCategory", "Plan", "Security", "Company", "Group"),
    ("OFFERS", "IN_CATEGORY", "HAS_PLAN", "HOLDS", "ISSUED_BY", "PART_OF"),
)
GRAPHS = {graph.name: graph for graph in (COMPANIES, FUNDS)}


@dataclass
class Snapshot:
    """Everything in one graph: ``kind -> key -> properties`` (empty values left out)."""

    graph: Graph = COMPANIES
    items: dict[str, dict[Key, Props]] = field(init=False)

    def __post_init__(self) -> None:
        self.items = {kind: {} for kind in self.graph.kinds}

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
    for kind in source.graph.kinds:
        wanted, found = source.items[kind], graph.items[kind]
        for key, props in wanted.items():
            if key not in found:
                result.missing.append((kind, key, props))
            elif found[key] != props:
                result.changed.append((kind, key, props))
        result.only_in_graph += [(kind, key) for key in found if key not in wanted]
    return result


def read_source(folder: Path | None = None, graph: Graph = COMPANIES) -> Snapshot:
    """The master copy. Rows that are not reviewed are left out."""
    folder = folder or graph.folder / "source"
    return _read_companies(folder) if graph is COMPANIES else _read_funds(folder)


def _read_companies(folder: Path) -> Snapshot:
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
        if row.reviewed == "yes":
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


def _read_funds(folder: Path) -> Snapshot:
    snap = Snapshot(FUNDS)
    sizes: dict[str, Props] = {}
    for f in sorted(read_rows("portfolios", folder), key=lambda f: f.as_of):  # the newest wins
        sizes[f.scheme_id] = {"aum_cr": round(f.aum_lakh / 100, 4), "aum_as_of": f.as_of}
    for h in read_rows("fund_houses", folder):
        snap.add("FundHouse", (h.name,), {"company": h.company})
    for c in read_rows("fund_categories", folder):
        props = {"asset_class": c.asset_class, "mandate_rule": c.mandate_rule}
        snap.add("FundCategory", (c.name,), props)
    for s in read_rows("schemes", folder):
        props = {"name": s.name, "inception_date": s.inception_date}
        snap.add("Scheme", (s.scheme_id,), props | sizes.get(s.scheme_id, {}))
    waiting = set()
    for p in read_rows("scheme_plans", folder):
        if p.reviewed == "no":
            waiting.add(p.amfi_code)
            continue
        snap.add("Plan", (p.amfi_code,), {name: getattr(p, name) for name in NODES["Plan"].props})
    labels = {row.amfi_label: row.category for row in read_rows("fund_category_labels", folder)}
    for row in read_rows("scheme_houses", folder):
        props = {"to": row.end, "source": row.source}
        snap.add("OFFERS", (row.fund_house, row.scheme_id, row.start), props)
    for row in read_rows("scheme_categories", folder):
        # An ended link keeps the category it had, even if the wording was corrected later.
        if row.end is None and labels.get(row.amfi_label) != row.category:
            raise GraphError(
                f"{row.scheme_id}: {row.amfi_label!r} does not stand for {row.category!r} "
                "in fund_category_labels.csv"
            )
        props = {"to": row.end, "source": row.source, "amfi_label": row.amfi_label}
        snap.add("IN_CATEGORY", (row.scheme_id, row.category, row.start), props)
    for row in read_rows("scheme_plan_links", folder):
        if row.amfi_code not in waiting:
            props = {"to": row.end, "source": row.source}
            snap.add("HAS_PLAN", (row.scheme_id, row.amfi_code, row.start), props)
    _add_holdings(snap, read_rows("holdings", folder))
    _check_links(snap)
    _check_funds(snap, {row.file for row in read_rows("raw_manifest", folder)})
    return snap


def _add_holdings(snap: Snapshot, holdings: list[HoldingRow]) -> None:
    """Securities, and the company behind each one, found by ISIN only.

    Neo4j cannot link two databases, so the companies that funds hold, and their reviewed groups,
    are copied from the company graph's source files.
    """
    rows = [row for row in holdings if row.asset_type not in CSV_ONLY]
    if not rows:
        return
    folder = COMPANIES.folder / "source"
    companies = {c.company_id: c for c in read_rows("companies", folder)}
    company_of: dict[str, IsinRow] = {}
    for i in read_rows("isins", folder):
        if company_of.setdefault(i.isin, i).company_id != i.company_id:
            raise GraphError(f"ISIN {i.isin} belongs to two companies")
    held: set[str] = set()
    for row in sorted(rows, key=lambda r: (r.as_of, r.scheme_id, r.line)):
        isin = str(row.isin)
        known = snap.items["Security"].get((isin,))
        if known is None:
            match = company_of.get(isin)
            name = companies[match.company_id].name if match else row.name
            snap.add("Security", (isin,), {"name": name, "asset_type": row.asset_type})
            if match:
                held.add(match.company_id)
                key = (isin, match.company_id, match.first_seen)
                snap.add("ISSUED_BY", key, {"source": "isins.csv"})
        else:
            known["asset_type"] = row.asset_type  # the newest month counts: a share can list later
        props = {name: getattr(row, name) for name in LINKS["HOLDS"].props}
        same = snap.items["HOLDS"].get((row.scheme_id, isin, row.as_of))
        if same is None:
            snap.add("HOLDS", (row.scheme_id, isin, row.as_of), props)
            continue
        # One share on two lines, such as a locked-in part: one link with the sum of both.
        for name in ("percent", "quantity", "market_value"):
            if props[name] is not None:
                same[name] = round(same.get(name, 0) + props[name], 6)
    for company in sorted(held):
        props = companies[company].model_dump(exclude={"company_id"})
        snap.add("Company", (company,), props)
    for row in read_rows("group_members", folder):
        if row.reviewed == "yes" and row.company_id in held:
            if (row.group,) not in snap.items["Group"]:
                snap.add("Group", (row.group,), {})
            key = (row.company_id, row.group, row.start)
            snap.add("PART_OF", key, {"to": row.end, "source": row.source})


def _check_funds(snap: Snapshot, raw_files: set[str]) -> None:
    for label, kind, at in (
        ("Scheme", "OFFERS", 1),
        ("Scheme", "IN_CATEGORY", 0),
        ("Plan", "HAS_PLAN", 1),
    ):
        linked = {key[at] for key in snap.items[kind]}
        for (identity,) in snap.items[label]:
            if identity not in linked:
                raise GraphError(f"{label} {identity} has no {kind} link")
    for kind in ("OFFERS", "IN_CATEGORY", "HAS_PLAN", "HOLDS"):
        for key, props in snap.items[kind].items():
            if props["source"] not in raw_files:
                raise GraphError(f"{kind} {key}: {props['source']} is not in raw_manifest.csv")
    owner: dict[str, str] = {}
    for (code,), props in snap.items["Plan"].items():
        for isin in filter(None, (props.get("isin"), props.get("isin_reinvestment"))):
            if owner.setdefault(isin, code) != code:
                raise GraphError(f"ISIN {isin} belongs to plans {owner[isin]} and {code}")


def _check_links(snap: Snapshot) -> None:
    periods: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for kind in snap.graph.links:
        spec = LINKS[kind]
        for key, props in snap.items[kind].items():
            for label, identity in ((spec.start, key[0]), (spec.end, key[1])):
                if (identity,) not in snap.items[label]:
                    raise GraphError(f"{kind} mentions unknown {label} {identity!r}")
            if spec.key == "from":
                # A company has one sector and one cap at a time, but many indices and groups.
                scope = "" if spec.single else f" {key[1]}"
                one = key[1] if spec.single == "end" else key[0]
                span = (key[2], props.get("to", "9999-12-31"))
                periods.setdefault((f"{kind}{scope}", one), []).append(span)
    for (kind, identity), spans in periods.items():
        spans.sort()
        if any(later[0] < earlier[1] for earlier, later in itertools.pairwise(spans)):
            raise GraphError(f"{identity} has overlapping {kind} periods")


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
    """The PC's master.env, then the repository's own .env if there is one, which wins."""
    return Settings(_env_file=(MASTER_ENV, REPO / ".env"))  # type: ignore[call-arg]


@contextmanager
def connect(graph: Graph = COMPANIES) -> Iterator[Any]:
    try:
        from neo4j import GraphDatabase
        from neo4j.exceptions import AuthError, DriverError, Neo4jError
    except ImportError:
        raise GraphError("the neo4j driver is not installed; run: uv sync --extra graph") from None
    config = settings()
    if config.neo4j_password is None:
        raise GraphError(f"NEO4J_PASSWORD is not set in {MASTER_ENV} or .env")
    if config.neo4j_database == config.neo4j_fund_database:
        raise GraphError("NEO4J_DATABASE and NEO4J_FUND_DATABASE must be two different databases")
    database = getattr(config, graph.setting)
    auth = (config.neo4j_user, config.neo4j_password.get_secret_value())
    try:
        with (
            GraphDatabase.driver(config.neo4j_uri, auth=auth) as driver,
            driver.session(database=database) as session,
        ):
            driver.verify_connectivity()
            yield session
    except AuthError:
        raise GraphError("Neo4j refused NEO4J_USER or NEO4J_PASSWORD") from None
    except (DriverError, Neo4jError) as exc:
        detail = getattr(exc, "code", None) or type(exc).__name__
        raise GraphError(
            f"Neo4j problem at {config.neo4j_uri}: {detail}. Is the instance started in Desktop, "
            f"and does the database {database!r} exist?"
        ) from exc


def apply_schema(session: Any, graph: Graph = COMPANIES) -> None:
    for path in sorted((graph.folder / "schema").glob("*.cypher")):
        lines = path.read_text("utf-8").splitlines()
        text = "\n".join(line for line in lines if not line.strip().startswith("//"))
        for statement in filter(None, (part.strip() for part in text.split(";"))):
            session.run(statement).consume()
    # Neo4j warns about a name it has never stored, such as "to" before any link has ended, as if it
    # were misspelled. Registering the names of the model stops that and stores no data.
    for kind in graph.links:
        link = LINKS[kind]
        session.run("CALL db.createRelationshipType($name)", name=kind).consume()
        for name in (link.key, *link.props):
            session.run("CALL db.createProperty($name)", name=name).consume()


def read_graph(session: Any, graph: Graph = COMPANIES) -> Snapshot:
    snap = Snapshot(graph)
    known = [*graph.nodes]
    odd = session.run(
        "MATCH (n) WHERE size(labels(n)) <> 1 OR NOT labels(n)[0] IN $known RETURN count(n) AS n",
        known=known,
    ).single()["n"]
    strange = session.run(
        "MATCH ()-[r]->() WHERE NOT type(r) IN $known RETURN count(r) AS n", known=[*graph.links]
    ).single()["n"]
    if odd or strange:
        raise GraphError(
            f"Neo4j holds {odd} nodes and {strange} links of kinds that are not in the source"
        )
    for label in graph.nodes:
        node = NODES[label]
        for row in session.run(f"MATCH (n:`{label}`) RETURN properties(n) AS p"):
            props = {k: str(v) if k in node.dates else v for k, v in dict(row["p"]).items()}
            snap.add(label, (str(props.pop(node.key, None)),), props)
    for kind in graph.links:
        link = LINKS[kind]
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
        sets = ", ".join(
            f"n.{p} = date(row.props.{p})" if p in node.dates else f"n.{p} = row.props.{p}"
            for p in node.props
        )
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


def chosen_graphs(description: str | None) -> list[Graph]:
    """Every script works on both graphs unless --graph names one."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--graph", choices=[*GRAPHS, "all"], default="all")
    wanted = parser.parse_args().graph
    return list(GRAPHS.values()) if wanted == "all" else [GRAPHS[wanted]]


def report(source: Snapshot, graph: Snapshot) -> bool:
    difference = compare(source, graph)
    print(f"--- {source.graph.name}")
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

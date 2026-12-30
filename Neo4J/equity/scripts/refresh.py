"""NSE index files and equity list -> source CSVs. Shows changes; writes only with --apply.

Each list comes from its own NSE file. Nothing is worked out from another index. ``from`` is the
day a membership was first seen here, because NSE publishes current members and not joining dates.
"""

import argparse
import csv
import io
import sys
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from common import (
    REPO,
    SOURCE,
    CapRow,
    CompanyRow,
    GraphError,
    GroupRow,
    InSectorRow,
    IsinRow,
    MemberRow,
    PartOfRow,
    SectorRow,
    cli,
    read_rows,
    read_source,
    write_rows,
)

BASE = "https://www.niftyindices.com/IndexConstituent/"
# Which indices to load, and each one's file, is set in source/indices.csv.
INDEX_FILES = {i.name: (i.file, i.companies) for i in read_rows("indices") if i.file}
BROAD_FILES = {i.file for i in read_rows("indices") if i.file and i.category == "Broad based"}
CAP_FILES = {
    "Large": ("ind_nifty100list.csv", 100),
    "Mid": ("ind_niftymidcap150list.csv", 150),
    "Small": ("ind_niftysmallcap250list.csv", 250),
    "Micro": ("ind_niftymicrocap250_list.csv", 250),
}
# NSE's list of every company on its main board. It has no industries.
EQUITY_LIST = REPO / "src" / "finlab_quant" / "data" / "EQUITY_L.csv"
GROUP_FILES = {"Tata": ("ind_nifty_tatalist.csv", 23)}
STALE_DAYS = 30
HEADER = ["Company Name", "Industry", "Symbol", "Series", "ISIN Code"]
# NSE industry -> the trading app's sector. Banks are the exception, handled per company there.
APP_SECTOR = {
    "Information Technology": "NIFTY_IT",
    "Healthcare": "NIFTY_PHARMA",
    "Fast Moving Consumer Goods": "NIFTY_FMCG",
    "Automobile and Auto Components": "NIFTY_AUTO",
    "Oil, Gas & Consumable Fuels": "NIFTY_ENERGY",
    "Power": "NIFTY_ENERGY",
    "Financial Services": "NIFTY_BANK (banks only)",
}
Listing = dict[str, str]


def parse(name: str, content: bytes, expected: int) -> list[Listing]:
    rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig", errors="replace"))))
    # NSE's site answers a wrong address with a web page and status 200.
    if not rows or list(rows[0]) != HEADER:
        raise ValueError("it is not NSE's constituent list")
    # During a demerger NSE holds the new company's place with a "Dummy" row and a made-up ISIN.
    dummies = [row for row in rows if row["ISIN Code"].startswith("DUM")]
    for row in dummies:
        print(f"{name}: skipped NSE placeholder {row['Company Name']!r}, not a real company")
    rows = [row for row in rows if row not in dummies]
    if abs(len(rows) - expected) > max(2, expected // 10):
        raise ValueError(f"it has {len(rows)} companies, not about {expected}")
    if len({row["ISIN Code"] for row in rows}) != len(rows):
        raise ValueError("it lists a company twice")
    return [{k: v.strip() for k, v in row.items()} for row in rows]


def unify_industries(files: dict[str, list[Listing]]) -> None:
    """Some NSE files drop commas from industry names. Keep the spelling that has them."""
    listings = [item for listing in files.values() for item in listing]
    spelling: dict[str, str] = {}
    for item in listings:
        plain = item["Industry"].replace(",", "")
        spelling[plain] = max(spelling.get(plain, ""), item["Industry"], key=len)
    for item in listings:
        item["Industry"] = spelling[item["Industry"].replace(",", "")]


def download(client: httpx.Client, name: str, expected: int) -> tuple[str, list[Listing]]:
    """The list and the time NSE last updated it. NSE sometimes answers with a web page: retry."""
    for attempt in range(3):
        try:
            response = client.get(BASE + name, follow_redirects=True)
            response.raise_for_status()
            listing = parse(name, response.content, expected)
        except (httpx.HTTPError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2)
        else:
            break
    modified = response.headers.get("last-modified")
    if modified is None:
        return "", listing
    published = parsedate_to_datetime(modified)
    # NSE does not update every file at each review, so say when a list may be out of date.
    if (datetime.now(UTC) - published).days > STALE_DAYS:
        print(f"{name}: WARNING, NSE last updated this file on {published.date()}")
    return published.isoformat(), listing


def fetch(folder: Path | None) -> dict[str, list[Listing]]:
    """Every list. A later one overrides the company names and industries of an earlier one, so
    the broad-based lists come last, and the newest of them at the very end."""
    wanted = dict([*INDEX_FILES.values(), *CAP_FILES.values(), *GROUP_FILES.values()])

    def get(entry: tuple[str, int]) -> tuple[str, str, list[Listing]]:
        name, expected = entry
        try:
            if folder is None:
                return (name, *download(client, name, expected))
            return name, "", parse(name, (folder / name).read_bytes(), expected)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise GraphError(
                f"could not use {name} ({exc}). Nothing was changed.\n"
                "If NSE really changed the number of companies, correct source/indices.csv. Else:\n"
                f"Save {BASE}{name} by hand, together with these files in one folder:\n  "
                + "\n  ".join(wanted)
                + "\nthen run: refresh.py --folder <that folder>"
            ) from None

    with (
        httpx.Client(timeout=30, headers={"User-Agent": "Mozilla/5.0"}) as client,
        ThreadPoolExecutor(4) as pool,
    ):
        found = sorted(pool.map(get, wanted.items()), key=lambda f: (f[0] in BROAD_FILES, f[1]))
    return {name: listing for name, _, listing in found}


def read_equity_list(path: Path = EQUITY_LIST) -> list[Listing]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = [{k.strip(): v.strip() for k, v in row.items()} for row in csv.DictReader(handle)]
    names = {"NAME OF COMPANY": "Company Name", "SYMBOL": "Symbol", "ISIN NUMBER": "ISIN Code"}
    return [{new: row[old] for old, new in names.items()} for row in rows]


class Companies:
    """Finds a company by any ISIN it has had, so an ISIN change does not create a duplicate."""

    def __init__(self, rows: list[CompanyRow], isins: list[IsinRow], today: str) -> None:
        self.rows = {row.company_id: row for row in rows}
        self.isins = list(isins)
        self.before = dict(self.rows)
        self._by_isin = {row.isin: row.company_id for row in isins}
        self._today = today

    def resolve(self, item: Listing) -> str:
        isin, symbol, name = item["ISIN Code"], item["Symbol"], item["Company Name"]
        company = self._by_isin.get(isin)
        if company is None:
            same_symbol = [r for r in self.rows.values() if r.symbol == symbol]
            if same_symbol and same_symbol[0].name != name:
                raise GraphError(
                    f"{symbol} now has ISIN {isin} and name {name!r}, but the source has "
                    f"{same_symbol[0].name!r}. If they are the same company, "
                    "add the new ISIN to isins.csv."
                )
            company = same_symbol[0].company_id if same_symbol else isin
            self.isins.append(IsinRow(company_id=company, isin=isin, first_seen=self._today))
            self._by_isin[isin] = company
        self.rows[company] = CompanyRow(
            company_id=company, name=name, symbol=symbol, isin=isin, listed=True
        )
        return company

    def add_unindexed(self, equities: Iterable[Listing], indexed: set[str]) -> None:
        """Companies that are in no index file. For the others the index files decide."""
        symbols = {self.rows[company].symbol for company in indexed}
        for item in equities:
            if self._by_isin.get(item["ISIN Code"]) in indexed:
                continue
            if item["Symbol"] in symbols:
                print(f"companies: {item['Symbol']} has ISIN {item['ISIN Code']} in EQUITY_L.csv")
                continue
            self.resolve(item)

    def notes(self) -> list[str]:
        found = []
        for company, old in self.before.items():
            new = self.rows[company]
            if (old.name, old.symbol) != (new.name, new.symbol):
                found.append(f"{old.symbol} {old.name!r} is now {new.symbol} {new.name!r}")
            if old.isin != new.isin:
                found.append(f"ISIN of {new.symbol} changed to {new.isin}")
        return found


def update(
    rows: list[Any], wanted: dict[tuple[str, str], str], today: str, make: Any, value: str
) -> tuple[list[Any], list[str], list[str]]:
    """End what is gone, add what is new, and keep every ended row."""
    result, started, ended, current = [], [], [], set()
    for row in rows:
        key = (row.company_id, getattr(row, value))
        if row.end is None and key in wanted:
            current.add(key)
        elif row.end is None:
            row = row.model_copy(update={"end": today})
            ended.append(f"{key[0]} left {key[1]}")
        result.append(row)
    for key in sorted(set(wanted) - current):
        result.append(make(key, wanted[key]))
        started.append(f"{key[0]} joined {key[1]}")
    result.sort(key=lambda r: (r.company_id, getattr(r, value), r.start))
    return result, started, ended


def rows_or_empty(name: str, folder: Path) -> list[Any]:
    return read_rows(name, folder) if (folder / f"{name}.csv").exists() else []


def refresh(
    files: dict[str, list[Listing]], folder: Path, today: str, equities: Iterable[Listing] = ()
) -> dict[str, list[Any]]:
    unify_industries(files)
    companies = Companies(rows_or_empty("companies", folder), rows_or_empty("isins", folder), today)
    member: dict[tuple[str, str], str] = {}
    cap: dict[tuple[str, str], str] = {}
    sector: dict[str, tuple[str, str]] = {}
    ids: dict[str, list[str]] = {}
    group: dict[tuple[str, str], str] = {}
    # Some thematic files use their own industry names. Only those of the broad lists count.
    standard = {item["Industry"] for name in BROAD_FILES for item in files[name]}
    for name, listing in files.items():
        ids[name] = [companies.resolve(item) for item in listing]
        for company, item in zip(ids[name], listing, strict=True):
            if item["Industry"] in standard:
                sector[company] = (item["Industry"], name)
    indexed = {company for found in ids.values() for company in found}
    companies.add_unindexed(equities, indexed)
    for lists, target in ((INDEX_FILES, member), (CAP_FILES, cap), (GROUP_FILES, group)):
        for value, (name, _) in lists.items():
            for company in ids[name]:
                target[(company, value)] = name
    capped = [company for company, _ in cap]
    if len(capped) != len(set(capped)):
        raise GraphError("a company is in two of NSE's cap lists")
    has_cap = set(capped)
    for row in companies.rows.values():
        if row.listed and row.company_id not in has_cap:
            cap[(row.company_id, "Unclassified")] = "not in any NSE cap list"
    industries = {(company, *found[:1]): found[1] for company, found in sector.items()}
    # A company that left every list keeps its last known sector: leaving is not a sector change.
    for row in rows_or_empty("in_sector", folder):
        if row.end is None and row.company_id not in sector:
            industries[(row.company_id, row.sector)] = row.source

    # NSE's files cover only the groups in GROUP_FILES. Rows of any other group were added by hand,
    # so a refresh keeps them as they are.
    members = rows_or_empty("group_members", folder)
    by_hand = [row for row in members if row.group not in GROUP_FILES]

    def maker(model: Any, value: str, **extra: str) -> Any:
        return lambda key, source: model.model_validate(
            {"company_id": key[0], value: key[1], "from": today, "source": source, **extra}
        )

    result: dict[str, list[Any]] = {}
    plan = (
        ("index_members", member, maker(MemberRow, "index"), "index"),
        ("caps", cap, maker(CapRow, "cap"), "cap"),
        ("in_sector", industries, maker(InSectorRow, "sector"), "sector"),
        ("group_members", group, maker(PartOfRow, "group", reviewed="no"), "group"),
    )
    symbols = {c: r.symbol or c for c, r in companies.rows.items()}
    for name, wanted, make, value in plan:
        old = rows_or_empty(name, folder)
        if name == "group_members":
            old = [row for row in old if row.group in GROUP_FILES]
        if name == "in_sector":  # NSE's own sector replaces one still waiting for review
            old = [r for r in old if r.reviewed == "yes" or r.end or r.company_id not in sector]
        result[name], started, ended = update(old, wanted, today, make, value)
        print(f"{name}: {len(started)} new, {len(ended)} ended")
        for text in (ended + started)[:15] if old else []:
            company, rest = text.split(" ", 1)
            print(f"  {symbols[company]} {rest}")
    result["group_members"] = [
        row if row.note else row.model_copy(update={"note": companies.rows[row.company_id].name})
        for row in sorted(
            result["group_members"] + by_hand, key=lambda r: (r.company_id, r.group, r.start)
        )
    ]
    for note in companies.notes():
        print(f"companies: {note}")
    old_sectors = {row.name for row in rows_or_empty("sectors", folder)}
    names = sorted(old_sectors | {name for _, name in industries})
    result["sectors"] = [SectorRow(name=n, app_sector=APP_SECTOR.get(n, "GENERAL")) for n in names]
    result["indices"] = read_rows("indices")
    old_groups = {row.name for row in rows_or_empty("groups", folder)}
    result["groups"] = [GroupRow(name=name) for name in sorted(old_groups | set(GROUP_FILES))]
    result["companies"] = sorted(companies.rows.values(), key=lambda r: r.company_id)
    result["isins"] = sorted(companies.isins, key=lambda r: (r.company_id, r.first_seen))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, help="use files saved by hand from this folder")
    parser.add_argument("--apply", action="store_true", help="write the changes to source/")
    options = parser.parse_args()
    today = date.today().isoformat()  # noqa: DTZ011 - the user's own calendar day
    result = refresh(fetch(options.folder), SOURCE, today, read_equity_list())
    if not options.apply:
        print("\nNothing written. Run again with --apply to update the source files.")
        return 0
    for name, rows in result.items():
        write_rows(name, rows)
    if (SOURCE / "ownership.csv").exists():
        read_source()
    print("\nSource files updated. Review them, then run load.py and verify.py.")
    return 0


if __name__ == "__main__":
    cli(main)

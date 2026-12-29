"""Monthly portfolio files in raw/<date>/ -> holdings CSVs. Writes only with --apply.

Every fund house has its own layout, described in LAYOUTS. The type of a holding comes from the
heading above it, never from its name. A heading, column or total that does not fit stops the run.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from common import (
    COMPANIES,
    CSV_ONLY,
    FUND_RAW,
    FUND_SOURCE,
    GraphError,
    HoldingRow,
    PortfolioRow,
    PortfolioSheetRow,
    cli,
    read_rows,
    write_rows,
)
from refresh_funds import add_to_manifest, check_together, manifest_rows, rows_or_empty

URLS = "portfolio_urls.csv"  # in raw/<date>/: file, url, publisher and note of each portfolio file
FILE = re.compile(r"([a-z]+)_portfolio_(\d{4}-\d{2}-\d{2})\.xlsx")
ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}\d")
NOTHING = {"", "-", "N.A.", "NIL", "Nil"}
NEARLY_ZERO = re.compile(r"[#$^*@](0\.00%)?")  # printed instead of a percent below 0.005


@dataclass(frozen=True)
class Layout:
    """How one fund house writes a portfolio sheet. Cells are (row, column), counted from 1."""

    fund_at: tuple[int, int]
    day_at: tuple[int, int]
    day_format: str
    columns: dict[str, str]  # our field -> the exact column title
    parts: dict[str, dict[str, str]]  # main heading -> heading below it ("" for none) -> asset type
    totals: dict[str, str]  # the text of a total -> what it adds up: heading, part or everything
    ends: tuple[str, ...]
    percent_unit: Decimal  # the smallest step in the percent column
    percent_times: int = 1
    loose: dict[str, str] = field(default_factory=dict)  # lines that stand below no heading
    headings_in: str = "name"  # the column with the headings and totals


LISTED = "Equity"
LAYOUTS = {
    "quant": Layout(
        fund_at=(2, 3),
        day_at=(4, 3),
        day_format="MONTHLY PORTFOLIO STATEMENT AS ON %d %b %Y",
        columns={
            "name": "NAME OF THE INSTRUMENT",
            "isin": "ISIN",
            "credit_rating": "RATING",
            "industry": "INDUSTRY",
            "quantity": "QUANTITY",
            "market_value": "MARKET VALUE(Rs.in Lakhs)",
            "percent": "% to NAV",
        },
        parts={
            "EQUITY & EQUITY RELATED": {
                "(a) Listed / awaiting listing on Stock Exchanges": LISTED,
                "(b) Unlisted": "Unlisted equity",
                "(c) REIT": "REIT",
            },
            "DERIVATIVES": {
                "(a) Index / Stock Futures": "Future",
                "(b) Index / Stock Options": "Option",
                "(c) Commodity Futures": "Future",
                "(d) Commodity Option": "Option",
            },
            "DEBT INSTRUMENTS": {
                "(a) Listed / awaited listed on Stock Exchanges": "Corporate bond",
                "(b) Unlisted / Privately Placed": "Corporate bond",
                "(c) Securitised Debt Instruments": "Securitised debt",
            },
            "MONEY MARKET INSTRUMENTS": {
                "a) Commercial Paper": "Commercial paper",
                "b) CD-Certificate of Deposits": "Certificate of deposit",
                "c) Treasury Bills": "Treasury bill",
                "d) Units of an Alternative Investment Fund (AIF)": "AIF unit",
            },
            "FIXED DEPOSITS": {"": "Deposit"},
            "OTHERS": {
                "(a) Mutual Fund Unit": "Mutual fund unit",
                "(b) Tri Party Repo (TREPs)": "TREPS",
                "(c) Units of Infrastructure Investment Trust": "InvIT",
                "(d) Other Receivables (Payables)": "Cash",
            },
        },
        totals={"Sub Total": "heading", "Total": "part", "Grand Total": "everything"},
        ends=("Grand Total",),
        percent_unit=Decimal("0.000001"),
    ),
    "sbi": Layout(
        fund_at=(3, 4),
        day_at=(4, 4),
        day_format="",  # a real date
        columns={
            "name": "Name of the Instrument / Issuer",
            "isin": "ISIN",
            "industry": "Rating / Industry^",
            "quantity": "Quantity",
            "market_value": "Market value (Rs. in Lakhs)",
            "percent": "% to AUM",
        },
        parts={
            "EQUITY & EQUITY RELATED": {
                "Equity Shares": LISTED,
                "Foreign Securities and /or overseas ETF": "Foreign security",
                "b) Unlisted": "Unlisted equity",
            },
            "DEBT INSTRUMENTS": {
                "a) Listed/awaiting listing on the stock exchanges": "Corporate bond",
                "Non-convertible Preference Shares": "Preference share",
                "Securitised Debt Instruments": "Securitised debt",
                "Central Government Securities": "Government bond",
                "State Government Securities": "Government bond",
                "b) Privately Placed/Unlisted": "Corporate bond",
            },
            "MONEY MARKET INSTRUMENTS": {
                "Commercial Paper": "Commercial paper",
                "Certificate of Deposits": "Certificate of deposit",
                "Treasury Bills": "Treasury bill",
            },
            "OTHERS": {
                "Mutual Fund Units / Exchange Traded Funds": "Mutual fund unit",
                "Alternative Investment Funds": "AIF unit",
                "Short Term Deposits": "Deposit",
                "Term Deposits Placed as Margins": "Deposit",
                "TREPS / Reverse Repo Investments": "TREPS",
                "Other Current Assets / (Liabilities)": "Cash",
            },
            "DERIVATIVES": {"Index Futures": "Future", "Stock Futures": "Future"},
        },
        totals={
            "Total": "heading",
            "GRAND TOTAL (AUM)": "everything",
            "Derivatives Total": "part",
        },
        ends=("Derivatives Total", "Notes & Symbols :-"),
        percent_unit=Decimal("0.01"),
    ),
    "axis": Layout(
        fund_at=(1, 2),
        day_at=(3, 2),
        day_format="Monthly Portfolio Statement as on %B %d, %Y",
        columns={
            "name": "Name of the Instrument",
            "isin": "ISIN",
            "industry": "Industry",
            "quantity": "Quantity",
            "market_value": "Market/Fair Value (Rs. in Lakhs)",
            "percent": "% to Net Assets",
        },
        parts={
            "Equity & Equity related": {
                "(a) Listed / awaiting listing on Stock Exchanges": LISTED,
                "(b) Unlisted": "Unlisted equity",
            },
            "Derivatives": {"(a) Index / Stock Futures": "Future"},
            "Money Market Instruments": {"Treasury Bill": "Treasury bill"},
            "Reverse Repo / TREPS": {"": "TREPS"},
        },
        totals={"Sub Total": "heading", "Total": "part", "GRAND TOTAL": "everything"},
        ends=("GRAND TOTAL",),
        percent_unit=Decimal("0.01"),
        percent_times=100,
        loose={
            "Cash Margin \u2013 Derivatives": "Cash",
            "Net Receivables / (Payables)": "Cash",
        },
    ),
    "hdfc": Layout(
        fund_at=(1, 1),
        day_at=(2, 1),
        day_format="Portfolio as on %d-%b-%Y",
        columns={
            "name": "Name Of the Instrument",
            "isin": "ISIN",
            "industry": "Industry+ /Rating",
            "quantity": "Quantity",
            "market_value": "Market/ Fair Value (Rs. in Lacs.)",
            "percent": "% to NAV",
        },
        parts={
            "EQUITY & EQUITY RELATED": {"Equity": LISTED},
            "MONEY MARKET INSTRUMENTS": {"TREPS - Tri-party Repo": "TREPS"},
            "OTHERS": {"Net Current Assets": "Cash"},
        },
        totals={"Sub Total": "heading", "Total": "part", "Grand Total": "everything"},
        ends=("Grand Total",),
        percent_unit=Decimal("0.01"),
        headings_in="isin",
    ),
}


def _text(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return Decimal(str(value))


def _money(value: Any) -> Decimal | None:
    number = _number(value)
    return None if number is None else round(number, 6)  # a sum can be 3718875.3200000008


def _plain(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


class Sheet:
    """Reads one scheme's sheet from top to bottom."""

    def __init__(self, layout: Layout, cells: Any, scheme_id: str, source: str) -> None:
        self.layout, self.cells = layout, cells
        self.scheme_id, self.source = scheme_id, source
        self.rows: list[HoldingRow] = []
        self.part, self.heading = "", ""
        self.open = False  # is there a heading that the next line can belong to?
        self.part_from = self.heading_from = 0  # where they start in self.rows
        self.aum: Decimal | None = None

    def fail(self, line: int, what: str) -> GraphError:
        return GraphError(
            f"{self.source}, sheet {self.cells.title}, line {line}: {what}. The fund house "
            "may have changed the layout. Nothing was written."
        )

    def read(self, fund_name: str, as_of: str) -> PortfolioRow:
        layout = self.layout
        found = _text(self.cells.cell(*layout.fund_at).value)
        if found != fund_name and not found.startswith(f"{fund_name} ("):  # its description
            raise self.fail(layout.fund_at[0], f"the fund is {found!r}, not {fund_name!r}")
        day = self.day()
        if day != as_of:
            raise self.fail(layout.day_at[0], f"the portfolio is from {day}, not {as_of}")
        start, self.at = self.header()
        for line in range(start + 1, self.cells.max_row + 1):
            if self.take(line, as_of):
                break
        else:
            raise self.fail(self.cells.max_row, f"none of {layout.ends} was found")
        if self.aum is None:
            raise self.fail(line, "there is no grand total")
        self.check_percents()
        return PortfolioRow(
            scheme_id=self.scheme_id,
            as_of=as_of,
            aum_lakh=float(self.aum),
            rows=len(self.rows),
            source=self.source,
        )

    def day(self) -> str:
        value = self.cells.cell(*self.layout.day_at).value
        if isinstance(value, datetime):
            return value.date().isoformat()
        try:
            found = datetime.strptime(_text(value), self.layout.day_format)  # noqa: DTZ007
        except ValueError:
            raise self.fail(self.layout.day_at[0], f"{_text(value)!r} is not the date") from None
        return found.date().isoformat()

    def header(self) -> tuple[int, dict[str, int]]:
        wanted = self.layout.columns
        for line in range(1, 21):
            titles = [_text(cell.value) for cell in self.cells[line]]
            if wanted["name"] in titles:
                missing = [title for title in wanted.values() if titles.count(title) != 1]
                if missing:
                    raise self.fail(line, f"the columns {missing} are not there exactly once")
                return line, {name: titles.index(title) + 1 for name, title in wanted.items()}
        raise self.fail(20, f"there is no column {wanted['name']!r}")

    def take(self, line: int, as_of: str) -> bool:
        """Handles one line. True at the end of the portfolio."""
        cell = {name: self.cells.cell(line, at).value for name, at in self.at.items()}
        value = _money(cell["market_value"])
        name = _text(cell["name"]) or _text(cell[self.layout.headings_in])
        if not name or ISIN.fullmatch(name):
            if value is not None or ISIN.fullmatch(_text(cell["isin"])):
                raise self.fail(line, "a holding has no name")
        elif name in self.layout.totals:
            self.check_total(line, name, value, _number(cell["percent"]))
        elif value is not None:
            self.add(line, as_of, name, value, cell)
        elif name in self.layout.ends:
            pass
        elif _text(cell["market_value"]) in NOTHING:
            if _number(cell["quantity"]) is not None or ISIN.fullmatch(_text(cell["isin"])):
                raise self.fail(line, f"{name!r} is a holding without a value")
            self.start(name, empty=_text(cell["market_value"]) != "")
        elif _text(cell["market_value"]) != self.layout.columns["market_value"]:
            raise self.fail(line, f"{_text(cell['market_value'])!r} is not a value")
        return name in self.layout.ends

    def start(self, name: str, empty: bool) -> None:
        """A heading. One that says NIL has no lines, and an unknown NIL is just an empty line."""
        if empty and name not in self.layout.parts.get(self.part, {}):
            return
        self.open = not empty
        if name in self.layout.parts:
            self.part, self.heading = name, ""
            self.part_from = len(self.rows)
        else:
            self.heading = name
        self.heading_from = len(self.rows)

    def add(self, line: int, as_of: str, name: str, value: Decimal, cell: dict[str, Any]) -> None:
        loose = self.layout.loose.get(name)
        kind = loose or self.layout.parts.get(self.part, {}).get(self.heading)
        section = " > ".join(filter(None, (self.part, self.heading)))
        if not self.open and not loose:
            raise self.fail(line, f"{name!r} stands below no heading")
        if kind is None:
            raise self.fail(line, f"{name!r} is below the unknown heading {section!r}")
        text = {k: _text(cell.get(k)) for k in ("isin", "industry", "credit_rating")}
        text = {k: None if v in NOTHING else v for k, v in text.items()}
        if kind in ("Future", "Option") and text["isin"] in ("Long", "Short"):
            if text["isin"] == "Short" and value > 0:
                raise self.fail(line, f"{name!r} is short but its value is not negative")
            text["isin"] = None
        if "credit_rating" not in self.layout.columns and kind in RATED:
            # One column holds the industry of a share and the rating of a debt instrument.
            text["credit_rating"], text["industry"] = text["industry"], None
        percent = _number(cell["percent"])
        if percent is not None:
            percent = round(percent * self.layout.percent_times, 6)
        elif not NEARLY_ZERO.fullmatch(_text(cell["percent"])):
            raise self.fail(line, f"{_text(cell['percent'])!r} is not a percent")
        quantity = _number(cell["quantity"])
        if quantity is None and _text(cell["quantity"]) not in NOTHING:
            raise self.fail(line, f"{_text(cell['quantity'])!r} is not a quantity")
        try:
            row = HoldingRow(
                scheme_id=self.scheme_id,
                as_of=as_of,
                line=line,
                name=name,
                asset_type=kind,  # type: ignore[arg-type]
                section="none" if loose else section,
                quantity=None if quantity is None else _plain(quantity),
                market_value=float(value),
                percent=None if percent is None else float(percent),
                in_total=self.aum is None,
                source=self.source,
                **text,
            )
        except ValidationError as exc:
            raise self.fail(line, exc.errors(include_url=False)[0]["msg"]) from None
        self.rows.append(row)

    def check_total(
        self, line: int, name: str, value: Decimal | None, percent: Decimal | None
    ) -> None:
        covers = self.layout.totals[name]
        first = {"heading": self.heading_from, "part": self.part_from, "everything": 0}[covers]
        rows = self.rows[first:]
        if value is None:
            if rows:
                raise self.fail(line, f"{name!r} is empty but has {len(rows)} lines above it")
            return
        added = sum((Decimal(str(row.market_value)) for row in rows), Decimal(0))
        if abs(added - value) > Decimal("0.005") * (len(rows) + 1):
            raise self.fail(line, f"{name!r} says {value} but its lines add up to {added}")
        if percent is not None:
            shown = percent * self.layout.percent_times
            total = sum((Decimal(str(row.percent or 0)) for row in rows), Decimal(0))
            if abs(total - shown) > self.layout.percent_unit / 2 * (len(rows) + 1):
                raise self.fail(line, f"{name!r} says {shown}% but its lines add up to {total}%")
        if covers == "everything":
            self.aum = value
        self.heading_from = len(self.rows)
        self.open = False

    def check_percents(self) -> None:
        """Each percent must be its value divided by the total. Cash lines absorb the rounding."""
        assert self.aum is not None
        # The percent is rounded, and so is the value (to 0.01 lakh) that we divide.
        allowed = self.layout.percent_unit / 2 + Decimal("0.0051") / self.aum * 100
        for row in self.rows:
            if row.percent is None or row.asset_type == "Cash":
                continue
            exact = Decimal(str(row.market_value)) / self.aum * 100
            if abs(exact - Decimal(str(row.percent))) > allowed:
                raise self.fail(row.line, f"{row.name!r}: {row.percent}% should be {exact:.6f}%")


RATED = (
    "Corporate bond",
    "Securitised debt",
    "Government bond",
    "Treasury bill",
    "Commercial paper",
    "Certificate of deposit",
    "Preference share",
)


def read_urls(folder: Path) -> dict[str, dict[str, str]]:
    path = folder / URLS
    if not path.is_file():
        raise GraphError(f"{path} is missing. It needs the columns file, url and publisher.")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row["file"]: row for row in csv.DictReader(handle)}


def merge(old: list[Any], new: list[Any]) -> list[Any]:
    """New months are added. A month that is already there is replaced by the same month."""
    fresh = {(row.scheme_id, row.as_of) for row in new}
    kept = [row for row in old if (row.scheme_id, row.as_of) not in fresh]
    return sorted(kept + new, key=lambda r: (r.scheme_id, r.as_of, getattr(r, "line", 0)))


def refuse_lost_holdings(old: list[HoldingRow], new: list[HoldingRow]) -> None:
    def held(rows: list[HoldingRow]) -> set[tuple[str, str, str | None]]:
        return {(r.scheme_id, r.as_of, r.isin) for r in rows if r.asset_type not in CSV_ONLY}

    lost = {key for key in held(old) - held(new) if key[:2] in {k[:2] for k in held(new)}}
    if lost:
        raise GraphError(
            f"a revised file no longer has {len(lost)} holdings, such as {sorted(lost)[0]}. "
            "Nothing was written. If the revision is right, delete those lines from holdings.csv "
            "and their HOLDS links in Neo4j by hand (load.py never deletes), then run this again."
        )


def refuse_older_files(old: list[PortfolioRow], new: list[PortfolioRow]) -> None:
    source = {(row.scheme_id, row.as_of): row.source for row in old}
    for row in new:
        known = source.get((row.scheme_id, row.as_of), "")
        if known.split("/")[0] > row.source.split("/")[0]:
            raise GraphError(f"source/ already has {known}, which is newer than {row.source}")


def check_schemes(sheets: list[PortfolioSheetRow]) -> None:
    """The hand-written scheme ID must be the scheme with that name."""

    def letters(text: str) -> str:
        return re.sub(r"\W", "", text).lower()

    names = {row.scheme_id: row.name for row in read_rows("schemes", FUND_SOURCE)}
    for row in sheets:
        if letters(names.get(row.scheme_id, "")) != letters(row.fund_name):
            raise GraphError(
                f"portfolio_sheets.csv: {row.scheme_id} is {names.get(row.scheme_id)!r} in "
                f"schemes.csv, not {row.fund_name!r}"
            )


def read_files(folder: Path, day: str) -> tuple[list[PortfolioRow], list[HoldingRow], dict]:
    import openpyxl

    sheets = read_rows("portfolio_sheets", FUND_SOURCE)
    check_schemes(sheets)
    portfolios, holdings, facts = [], [], {}
    for path in sorted(folder.glob("*_portfolio_*.xlsx")):
        named = FILE.fullmatch(path.name)
        if not named or named[1] not in LAYOUTS:
            raise GraphError(f"{path.name}: no layout is known. Known: {', '.join(LAYOUTS)}")
        layout, as_of = named[1], date.fromisoformat(named[2]).isoformat()
        if as_of > day:
            raise GraphError(f"{path.name}: its date is after the folder's")
        book = openpyxl.load_workbook(path, data_only=True)
        count = 0
        for wanted in (row for row in sheets if row.layout == layout):
            source = f"{folder.name}/{path.name}"
            if wanted.sheet not in book.sheetnames:
                raise GraphError(f"{source} has no sheet {wanted.sheet!r}")
            sheet = Sheet(LAYOUTS[layout], book[wanted.sheet], wanted.scheme_id, source)
            portfolios.append(sheet.read(wanted.fund_name, as_of))
            holdings += sheet.rows
            count += len(sheet.rows)
        facts[path.name] = (as_of, count, "Rows are the holdings of the schemes we load.")
    found = {name.split("_")[0] for name in facts}
    for row in sheets:
        if row.layout not in found:
            print(f"NO FILE for {row.scheme_id} {row.fund_name} in {folder.name}")
    if not portfolios:
        raise GraphError(f"there is no <fund house>_portfolio_<date>.xlsx in {folder}")
    return portfolios, holdings, facts


def show(portfolios: list[PortfolioRow], holdings: list[HoldingRow]) -> None:
    known = {row.isin for row in read_rows("isins", COMPANIES.folder / "source")}
    current = {row.scheme_id for row in read_rows("scheme_houses", FUND_SOURCE) if not row.end}
    kind: dict[str, HoldingRow] = {}
    for row in (r for r in holdings if r.asset_type not in CSV_ONLY):
        first = kind.setdefault(str(row.isin), row)
        if first.asset_type != row.asset_type:
            print(f"DIFFERENT TYPES for {row.isin}: {first.asset_type} and {row.asset_type}")
    for p in portfolios:
        rows = [row for row in holdings if (row.scheme_id, row.as_of) == (p.scheme_id, p.as_of)]
        kinds: dict[str, int] = {}
        for row in rows:
            kinds[row.asset_type] = kinds.get(row.asset_type, 0) + 1
        what = ", ".join(f"{count} {kind}" for kind, count in kinds.items())
        print(f"{p.scheme_id} {p.as_of}: {p.aum_lakh:,.2f} lakh; {what}")
        if p.scheme_id not in current:
            print("  THIS SCHEME HAS ENDED")
        for row in rows:
            if row.asset_type == "Equity" and row.isin not in known:
                print(f"  NO COMPANY for {row.isin} {row.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", required=True, help="the folder in raw/, such as 2026-12-30")
    parser.add_argument("--apply", action="store_true", help="write the changes to source/")
    options = parser.parse_args()
    folder = FUND_RAW / options.raw
    day = date.fromisoformat(options.raw).isoformat()
    portfolios, holdings, facts = read_files(folder, day)
    old = rows_or_empty("holdings", FUND_SOURCE)
    refuse_older_files(rows_or_empty("portfolios", FUND_SOURCE), portfolios)
    refuse_lost_holdings(old, holdings)
    urls = read_urls(folder)
    if unnamed := facts.keys() - urls.keys():
        raise GraphError(f"{URLS} has no line for {', '.join(sorted(unnamed))}")
    official = {name: (row["url"], row["publisher"]) for name, row in urls.items()}
    described = {
        name: (as_of, rows, " ".join(filter(None, (note, urls[name].get("note")))))
        for name, (as_of, rows, note) in facts.items()
    }
    manifest = add_to_manifest(
        rows_or_empty("raw_manifest", FUND_SOURCE), manifest_rows(folder, described, official)
    )
    result = {
        "portfolios": merge(rows_or_empty("portfolios", FUND_SOURCE), portfolios),
        "holdings": merge(old, holdings),
        "raw_manifest": manifest,
    }
    show(portfolios, holdings)
    for name, rows in result.items():
        before = rows_or_empty(name, FUND_SOURCE)
        print(f"{name}: {len(rows)} rows, {sum(r not in before for r in rows)} new or changed")
    check_together(result, FUND_SOURCE)
    if not options.apply:
        print("\nNothing written. Run again with --apply to update the source files.")
        return 0
    for name, rows in result.items():
        write_rows(name, rows, FUND_SOURCE)
    print("\nSource files updated. Review them, then run load.py and verify.py.")
    return 0


if __name__ == "__main__":
    cli(main)

"""Raw files -> source CSVs -> Neo4j: proves that all three agree on the mutual funds.

It has its own readers and its own rules, so a mistake in the refresh or load scripts shows up
here. It only reads, and never repairs anything: a difference is reported as FAIL.
The CSVs hold today's state, so use --raw with an older date only with the CSVs of that day.
"""

import argparse
import csv
import hashlib
import random
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, NamedTuple

SHARED = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SHARED))

from common import COMPANIES, FUND_EXPORTS, FUND_RAW, FUND_SOURCE, GraphError, cli, settings

NAV, SCHEMES, SEBI = "amfi_nav_all.txt", "amfi_scheme_data.csv", "sebi_scheme_categories.pdf"
NAV_HEADER = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;\
Plan;Option;Net Asset Value;Date"""
SCHEME_HEADER = """AMC,Code,Scheme Name,Scheme Type,Scheme Category,Scheme NAV Name,\
Scheme Minimum Amount,Launch Date, Closure Date,ISIN Div Payout/ ISIN GrowthISIN Div Reinvestment"""
CSV_HEADERS = {
    "raw_manifest": "file,url,publisher,as_of,downloaded_at,sha256,rows,note",
    "fund_houses": "name,company,first_seen,source",
    "fund_categories": "name,asset_class,mandate_rule,as_of,source,note",
    "fund_category_labels": "amfi_label,category",
    "schemes": "scheme_id,name,inception_date,first_seen,source",
    "scheme_plans": "amfi_code,name,plan,option,plan_label,option_label,isin,isin_reinvestment,"
    "first_seen,source,reviewed,note",
    "scheme_houses": "fund_house,scheme_id,from,to,source",
    "scheme_categories": "scheme_id,category,amfi_label,from,to,source",
    "scheme_plan_links": "scheme_id,amfi_code,from,to,source",
    "scheme_history": "scheme_id,what,old,new,date,source",
    "portfolio_sheets": "scheme_id,layout,sheet,fund_name",
    "portfolios": "scheme_id,as_of,aum_lakh,rows,source",
    "holdings": "scheme_id,as_of,line,name,isin,asset_type,section,industry,credit_rating,"
    "quantity,market_value,percent,in_total,source",
}
COMPANY_HEADERS = {
    "companies": "company_id,name,symbol,isin,listed",
    "isins": "company_id,isin,first_seen",
    "groups": "name",
    "group_members": "company_id,group,from,to,source,reviewed,note",
}
# Neo4j label -> CSV, key, other properties. Link type -> CSV, both ends, their columns.
WORDING = ["plan_label", "option_label"]  # in the raw file and the CSV, not in Neo4j
PLAN_FIELDS = ["name", "plan", "option", "isin", "isin_reinvestment", *WORDING]
NODES = {
    "FundHouse": ("fund_houses", "name", ["company"]),
    "FundCategory": ("fund_categories", "name", ["asset_class", "mandate_rule"]),
    "Scheme": ("schemes", "scheme_id", ["name", "inception_date"]),
    "Plan": ("scheme_plans", "amfi_code", PLAN_FIELDS),
}
LINKS = {
    "OFFERS": ("scheme_houses", "FundHouse", "Scheme", "fund_house", "scheme_id"),
    "IN_CATEGORY": ("scheme_categories", "Scheme", "FundCategory", "scheme_id", "category"),
    "HAS_PLAN": ("scheme_plan_links", "Scheme", "Plan", "scheme_id", "amfi_code"),
}
KEYS = {kind: spec[1] for kind, spec in NODES.items()}  # and the nodes made from the holdings
KEYS |= {"Security": "isin", "Company": "company_id", "Group": "name"}
JOINS = {kind: spec[1:3] for kind, spec in LINKS.items()} | {
    "HOLDS": ("Scheme", "Security"),
    "ISSUED_BY": ("Security", "Company"),
    "PART_OF": ("Company", "Group"),
}
WAITING, WAITING_LINK, LABEL = "Waiting plan", "Waiting plan link", "Category label"
ENDS = {kind: spec[1:3] for kind, spec in LINKS.items()} | {WAITING_LINK: ("Scheme", WAITING)}
FOLIO, LINE = "Portfolio", "Portfolio line"
ONLY_CSV = {WAITING, WAITING_LINK, LABEL, FOLIO, LINE}  # never in Neo4j
KINDS = ["FundHouse", "FundCategory", LABEL, "Scheme", "Plan", WAITING, *LINKS, WAITING_LINK]
KINDS += [FOLIO, LINE, "Security", "HOLDS", "ISSUED_BY", "Company", "Group", "PART_OF"]
CHECK_OF = {kind: f"4{letter}" for kind, letter in zip(KINDS, "abcdefghijklmnopqr", strict=True)}
OTHER = "4s"
DATES = {"from", "to", "inception_date", "as_of", "aum_as_of"}
DIGITS = {"aum_lakh": 4, "aum_cr": 4, "market_value": 4, "quantity": 6, "percent": 6}
PLANS = {"Direct Plan": "Direct", "Regular Plan": "Regular"}
OPTIONS = ["Growth", "IDCW", "Bonus"]
IDCW_WORDS = ["idcw", "idwc", "income distribution", "payout", "reinvest", "dividend"]
FRESH_DAYS, SAMPLE_SIZE, SEED = 7, 20, 20260101
OURS = "(not in the raw file)"
EXACT = """Text and dates are compared exactly, no tolerance; money at 4 decimals, percents at 6. \
Spaces around a raw cell are cut."""
# A portfolio's column titles, and half of the last digit each fund house prints: value, percent.
COLUMNS = {
    "name": r"name of the instrument",
    "isin": r"isin$",
    "credit_rating": r"rating$",
    "industry": r"industry|rating / industry",
    "quantity": r"quantity",
    "market_value": r"market",
    "percent": r"% to",
}
HALF_DIGIT = {
    "quant": (0.005, 0.0000005),
    "sbi": (0.005, 0.005),
    "axis": (0.00005, 0.005),
    "hdfc": (0.005, 0.005),
}
TYPES = {  # words in the heading -> type. Equity is decided apart; anything else is unknown.
    "treasury bill": "Treasury bill",
    "repo": "TREPS",
    "future": "Future",
    "option": "Option",
    "mutual fund unit": "Mutual fund unit",
    "receivable": "Cash",
    "current assets": "Cash",
    "none": "Cash",
}
STAYS_IN_CSV = ("future", "option", "deposit", "treps", "cash")
HOLDS_FIELDS = ["quantity", "market_value", "percent", "credit_rating", "source"]

Row = dict[str, str]
Csvs = dict[str, list[Row]]
Tables = dict[str, list[tuple[tuple[str, ...], Row]]]  # kind -> (key, fields), duplicates kept


class Difference(NamedTuple):
    check: str
    where: str
    kind: str
    key: str
    field: str
    raw: str = ""
    csv: str = ""
    neo4j: str = ""


@dataclass
class RawPlan:
    """One in-scope row: AMFI's scheme file joined with AMFI's NAV file."""

    code: str
    company: str
    house: str
    scheme: str
    category: str
    launched: str
    fields: Row
    problems: list[str]


@dataclass
class Portfolio:
    """One scheme's sheet, in the shape of portfolios.csv and holdings.csv."""

    layout: str
    row: Row
    lines: list[Row]
    totals: list[tuple[str, float, float, list[Row]]]  # its own totals, and the lines above them


@dataclass
class Raw:
    day: str
    files: list[tuple[str, str, int]]  # day/name, sha256, rows
    rules: dict[str, str]
    rows: int = 0
    plans: dict[str, RawPlan] = field(default_factory=dict)
    skipped: list[list[str]] = field(default_factory=list)
    differences: list[Difference] = field(default_factory=list)
    portfolios: dict[tuple[str, str], Portfolio] = field(default_factory=dict)


class Result(NamedTuple):
    summary: list[list[Any]]
    differences: list[Difference]
    skipped: list[list[str]]
    sample: list[list[str]]
    waiting: list[list[str]]
    unmatched: list[list[str]]

    @property
    def passed(self) -> bool:
        return all(line[6] != "FAIL" for line in self.summary)


# ------------------------------------------------------------------------- reading the raw files


def iso(text: str) -> str:
    try:
        return datetime.strptime(text, "%d-%b-%Y").date().isoformat()  # noqa: DTZ007 - a plain day
    except ValueError:
        raise GraphError(f"a raw file has a date that is not like 29-Dec-2026: {text!r}") from None


def option_of(text: str) -> str:
    text = text.casefold()
    if "bonus" in text:
        return "Bonus"
    if any(word in text for word in IDCW_WORDS):
        return "IDCW"
    return "Growth" if "growth" in text else ""


def valid_isin(isin: str) -> bool:
    if not re.fullmatch(r"INF[A-Z0-9]{8}[0-9]", isin):
        return False
    digits = "".join(str(int(letter, 36)) for letter in isin)
    doubled = [int(digit) * (1 + place % 2) for place, digit in enumerate(reversed(digits))]
    return sum(number // 10 + number % 10 for number in doubled) % 10 == 0


def read_nav(path: Path) -> list[tuple[str, str, list[str]]]:
    """Every plan row, with its section and fund house."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if not lines or lines[0] != NAV_HEADER:
        raise GraphError(f"{path.name}: the columns have changed")
    rows, section, house = [], "", ""
    for number, line in enumerate(lines[1:], start=2):
        cells = [cell.strip() for cell in line.split(";")]
        if len(cells) == 8 and section and house:
            rows.append((section, house, cells))
        elif len(cells) > 1:
            raise GraphError(f"{path.name}, line {number}: not a plan row as expected")
        elif re.match(r"(Open Ended|Close Ended|Interval Fund) Schemes\(", cells[0]):
            section = cells[0]  # the house stays: AMFI does not repeat it
        elif cells[0]:
            house = cells[0]
    return rows


def read_rules(path: Path) -> dict[str, str]:
    """SEBI's equity table: category -> scheme characteristics, by the position of each word."""
    import pdfplumber
    from pdfplumber.utils import cluster_objects

    with pdfplumber.open(path) as pdf:
        pages = [cluster_objects(page.extract_words(), "top", 3) for page in pdf.pages]
    table: list[tuple[list[str], list[str]]] = []
    started, edges = False, []
    for line in (sorted(line, key=lambda word: word["x0"]) for page in pages for line in page):
        texts = [word["text"] for word in line]
        if not started:
            started = texts[:3] == ["A.", "Equity", "Schemes:"]
        elif not edges:
            if {"Category", "Scheme", "Type"} <= set(texts):
                edges = [line[texts.index(t)]["x0"] - 9 for t in ("Category", "Scheme", "Type")]
        elif re.fullmatch(r"\d+(\.\d+){2,}", texts[0]):  # the next numbered paragraph
            break
        else:
            if line[0]["x0"] < edges[0] and texts[0].isdigit():
                table.append(([], []))
                if int(texts[0]) != len(table):
                    raise GraphError(f"{path.name}: category {len(table)} was not found")
            for word in line if table else []:
                column = sum(word["x0"] >= edge for edge in edges)
                if column in (1, 2):  # 0 number, 1 category, 2 characteristics, 3 type
                    table[-1][column - 1].append(word["text"])
    if not table:
        raise GraphError(f"{path.name}: the equity category table was not found")
    names = [re.sub(r"\s*\(.*\)", "", " ".join(name)).replace("\u2013", "-") for name, _ in table]
    return {name: " ".join(rule) for name, (_, rule) in zip(names, table, strict=True)}


def read_fields(row: Row, nav: list[str], joined: str) -> tuple[Row, list[str]]:
    """A plan's fields, and why it is unclear (nothing if it is clear)."""
    isin, second = (("" if text == "-" else text) for text in nav[1:3])
    plan, option, name = PLANS.get(nav[4], ""), option_of(nav[5]), row["Scheme NAV Name"]
    rest = re.sub(re.escape(row["Scheme Name"]), " ", name, flags=re.I).casefold()
    named, label = option_of(rest.replace("dividend yield", " ")), nav[5].casefold()
    texts = (rest.replace("regular premium", " "), label)  # an insurance term, not a plan
    said = [set(re.findall(r"\b(?:direct|regular)\b", text)) for text in texts]
    against = any(words and plan.casefold() not in words for words in said)
    tests = {
        f"plan column is {nav[4]!r}": not plan,
        f"option column is {nav[5]!r}": not option,
        f"option column says {option}, name says {named}": option and named not in ("", option),
        f"plan column says {plan}, another field does not": plan and against,
        "an institutional plan": re.search(r"\binstitutional\b", f"{rest} | {label}"),
        "ISINs differ between the files": isin + second != joined.replace("-", ""),
        "no valid ISIN": not all(valid_isin(text) for text in (isin or second, second or isin)),
    }
    problems = [text for text, wrong in tests.items() if wrong]
    if problems:
        plan = option = ""
    values = [name, plan, option, isin, second, nav[4], nav[5]]
    return dict(zip(PLAN_FIELDS, values, strict=True)), problems


def read_raw(folder: Path, day: str) -> Raw:
    for name in (NAV, SCHEMES, SEBI):
        if not (folder / name).is_file():
            raise GraphError(f"{folder / name} does not exist")
    nav_rows, rules = read_nav(folder / NAV), read_rules(folder / SEBI)
    with (folder / SCHEMES).open(encoding="utf-8-sig", newline="") as handle:
        header, *lines = [[cell.strip() for cell in line] for line in csv.reader(handle)] or [[]]
    if header != [name.strip() for name in SCHEME_HEADER.split(",")]:
        raise GraphError(f"{SCHEMES}: the columns have changed")
    if any(len(line) != len(header) for line in lines):
        raise GraphError(f"{SCHEMES}: a row does not have {len(header)} columns")
    sizes = {NAV: len(nav_rows), SCHEMES: len(lines), SEBI: len(rules)}
    digests = {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in sizes}
    files = [(f"{day}/{name}", digests[name], rows) for name, rows in sizes.items()]
    raw = Raw(day, files, rules, len(lines))
    nav = {cells[0]: (section, house, cells) for section, house, cells in nav_rows}
    codes = Counter([row[2][0] for row in nav_rows]), Counter([line[1] for line in lines])
    for name, count in zip((NAV, SCHEMES), codes, strict=True):
        for code in (code for code, times in count.items() if times > 1):
            raw.differences.append(Difference("2", name, "duplicate", code, "Code"))
    newest = max((iso(cells[7]) for *_, cells in nav_rows), default="")
    for line in lines:
        row = dict(zip(header, line, strict=True))
        code, category = row["Code"], row["Scheme Category"]
        section, house, cells = nav.get(code, ("", row["AMC"], []))
        nav_day = iso(cells[7]) if cells else ""
        reason = ""
        if row["Scheme Type"] != "Open Ended":
            reason = "not open-ended"
        elif not category.startswith("Equity Scheme") and category != "ELSS":
            reason = "not an equity scheme"
        elif not cells:
            reason = "no NAV published"
        elif (date.fromisoformat(newest) - date.fromisoformat(nav_day)).days > FRESH_DAYS:
            reason = f"old NAV ({nav_day})"
        if reason:
            raw.skipped.append([code, house, row["Scheme NAV Name"], reason])
            continue
        fields, problems = read_fields(row, cells, line[9])
        launched, scheme = iso(row["Launch Date"]), row["Scheme Name"]
        plan = RawPlan(code, row["AMC"], house, scheme, category, launched, fields, problems)
        raw.plans[code] = plan
        for what, ours, theirs in (
            ("scheme name", scheme, cells[3]),
            ("category", f"Open Ended Schemes({category})", section),
        ):
            if ours != theirs:
                values = (code, what, f"{ours} / {theirs}")
                raw.differences.append(Difference("4d", "raw", "files disagree", *values))
    return raw


def number(name: str, value: Any) -> str:
    """A number as text, the same for 5, 5.0 and "5.00"."""
    try:
        return repr(round(float(value), DIGITS[name]) + 0.0)
    except (TypeError, ValueError):
        return f"{value!r} (not a number)" if value != "" else ""


def amount(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return float("nan")  # never equal to anything, never within a tolerance


def is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def day_in(cells: list[Any]) -> str:
    """The date in the lines above the table."""
    for cell in cells:
        if isinstance(cell, datetime):
            return cell.date().isoformat()
        found = re.search(r"as on\s+(\S.*)", str(cell), re.I)
        for form in ("%B %d, %Y", "%d %b %Y", "%d-%b-%Y") if found else ():
            try:
                return datetime.strptime(found[1].strip(), form).date().isoformat()  # noqa: DTZ007
            except ValueError:
                continue
    raise GraphError("a portfolio sheet does not say its date")


def type_of(section: str) -> str:
    text = section.casefold()
    for words, kind in TYPES.items():
        if words in text:
            return kind
    ends = ("stock exchanges", "unlisted", "equity shares", "> equity")
    return "Equity" if text.startswith("equity") and text.endswith(ends) else "unknown heading"


def read_sheet(rows: list[tuple[Any, ...]], sheet: Row, source: str) -> Portfolio:
    """Every line from the column titles to the grand total, and futures listed right below it."""
    layout, where, columns = sheet["layout"], f"{source}, {sheet['sheet']}", {}
    top: list[Any] = []
    lines: list[Row] = []
    totals: list[tuple[str, float, float, list[Row]]] = []
    main = sub = grand = ""
    after_sub = after_total = 0
    for place, cells in enumerate(rows, start=1):
        if not columns:
            titles = [" ".join(str(cell or "").split()).casefold() for cell in cells]
            if "isin" not in titles:
                top += [cell for cell in cells if cell not in (None, "")]
                continue
            for name, words in COLUMNS.items():
                found = [at for at, title in enumerate(titles) if re.match(words, title)]
                if not found and name != "credit_rating":
                    raise GraphError(f"{where}: the columns have changed, no {name}")
                columns |= {name: found[0]} if found else {}
            continue
        raw = {name: cells[at] if at < len(cells) else None for name, at in columns.items()}
        text = {name: str("" if cell is None else cell).strip() for name, cell in raw.items()}
        text = {name: "" if cell in ("N.A.", "-", "NIL") else cell for name, cell in text.items()}
        title, value, percent = text["name"] or text["isin"], raw["market_value"], raw["percent"]
        low, isin = title.casefold(), text["isin"]
        if grand and not main and title and title != "DERIVATIVES":
            break
        if re.match(r"(sub |derivatives |grand )?total\b", low) and not text["quantity"]:
            block = lines[after_sub if low.startswith("sub") else after_total :]
            if low.startswith("grand"):
                block, grand, main, sub = lines[:], number("aum_lakh", value), "", ""
            printed = [float(cell) if is_number(cell) else 0.0 for cell in (value, percent)]
            printed[1] *= 100 if layout == "axis" else 1
            totals.append((f"line {place}, {title}", printed[0], printed[1], block))
            after_sub = len(lines)
            if not low.startswith("sub"):
                after_total = len(lines)
                if layout == "axis":  # a new heading follows, or cash without one
                    main = sub = ""
            if low.startswith("derivatives"):
                break
        elif is_number(value):
            if not is_number(percent) or not text["name"]:
                raise GraphError(f"{where}, line {place}: a holding without a name or percent")
            section = " > ".join(filter(None, (main, sub))) or "none"
            if "credit_rating" not in columns:
                text["credit_rating"] = ""
                if re.search("money market|debt", section, re.I):
                    text["credit_rating"], text["industry"] = text["industry"], ""
            share = percent * 100 if layout == "axis" else percent
            lines.append(
                text
                | {"isin": isin if re.fullmatch("IN[A-Z0-9]{10}", isin) else ""}
                | {"quantity": number("quantity", text["quantity"])}
                | {"market_value": number("market_value", value)}
                | {"percent": number("percent", share), "in_total": "false" if grand else "true"}
                | {"line": str(place), "section": section, "asset_type": type_of(section)}
            )
        elif title and isin in ("", title) and not text["quantity"]:
            if "NIL" in (value, percent):
                continue
            if title.isupper() or (layout == "axis" and not main):
                main, sub = title, ""
            else:
                sub = title
        elif title and not grand:
            raise GraphError(f"{where}, line {place}: a holding without a value")
    if not grand:
        raise GraphError(f"{where}: the columns have changed, or there is no grand total")
    if sheet["fund_name"] not in [str(cell).split(" (")[0].strip() for cell in top]:
        raise GraphError(f"{where}: this is not {sheet['fund_name']}")
    about = {"scheme_id": sheet["scheme_id"], "as_of": day_in(top), "source": source}
    row = about | {"aum_lakh": grand, "rows": str(len(lines))}
    return Portfolio(layout, row, [line | about for line in lines], totals)


def read_portfolios(root: Path, csvs: Csvs, raw: Raw) -> None:
    """Every portfolio file in the raw folders. A newer file for the same day wins."""
    from openpyxl import load_workbook

    names = {row["scheme_id"]: row["name"] for row in csvs["schemes"]}
    for path in sorted(root.glob("*/*_portfolio_*.xlsx")):
        source, size = f"{path.parent.name}/{path.name}", 0
        book = load_workbook(path, read_only=True, data_only=True)
        for sheet in csvs["portfolio_sheets"]:
            if sheet["layout"] != path.name.split("_")[0]:
                continue
            if sheet["sheet"] not in book.sheetnames:
                raise GraphError(f"{source}: there is no sheet {sheet['sheet']}")
            rows = list(book[sheet["sheet"]].iter_rows(values_only=True))
            folio = read_sheet(rows, sheet, source)
            raw.portfolios[sheet["scheme_id"], folio.row["as_of"]] = folio
            size += len(folio.lines)
            fund, scheme = sheet["fund_name"], names.get(sheet["scheme_id"], "")
            if fund.replace(" ", "").casefold() != scheme.replace(" ", "").casefold():
                values = ("raw vs CSV", "changed", sheet["scheme_id"], "fund_name", fund, scheme)
                raw.differences.append(Difference(CHECK_OF[FOLIO], *values))
        book.close()
        raw.files.append((source, hashlib.sha256(path.read_bytes()).hexdigest(), size))


# ------------------------------------------------------------------- reading the CSVs and Neo4j


def read_csvs(folder: Path, headers: Row = CSV_HEADERS) -> Csvs:
    tables = {}
    for name, header in headers.items():
        path = folder / f"{name}.csv"
        if not path.is_file():
            raise GraphError(f"{path} does not exist")
        with path.open(encoding="utf-8-sig", newline="") as handle:
            lines = list(csv.reader(handle))
        if not lines or lines[0] != header.split(","):
            raise GraphError(f"{path.name}: the columns should be {header}")
        if any(len(line) != len(lines[0]) for line in lines):
            raise GraphError(f"{path.name}: a row does not have {len(lines[0])} columns")
        tables[name] = [dict(zip(lines[0], line, strict=True)) for line in lines[1:]]
    return tables


def graph_text(name: str, value: Any) -> str:
    """A property as text. A wrong type or an empty text is made visible, not hidden."""
    if name in DATES and type(value).__name__.lower() == "date":  # neo4j.time.Date
        return str(value.isoformat() if isinstance(value, date) else value.iso_format())
    if name in DIGITS and is_number(value):
        return number(name, value)
    if name == "listed" and isinstance(value, bool):
        return str(value).lower()
    if name not in {*DATES, *DIGITS, "listed"} and isinstance(value, str) and value:
        return value
    return f"{value!r} ({type(value).__name__})"


def graph_tables(nodes: Iterable[Any], links: Iterable[Any]) -> Tables:
    """Nodes: labels, properties. Links: labels, properties, type, properties, labels, properties"""

    def split(labels: list[str], props: dict[str, Any]) -> tuple[str, str, Row]:
        label, fields = ":".join(sorted(labels)), {k: graph_text(k, v) for k, v in props.items()}
        return label, fields.pop(KEYS.get(label, ""), f"no key: {props}"), fields

    tables: Tables = defaultdict(list)
    for labels, props in nodes:
        label, key, fields = split(labels, props)
        tables[label or "(no label)"].append(((key,), fields))
    for labels, props, kind, link, end_labels, end_props in links:
        (start, one, _), (end, two, _) = split(labels, props), split(end_labels, end_props)
        fields = {name: graph_text(name, value) for name, value in link.items()}
        name = kind if JOINS.get(kind) == (start, end) else f"{start}-{kind}->{end}"
        since = fields.pop("as_of" if kind == "HOLDS" else "from", "")
        tables[name].append(((one, two, since), fields))
    return dict(tables)


def read_neo4j() -> Tables:
    """Two MATCH ... RETURN queries in a read-only session."""
    try:
        import neo4j.exceptions
    except ImportError:
        raise GraphError("the neo4j driver is not installed; run: uv sync --extra graph") from None
    config = settings()
    if config.neo4j_password is None:
        raise GraphError("NEO4J_PASSWORD is not set")
    auth = (config.neo4j_user, config.neo4j_password.get_secret_value())
    where = {"database": config.neo4j_fund_database, "default_access_mode": neo4j.READ_ACCESS}
    ends = "labels(a), properties(a), type(r), properties(r), labels(b), properties(b)"
    try:
        with (
            neo4j.GraphDatabase.driver(config.neo4j_uri, auth=auth) as driver,
            driver.session(**where) as session,
        ):
            nodes = session.run("MATCH (n) RETURN labels(n), properties(n)").values()
            links = session.run(f"MATCH (a)-[r]->(b) RETURN {ends}").values()
    except (neo4j.exceptions.DriverError, neo4j.exceptions.Neo4jError) as exc:
        raise GraphError(f"cannot read Neo4j: {exc}") from None
    return graph_tables(nodes, links)


def run_verify() -> tuple[int, str]:
    command = [sys.executable, str(SHARED / "verify.py"), "--graph", "funds"]
    done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    return done.returncode, done.stdout


# ------------------------------------------------------------------- the same shape for all three


def csv_tables(csvs: Csvs) -> Tables:
    waiting = {row["amfi_code"] for row in csvs["scheme_plans"] if row["reviewed"] != "yes"}
    tables: Tables = {kind: [] for kind in KINDS}
    for kind, (name, key, props) in NODES.items():
        for row in csvs[name]:
            to = WAITING if kind == "Plan" and row[key] in waiting else kind
            tables[to].append(((row[key],), {prop: row[prop] for prop in props if row[prop]}))
    for kind, (name, _, _, start, end) in LINKS.items():
        for row in csvs[name]:
            to = WAITING_LINK if kind == "HAS_PLAN" and row[end] in waiting else kind
            fields = {prop: row[prop] for prop in ("amfi_label", "to", "source") if row.get(prop)}
            tables[to].append(((row[start], row[end], row["from"]), fields))
    for row in csvs["fund_category_labels"]:
        tables[LABEL].append(((row["amfi_label"],), {"category": row["category"]}))
    return tables


def add_holdings(tables: Tables, folios: list[Row], lines: list[Row], companies: Csvs) -> Tables:
    """The same tables with the portfolios, and what Neo4j should make of them."""

    def some(row: Row, names: Iterable[str]) -> Row:
        texts = {name: number(name, row[name]) if name in DIGITS else row[name] for name in names}
        return {name: text for name, text in texts.items() if text}

    kept = [row for row in lines if not row["asset_type"].casefold().startswith(STAYS_IN_CSV)]
    aum = {}
    for row in sorted(folios, key=lambda row: row["as_of"]):  # the newest wins
        crore = number("aum_cr", amount(row["aum_lakh"]) / 100)
        aum[row["scheme_id"]] = {"aum_cr": crore, "aum_as_of": row["as_of"]}
    issued = {row["isin"] for row in kept}
    links = [row for row in companies["isins"] if row["isin"] in issued]
    known = {row["company_id"]: row for row in companies["companies"]}
    found = {row["company_id"]: known.get(row["company_id"], {}) for row in links}
    named = {row["isin"]: found[row["company_id"]].get("name", "") for row in links}
    members = [row for row in companies["group_members"] if row["reviewed"] == "yes"]
    members = [row for row in members if row["company_id"] in found]
    securities: dict[str, Row] = {}
    for row in kept:  # the first fund that holds it names it, unless a company does
        about = {"name": named.get(row["isin"]) or row["name"], "asset_type": row["asset_type"]}
        securities.setdefault(row["isin"], about)
    folio_rest = ["aum_lakh", "rows", "source"]
    line_rest = CSV_HEADERS["holdings"].split(",")[3:]
    result = dict(tables)
    result["Scheme"] = [(key, row | aum.get(key[0], {})) for key, row in tables["Scheme"]]
    result[FOLIO] = [((r["scheme_id"], r["as_of"]), some(r, folio_rest)) for r in folios]
    result[LINE] = [((r["scheme_id"], r["as_of"], r["line"]), some(r, line_rest)) for r in lines]
    result["Security"] = [((isin,), about) for isin, about in securities.items()]
    result["HOLDS"] = [
        ((r["scheme_id"], r["isin"], r["as_of"]), some(r, HOLDS_FIELDS)) for r in kept
    ]
    source = {"source": "isins.csv"}
    result["ISSUED_BY"] = [((r["isin"], r["company_id"], r["first_seen"]), source) for r in links]
    props = ["name", "symbol", "isin", "listed"]
    result["Company"] = [((name,), some(r, props) if r else {}) for name, r in found.items()]
    result["Group"] = [((name,), {}) for name in sorted({row["group"] for row in members})]
    result["PART_OF"] = [
        ((r["company_id"], r["group"], r["from"]), some(r, ["to", "source"])) for r in members
    ]
    return result


def current(tables: Tables, link: str) -> list[tuple[tuple[str, ...], Row]]:
    return [(key, fields) for key, fields in tables.get(link, []) if not fields.get("to")]


def history(tables: Tables, kind: str) -> set[str]:
    """Names whose links have all ended. They stay in the CSVs and in Neo4j for ever."""
    sides = [(link, ends.index(kind)) for link, ends in ENDS.items() if kind in ends]
    linked = {key[side] for link, side in sides for key, _ in tables.get(link, [])}
    return linked - {key[side] for link, side in sides for key, _ in current(tables, link)}


def today_only(tables: Tables, raw: Tables) -> Tables:
    """The CSV rows that the raw file can confirm: no history, no dates on links."""
    view: Tables = {}
    for kind, rows in tables.items():
        gone = history(tables, kind) - {key[0] for key, _ in raw[kind]}
        view[kind] = [(key, fields) for key, fields in rows if key[0] not in gone]
    for link in ENDS:
        rows = current(tables, link)
        view[link] = [(k[:2], {n: v for n, v in f.items() if n == "amfi_label"}) for k, f in rows]
    in_use = {key for key, _ in raw[LABEL]}  # wording that no current scheme has may stay
    view[LABEL] = [row for row in tables[LABEL] if row[0] in in_use]
    return view


def category_names(raw: Raw) -> dict[str, str]:
    """AMFI wording -> category: SEBI's name, or AMFI's spelling if only the capitals differ."""

    def plain(text: str) -> str:
        return re.sub(r"[\s-]+", " ", text).casefold()

    ends = {plan.category: plan.category.split(" - ")[-1] for plan in raw.plans.values()}
    capitals = {end.casefold(): end for end in ends.values()}
    names = {plain(name): capitals.get(name.casefold(), name) for name in raw.rules}
    names["elss"] = names.get("elss tax saver fund", "ELSS")
    found = {name: names[plain(name)] for name in raw.rules}
    return found | {label: names.get(plain(end), end) for label, end in ends.items()}


def raw_tables(raw: Raw, csvs: Csvs) -> tuple[Tables, list[Difference]]:
    """What the CSVs should hold today. Only the scheme ids come from the CSVs: they are ours."""
    tables: Tables = {kind: [] for kind in KINDS}
    found, names = [], category_names(raw)
    first_seen = {row["scheme_id"]: row["first_seen"] for row in csvs["schemes"]}
    by_person = {row["amfi_code"]: row for row in csvs["scheme_plans"] if row["reviewed"] == "yes"}
    ids: dict[str, list[str]] = defaultdict(list)
    groups: dict[tuple[str, str], list[RawPlan]] = defaultdict(list)
    houses: dict[str, set[str]] = defaultdict(set)
    for row in csvs["scheme_plan_links"]:
        if not row["to"]:
            ids[row["amfi_code"]].append(row["scheme_id"])
    for plan in raw.plans.values():
        groups[plan.house, plan.scheme].append(plan)
        houses[plan.house].add(plan.company)
    for (house, scheme), plans in groups.items():
        lowest = f"MF-{min(int(plan.code) for plan in plans)}"
        votes = Counter(name for plan in plans for name in ids[plan.code])
        own = min(votes, key=lambda name: (-votes[name], name)) if votes else lowest
        if first_seen.get(own) == raw.day and own != lowest:
            values = (own, "scheme_id", lowest, own)
            found.append(Difference("4d", "raw vs CSV", "changed", *values))
        for what in ("launched", "category"):
            text = " / ".join(sorted({getattr(plan, what) for plan in plans}))
            if text != getattr(plans[0], what):
                found.append(Difference("4d", "raw", "files disagree", own, what, text))
        label = plans[0].category
        tables["Scheme"].append(((own,), {"name": scheme, "inception_date": plans[0].launched}))
        tables["OFFERS"].append(((house, own), {}))
        tables["IN_CATEGORY"].append(((own, names[label]), {"amfi_label": label}))
        for plan in plans:
            fields, waiting = dict(plan.fields), bool(plan.problems)
            if waiting and plan.code in by_person:  # a person decided: any proper answer is fine
                waiting, row = False, by_person[plan.code]
                for name, allowed in (("plan", [*PLANS.values()]), ("option", OPTIONS)):
                    fields[name] = row[name] if row[name] in allowed else f"one of {allowed}"
            fields = {name: text for name, text in fields.items() if text}
            tables[WAITING if waiting else "Plan"].append(((plan.code,), fields))
            tables[WAITING_LINK if waiting else "HAS_PLAN"].append(((own, plan.code), {}))
    for house, companies in houses.items():
        tables["FundHouse"].append(((house,), {"company": " / ".join(sorted(companies))}))
    rules = {names[name]: {"mandate_rule": rule} for name, rule in raw.rules.items()}
    for name in sorted(set(names.values())):
        tables["FundCategory"].append(((name,), {"asset_class": "Equity"} | rules.get(name, {})))
    for label in sorted({plan.category for plan in raw.plans.values()}):
        tables[LABEL].append(((label,), {"category": names[label]}))
    return tables, found


# ------------------------------------------------------------------------------------ comparing


def compare(where: str, left: Tables, right: Tables, skip: Iterable[str] = ()) -> list[Difference]:
    """Every row and field, both ways. Text and dates must be exactly the same."""
    found = []
    for kind in sorted(left.keys() | right.keys()):
        sides: list[dict[Any, list[Row]]] = [defaultdict(list), defaultdict(list)]
        for side, rows in zip(sides, (left.get(kind, []), right.get(kind, [])), strict=True):
            for key, fields in rows:
                side[key].append({k: v for k, v in fields.items() if k not in skip})
        for key in sorted(sides[0].keys() | sides[1].keys()):
            one, two = sides[0].get(key, []), sides[1].get(key, [])
            what: list[tuple[str, str, str, str]] = []
            if len(one) > 1 or len(two) > 1:
                what.append(("duplicate", "number of rows", str(len(one)), str(len(two))))
            if not one or not two:
                values = str(one[0] if one else ""), str(two[0] if two else "")
                what.append(("extra" if two else "missing", "whole row", *values))
            else:
                a, b = one[0], two[0]
                for name in sorted(a.keys() | b.keys()):
                    if a.get(name, "") != b.get(name, ""):
                        what.append(("changed", name, a.get(name, ""), b.get(name, "")))
            text = f"{kind}: {' -> '.join(part for part in key if part)}"
            for problem, name, *values in what:
                both = [*values, ""] if where == "raw vs CSV" else ["", *values]
                check = CHECK_OF.get(kind, OTHER)
                found.append(Difference(check, where, problem, text, name, *both))
    return found


def check_origin(csvs: Csvs) -> list[Difference]:
    """The columns that say where a row came from, and ISINs that are used twice."""
    files = {row["file"]: row["as_of"] for row in csvs["raw_manifest"]}
    days = {name.split("/")[0] for name in files}
    found = []
    for kind, (table, *_) in (NODES | LINKS).items():
        made_from = {"FundCategory": SEBI, "Plan": NAV}.get(kind, SCHEMES)
        for row in csvs[table]:
            source, ended = row["source"], row.get("to", "")
            tests = {
                "source": source in files and source.endswith(f"/{made_from}"),
                "as_of": row.get("as_of") == files.get(source),
                "first_seen": row.get("first_seen") in days,
                "from": row.get("from") in days,
                "to": not ended or (ended in days and ended >= row["from"]),
                "reviewed": row.get("reviewed") in ("yes", "no"),
            }
            for name in (name for name, good in tests.items() if name in row and not good):
                key = f"{kind}: {' -> '.join(list(row.values())[: 2 if kind in LINKS else 1])}"
                values = (key, name, "(does not fit raw_manifest.csv)", row[name])
                found.append(Difference(CHECK_OF[kind], "raw vs CSV", "changed", *values))
    codes = defaultdict(list)
    for row in csvs["scheme_plans"]:
        for isin in filter(None, (row["isin"], row["isin_reinvestment"])):
            codes[isin].append(row["amfi_code"])
    for isin, plans in codes.items():
        if len(plans) > 1:
            text = f"Plan: {', '.join(plans)}"
            found.append(Difference("4e", "CSV", "duplicate", text, "isin", csv=isin))
    return found


def check_rows(raw: Raw, sides: list[Tables]) -> list[Difference]:
    """Every raw row is loaded, waiting or skipped, and the CSVs and Neo4j treat it that way."""
    states: list[Row] = [{code: "skipped" for code, *_ in raw.skipped}, {}, {}]
    for state, tables in zip(states, sides, strict=True):
        for kind, word in ((WAITING, "waiting"), ("Plan", "loaded")):
            gone = history(tables, kind)
            state |= {key[0]: word for key, _ in tables.get(kind, []) if key[0] not in gone}
    found = []
    for code in sorted(set().union(*states)):
        want, have = states[0].get(code, "not in the file"), states[1].get(code, "skipped")
        loaded = states[2].get(code, "not loaded")
        if have != want or (loaded == "loaded") != (want == "loaded"):
            found.append(Difference("2", "all three", "row", code, "state", want, have, loaded))
    total = str(len(raw.skipped) + len(states[1]))
    if total != str(raw.rows):
        found.append(Difference("2", "raw vs CSV", "total", "", "rows", str(raw.rows), total))
    return found


def check_counts(check: str, link: str, side: int, sides: list[Tables]) -> list[Difference]:
    counts = [Counter(key[side] for key, _ in current(tables, link)) for tables in sides]
    found = []
    for name in sorted(set().union(*counts)):
        values = [str(count[name]) for count in counts]
        if len(set(values)) > 1:
            found.append(Difference(check, "all three", "count", name, "schemes", *values))
    return found


def check_single_links(where: str, tables: Tables) -> list[Difference]:
    """A loaded plan has one current scheme; a current scheme has one house and one category."""
    found = []
    for link, side in (("HAS_PLAN", 1), ("OFFERS", 1), ("IN_CATEGORY", 0)):
        kind = ENDS[link][side]
        times = Counter(key[side] for key, _ in current(tables, link))
        for name in sorted({key[0] for key, _ in tables.get(kind, [])} - history(tables, kind)):
            if times[name] != 1:
                text = f"{times[name]} current links"
                values = ("", text) if where == "CSV" else ("", "", text)
                key = f"{kind}: {name}"
                found.append(Difference("6", where, "not exactly one", key, link, *values))
    return found


def describe(tables: Tables, code: str) -> Row:
    """Everything known about one plan, following its current links."""

    def node(kind: str, name: str) -> Row:
        fields = next((f for key, f in tables.get(kind, []) if key[0] == name), {})
        props = [prop for prop in NODES[kind][2] if prop not in WORDING]
        key = {f"{kind}.{NODES[kind][1]}": name}
        return key | {f"{kind}.{prop}": fields.get(prop, "") for prop in props}

    about, scheme = node("Plan", code), ""
    for link, side in (("HAS_PLAN", 1), ("OFFERS", 1), ("IN_CATEGORY", 0)):
        near = code if link == "HAS_PLAN" else scheme
        rows = (row for row in current(tables, link) if row[0][side] == near)
        key, fields = next(rows, (("", "", ""), {}))
        scheme = key[0] if link == "HAS_PLAN" else scheme
        about |= node(ENDS[link][1 - side], key[1 - side])
        about |= {f"{link}.from": "".join(key[2:]), f"{link}.source": fields.get("source", "")}
    return about | {"IN_CATEGORY.amfi_label": fields.get("amfi_label", "")}


def describe_holding(tables: Tables, key: tuple[str, ...]) -> Row:
    """One holding, its security, and the company it reached."""

    def one(kind: str, name: str) -> tuple[tuple[str, ...], Row]:
        rows = (row for row in tables.get(kind, []) if row[0][0] == name)
        return next(rows, (("", "", ""), {}))

    holds = next((fields for k, fields in tables.get("HOLDS", []) if k == key), {})
    issued = one("ISSUED_BY", key[1])[0]
    about = {"Scheme.name": one("Scheme", key[0])[1].get("name", "")}
    about |= {f"HOLDS.{name}": holds.get(name, "") for name in HOLDS_FIELDS}
    for kind, name, props in (
        ("Security", key[1], ["name", "asset_type"]),
        ("Company", issued[1], ["name", "symbol", "isin", "listed"]),
    ):
        about |= {f"{kind}.{prop}": one(kind, name)[1].get(prop, "") for prop in props}
    return about | {"ISSUED_BY.company_id": issued[1], "ISSUED_BY.from": issued[2]}


def take_sample(
    check: str, sides: list[Tables], kind: str, look: Any, hidden: tuple[str, ...] = ()
) -> tuple[list[list[str]], list[Difference]]:
    keys = sorted(key for key, _ in sides[0][kind])
    rows, found = [], []
    for key in random.Random(SEED).sample(keys, min(SAMPLE_SIZE, len(keys))):  # noqa: S311
        raw, ours, graph = (look(tables, key if len(key) > 1 else key[0]) for tables in sides)
        code = " -> ".join(key)
        for name in raw:
            secret = name.endswith(hidden)
            values = [OURS if secret else raw[name], ours[name], graph[name]]
            same = ours[name] == graph[name] and (secret or raw[name] == ours[name])
            rows.append([code, name, *values, "yes" if same else "NO"])
            if not same:
                text = f"{kind}: {code}"
                found.append(Difference(check, "sample", "changed", text, name, *values))
    return rows, found


def check_lines(sides: list[Tables]) -> tuple[list[Counter[str]], list[Difference]]:
    """Portfolio lines by type: each is in Neo4j, or it is of a type that stays in the CSV."""
    types = {key[0]: fields.get("asset_type", "") for key, fields in sides[2].get("Security", [])}
    counts = [Counter(f.get("asset_type", "") for _, f in side[LINE]) for side in sides[:2]]
    counts.append(Counter(types.get(key[1], "no type") for key, _ in sides[2].get("HOLDS", [])))
    found = []
    for name in sorted(set().union(*counts)):
        raw, ours, graph = (count[name] for count in counts)
        wanted = 0 if name.casefold().startswith(STAYS_IN_CSV) else raw
        if raw != ours or graph != wanted:
            values = (name, "lines", str(raw), str(ours), str(graph))
            found.append(Difference("2b", "all three", "count", *values))
    return counts, found


def check_totals(raw: Raw, csvs: Csvs) -> tuple[list[tuple[Any, ...]], list[Difference]]:
    """The arithmetic of each portfolio. Every printed number may be off by half its last digit."""
    lines, found, totals, parts = [], [], 0, 0
    for (scheme, as_of), folio in sorted(raw.portfolios.items()):
        grand, halves = amount(folio.row["aum_lakh"]), HALF_DIGIT[folio.layout]
        ours = [r for r in csvs["holdings"] if (r["scheme_id"], r["as_of"]) == (scheme, as_of)]
        sides = [[r for r in rows if r["in_total"] == "true"] for rows in (folio.lines, ours)]
        size, key = len(sides[0]), f"{scheme} {as_of}"
        for check, name, goal, half, count in (
            (f"5a {scheme}", "percent", 100.0, halves[1], size),
            (f"5b {scheme}", "market_value", grand, halves[0], size + 1),
        ):
            sums = [sum(amount(row[name]) for row in side) for side in sides]
            limit = count * half
            if not all(abs(total - goal) <= limit + 1e-9 for total in sums):
                values = (key, name, f"{sums[0]:.6f}", f"{sums[1]:.6f}")
                found.append(Difference(check, f"sum should be {goal}", "sum", *values))
            note = f"should be {goal:.2f}; tolerance {limit:.6g} = {count} numbers x {half:.7f}"
            texts = [f"{total:.4f}" for total in sums]
            lines.append((check, f"Sum of {name}, {as_of}", [*texts, ""], note))
        for label, value, percent, block in folio.totals:
            totals += 1
            for name, printed, half in (
                ("market_value", value, halves[0]),
                ("percent", percent, halves[1]),
            ):
                total = sum(amount(row[name]) for row in block)
                if not abs(total - printed) <= (len(block) + 1) * half + 1e-9:
                    values = (f"{key}, {label}", name, f"printed {printed}, lines {total:.6f}")
                    found.append(Difference("5c", "raw", "subtotal", *values))
        for where, rows in (("raw", folio.lines), ("CSV", ours)):
            parts += len(rows) if where == "raw" else 0
            for row in rows:
                part = amount(row["market_value"]) / grand * 100
                if not abs(part - amount(row["percent"])) <= halves[1] + 100 * halves[0] / grand:
                    text = f"{row['percent']}, but value / total is {part:.6f}"
                    values = (text, "") if where == "raw" else ("", text)
                    line = f"{key}, line {row['line']}, {row['name']}"
                    found.append(Difference("5d", where, "percent", line, "percent", *values))
    lines.append(("5c", "Each sheet's own totals", [totals, "", ""], "value and percent"))
    note = "tolerance: half the last digit of the percent, plus that of the value as a percent"
    lines.append(("5d", "Percent = value / grand total", [parts, len(csvs["holdings"]), ""], note))
    return lines, found


def check_files(raw: Raw, csvs: Csvs) -> list[Difference]:
    manifest, found = {row["file"]: row for row in csvs["raw_manifest"]}, []
    days = {folio.row["source"]: folio.row["as_of"] for folio in raw.portfolios.values()}
    for name, digest, size in raw.files:
        now = {"file": name, "sha256": digest, "rows": str(size)}
        now |= {"as_of": days[name]} if name in days else {}
        listed = manifest.get(name, dict.fromkeys(now, "(not listed)"))
        for what, text in now.items():
            if listed[what] != text:
                values = (name, what, text, listed[what])
                found.append(Difference("1", "raw vs manifest", "changed", *values))
    read = {name for name, *_ in raw.files}
    for name in manifest:
        if name not in read and (name.startswith(raw.day) or "_portfolio_" in name):
            found.append(Difference("1", "raw vs manifest", "missing", name, "file", "", name))
    return found


def list_unmatched(raw: Raw, companies: Csvs) -> list[list[str]]:
    """Every ISIN in the raw portfolios without a company; unmatched equity comes first."""
    known = {row["isin"] for row in companies["isins"]}
    found: dict[tuple[str, str], list[str]] = {}
    for folio in raw.portfolios.values():
        for row in folio.lines:
            isin, kind = row["isin"], row["asset_type"]
            if isin and isin not in known:
                stays = kind.casefold().startswith(STAYS_IN_CSV)
                start = [isin, row["name"], kind, "", "CSV only" if stays else "in Neo4j"]
                line = found.setdefault((isin, kind), start)
                line[3] = ", ".join(filter(None, (line[3], row["scheme_id"])))
    return sorted(found.values(), key=lambda line: (line[2] != "Equity", line[2], line[0]))


def list_waiting(raw: Raw, csvs: Csvs) -> list[list[str]]:
    rows, unclear = {row["amfi_code"]: row for row in csvs["scheme_plans"]}, []
    for code, plan in sorted(raw.plans.items()):
        if plan.problems:
            row = rows.get(code, defaultdict(str))
            state = "reviewed by a person" if row["reviewed"] == "yes" else "waiting"
            answer = [row["plan"], row["option"], row["note"], "; ".join(plan.problems)]
            unclear.append([code, plan.house, plan.fields["name"], state, *answer])
    return unclear


def reconcile(
    raw: Raw, csvs: Csvs, companies: Csvs, graph: Tables, verify: tuple[int, str]
) -> Result:
    full = csv_tables(csvs)
    expected, differences = raw_tables(raw, csvs)
    ours = csvs["portfolios"], csvs["holdings"], companies
    view = add_holdings(today_only(full, expected), *ours)
    full = add_holdings(full, *ours)
    folios = raw.portfolios.values()
    lines = [line for folio in folios for line in folio.lines]
    expected = add_holdings(expected, [folio.row for folio in folios], lines, companies)
    sides = [expected, view, graph]
    loadable = {kind: rows for kind, rows in full.items() if kind not in ONLY_CSV}
    differences += check_files(raw, csvs) + raw.differences + check_rows(raw, sides)
    differences += check_counts("3a", "OFFERS", 0, sides)
    differences += check_counts("3b", "IN_CATEGORY", 1, sides)
    differences += compare("raw vs CSV", expected, view) + check_origin(csvs)
    differences += compare("CSV vs Neo4j", loadable, graph, skip=WORDING)
    differences += check_single_links("CSV", loadable) + check_single_links("Neo4j", graph)
    by_type, wrong = check_lines(sides)
    differences += wrong
    arithmetic, wrong = check_totals(raw, csvs)
    differences += wrong
    whole, ids = [expected, full, graph], (".from", ".source", ".scheme_id")
    sample, wrong = take_sample("7a", whole, "Plan", describe, ids)
    differences += wrong
    holdings, wrong = take_sample("7b", whole, "HOLDS", describe_holding)
    differences += wrong
    prints = re.findall(r"^fingerprint\s+(\S+)\s+(\S+)\s*$", verify[1], re.M)
    if verify[0] != 0 or len(prints) != 1 or prints[0][0] != prints[0][1]:
        text = f"exit code {verify[0]}, fingerprints {prints}"
        differences.append(Difference("8", "CSV vs Neo4j", "verify.py", "", "result", neo4j=text))

    found, summary = Counter(difference.check for difference in differences), []

    def line(number: str, check: str, counts: Iterable[Any], note: str = "") -> None:
        result = "FAIL" if found[number] else "PASS"
        summary.append([number, check, *counts, found[number], result, note])

    def in_neo4j(kind: str) -> Any:
        if kind in JOINS:
            return len(current(graph, kind))
        gone = history(graph, kind)
        return "" if kind in ONLY_CSV else sum(k[0] not in gone for k, _ in graph.get(kind, []))

    loaded, skipped, waiting = len(view["Plan"]), len(raw.skipped), len(view[WAITING])
    reasons = Counter(reason.split(" (")[0] for *_, reason in raw.skipped).most_common()
    note = f"{loaded} + {skipped} + {waiting}. Skipped: "
    note += ", ".join(f"{number} {reason}" for reason, number in reasons)
    counts = [raw.rows, loaded + skipped + waiting, in_neo4j("Plan")]
    line("1", "Raw files unchanged", [len(raw.files)] * 2 + [""], "SHA-256, row counts, dates")
    line("2", "Raw rows = loaded + skipped + waiting", counts, f"{note}. Neo4j: loaded only")
    here = [kind for kind in by_type[0] if not kind.casefold().startswith(STAYS_IN_CSV)]
    note = "In Neo4j: " + ", ".join(f"{by_type[0][kind]} {kind}" for kind in here)
    stay = [f"{size} {kind}" for kind, size in by_type[0].items() if kind not in here]
    note += "; CSV only: " + ", ".join(stay)
    counts = [sum(count.values()) for count in by_type]
    line("2b", "Portfolio lines = in Neo4j + CSV only", counts, note)
    for check, name, link, side in (
        ("3a", "Schemes per fund house", "OFFERS", 0),
        ("3b", "Schemes per category", "IN_CATEGORY", 1),
    ):
        groups = [len({key[side] for key, _ in current(tables, link)}) for tables in sides]
        line(check, name, groups, "how many houses / categories have schemes")
    for kind in KINDS:
        ended = len(full[kind]) - len(current(full, kind)) if kind in ENDS else 0
        counts = [len(expected[kind]), len(view[kind]), in_neo4j(kind)]
        note = f"and {ended} ended links" if ended else ""
        line(CHECK_OF[kind], f"Every row and field: {kind}", counts, note)
    unknown = sum(len(rows) for kind, rows in graph.items() if kind not in CHECK_OF)
    line(OTHER, "Anything else in Neo4j", ["", "", unknown])
    for check, name, counts, note in arithmetic:
        line(check, name, counts, note)
    counts = ["", loaded, in_neo4j("Plan")]
    line("6", "One current scheme, house and category", counts, "loaded plans")
    for check, name, rows in (("7a", "plans", sample), ("7b", "holdings", holdings)):
        size = len({row[0] for row in rows})
        line(check, f"Sample of {name}, side by side", [size] * 3, f"seed {SEED}")
    line("8", "verify.py --graph funds", [""] * 3, "fingerprint " + " ".join(sum(prints, ())))
    unmatched = list_unmatched(raw, companies)
    equity = sum(row[2] == "Equity" for row in unmatched)
    note = f"ISINs without a company: {len(unmatched)}, of them equity: {equity}"
    next(row for row in summary if row[0] == CHECK_OF["ISSUED_BY"])[7] = note
    waits, sample = list_waiting(raw, csvs), sample + holdings
    return Result(summary, differences, raw.skipped, sample, waits, unmatched)


# --------------------------------------------------------------------------------------- output

HEADERS = {
    "Summary": ["No.", "Check", "Raw", "CSV", "Neo4j", "Differences", "Result", "Note"],
    "Differences": ["Check", "Where", "Kind", "Key", "Field", "Raw", "CSV", "Neo4j"],
    "Skipped": ["Code", "House / company", "Plan name", "Reason"],
    "Unmatched ISINs": ["ISIN", "Name", "Type", "Schemes", "Where"],
    "Sample": ["Key", "Field", "Raw", "CSV", "Neo4j", "Match"],
    "Waiting": ["Code", "House", "Plan name", "State", "Plan", "Option", "CSV note", "Found here"],
}


def write_report(result: Result, folder: Path, today: str) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    tables: list[Any] = [result.summary, result.differences, result.skipped, result.unmatched]
    tables += [result.sample, result.waiting]
    book = Workbook()
    book.remove(book.active)
    for (title, header), rows in zip(HEADERS.items(), tables, strict=True):
        sheet = book.create_sheet(title)
        extra = [[], [EXACT]] if title == "Summary" else []
        for number, row in enumerate([header, *rows, *extra], start=1):
            for column, value in enumerate(row, start=1):
                cell = sheet.cell(number, column, value)
                if isinstance(value, str):
                    cell.data_type = "s"  # never a formula
                if number == 1:
                    cell.font = Font(bold=True)
        for column in range(len(header)):
            longest = max(len(str(row[column])) for row in [header, *rows])
            sheet.column_dimensions[get_column_letter(column + 1)].width = min(longest + 4, 70)
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(header))}{len(rows) + 1}"
    path = folder / f"reconciliation_{today}.xlsx"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        book.save(path)
    except OSError as exc:
        raise GraphError(f"cannot write {path} (is it open in Excel?): {exc}") from None
    return path


def print_summary(result: Result) -> None:
    table = [[str(cell) for cell in line] for line in [HEADERS["Summary"], *result.summary]]
    widths = [max(len(line[column]) for line in table) for column in range(7)]
    for line in table:
        cells = [cell.ljust(width) for cell, width in zip(line, widths, strict=False)]
        print("  ".join([*cells, line[7]]).rstrip())
    for difference in result.differences[:20]:
        text = "  " + " | ".join(part for part in difference if part)
        print(text.encode("ascii", "backslashreplace").decode())  # any console can show it
    if len(result.differences) > 20:
        print(f"  ... {len(result.differences) - 20} more on the sheet Differences")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", metavar="DATE", help="raw folder; default: newest in the manifest")
    parser.add_argument("--source", type=Path, default=FUND_SOURCE, help="folder with the CSVs")
    parser.add_argument(
        "--raw-root", type=Path, default=FUND_RAW, help="folder with the raw folders"
    )
    parser.add_argument("--out", type=Path, default=FUND_EXPORTS, help="folder for the report")
    chosen = parser.parse_args()
    csvs = read_csvs(chosen.source)
    day = chosen.raw or max((row["file"][:10] for row in csvs["raw_manifest"]), default="none")
    raw = read_raw(chosen.raw_root / day, day)
    read_portfolios(chosen.raw_root, csvs, raw)
    companies = read_csvs(COMPANIES.folder / "source", COMPANY_HEADERS)
    result = reconcile(raw, csvs, companies, read_neo4j(), run_verify())
    print(f"Raw files of {day}. {EXACT}\n")
    print_summary(result)
    path = write_report(result, chosen.out, date.today().isoformat())  # noqa: DTZ011 - local day
    print(f"\n{'OK' if result.passed else 'FAILED'}. Report: {path}")
    return 0 if result.passed else 1


if __name__ == "__main__":
    cli(main)

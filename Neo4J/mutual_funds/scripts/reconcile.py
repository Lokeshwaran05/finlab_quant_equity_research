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

from common import FUND_EXPORTS, FUND_RAW, FUND_SOURCE, GraphError, cli, settings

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
WAITING, WAITING_LINK, LABEL = "Waiting plan", "Waiting plan link", "Category label"
ENDS = {kind: spec[1:3] for kind, spec in LINKS.items()} | {WAITING_LINK: ("Scheme", WAITING)}
ONLY_CSV = {WAITING, WAITING_LINK, LABEL}  # never in Neo4j
KINDS = ["FundHouse", "FundCategory", LABEL, "Scheme", "Plan", WAITING, *LINKS, WAITING_LINK]
CHECK_OF = {kind: f"4{letter}" for kind, letter in zip(KINDS, "abcdefghij", strict=True)}
OTHER = "4k"
DATES = {"from", "to", "inception_date"}
PLANS = {"Direct Plan": "Direct", "Regular Plan": "Regular"}
OPTIONS = ["Growth", "IDCW", "Bonus"]
IDCW_WORDS = ["idcw", "idwc", "income distribution", "payout", "reinvest", "dividend"]
FRESH_DAYS, SAMPLE_SIZE, SEED = 7, 20, 20260101
OURS = "(not in the raw file)"
EXACT = "Text and dates are compared exactly, no tolerance. Spaces around a raw cell are cut."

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
class Raw:
    day: str
    files: list[tuple[str, str, int]]  # name, sha256, rows
    rules: dict[str, str]
    rows: int = 0
    plans: dict[str, RawPlan] = field(default_factory=dict)
    skipped: list[list[str]] = field(default_factory=list)
    differences: list[Difference] = field(default_factory=list)


class Result(NamedTuple):
    summary: list[list[Any]]
    differences: list[Difference]
    skipped: list[list[str]]
    sample: list[list[str]]
    waiting: list[list[str]]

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
    raw = Raw(day, [(name, digests[name], rows) for name, rows in sizes.items()], rules, len(lines))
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


# ------------------------------------------------------------------- reading the CSVs and Neo4j


def read_csvs(folder: Path) -> Csvs:
    tables = {}
    for name, header in CSV_HEADERS.items():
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
    if name not in DATES and isinstance(value, str) and value:
        return value
    return f"{value!r} ({type(value).__name__})"


def graph_tables(nodes: Iterable[Any], links: Iterable[Any]) -> Tables:
    """Nodes: labels, properties. Links: labels, properties, type, properties, labels, properties"""

    def split(labels: list[str], props: dict[str, Any]) -> tuple[str, str, Row]:
        label, fields = ":".join(sorted(labels)), {k: graph_text(k, v) for k, v in props.items()}
        key = NODES[label][1] if label in NODES else ""
        return label, fields.pop(key, f"no key: {props}"), fields

    tables: Tables = defaultdict(list)
    for labels, props in nodes:
        label, key, fields = split(labels, props)
        tables[label or "(no label)"].append(((key,), fields))
    for labels, props, kind, link, end_labels, end_props in links:
        (start, one, _), (end, two, _) = split(labels, props), split(end_labels, end_props)
        fields = {name: graph_text(name, value) for name, value in link.items()}
        known = kind in LINKS and LINKS[kind][1:3] == (start, end)
        name = kind if known else f"{start}-{kind}->{end}"
        tables[name].append(((one, two, fields.pop("from", "")), fields))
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


def take_sample(sides: list[Tables]) -> tuple[list[list[str]], list[Difference]]:
    codes = sorted(key[0] for key, _ in sides[0]["Plan"])
    rows, found = [], []
    for code in random.Random(SEED).sample(codes, min(SAMPLE_SIZE, len(codes))):  # noqa: S311
        raw, ours, graph = (describe(tables, code) for tables in sides)
        for name in raw:
            hidden = name.endswith((".from", ".source", ".scheme_id"))
            values = [OURS if hidden else raw[name], ours[name], graph[name]]
            same = ours[name] == graph[name] and (hidden or raw[name] == ours[name])
            rows.append([code, name, *values, "yes" if same else "NO"])
            if not same:
                found.append(Difference("7", "sample", "changed", f"Plan: {code}", name, *values))
    return rows, found


def check_files(raw: Raw, csvs: Csvs) -> list[Difference]:
    manifest, found = {row["file"]: row for row in csvs["raw_manifest"]}, []
    for name, digest, size in raw.files:
        listed = manifest.get(f"{raw.day}/{name}")
        if listed is None:
            raise GraphError(f"raw_manifest.csv does not list {raw.day}/{name}")
        for what, now in (("sha256", digest), ("rows", str(size))):
            if listed[what] != now:
                values = (name, what, now, listed[what])
                found.append(Difference("1", "raw vs manifest", "changed", *values))
    return found


def list_waiting(raw: Raw, csvs: Csvs) -> list[list[str]]:
    rows, unclear = {row["amfi_code"]: row for row in csvs["scheme_plans"]}, []
    for code, plan in sorted(raw.plans.items()):
        if plan.problems:
            row = rows.get(code, defaultdict(str))
            state = "reviewed by a person" if row["reviewed"] == "yes" else "waiting"
            answer = [row["plan"], row["option"], row["note"], "; ".join(plan.problems)]
            unclear.append([code, plan.house, plan.fields["name"], state, *answer])
    return unclear


def reconcile(raw: Raw, csvs: Csvs, graph: Tables, verify: tuple[int, str]) -> Result:
    full = csv_tables(csvs)
    expected, differences = raw_tables(raw, csvs)
    view = today_only(full, expected)
    sides = [expected, view, graph]
    loadable = {kind: rows for kind, rows in full.items() if kind not in ONLY_CSV}
    differences += check_files(raw, csvs) + raw.differences + check_rows(raw, sides)
    differences += check_counts("3a", "OFFERS", 0, sides)
    differences += check_counts("3b", "IN_CATEGORY", 1, sides)
    differences += compare("raw vs CSV", expected, view) + check_origin(csvs)
    differences += compare("CSV vs Neo4j", loadable, graph, skip=WORDING)
    differences += check_single_links("CSV", loadable) + check_single_links("Neo4j", graph)
    sample, wrong = take_sample([expected, full, graph])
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
        if kind in LINKS:
            return len(current(graph, kind))
        gone = history(graph, kind)
        return "" if kind in ONLY_CSV else sum(k[0] not in gone for k, _ in graph.get(kind, []))

    loaded, skipped, waiting = len(view["Plan"]), len(raw.skipped), len(view[WAITING])
    reasons = Counter(reason.split(" (")[0] for *_, reason in raw.skipped).most_common()
    note = f"{loaded} + {skipped} + {waiting}. Skipped: "
    note += ", ".join(f"{number} {reason}" for reason, number in reasons)
    counts = [raw.rows, loaded + skipped + waiting, in_neo4j("Plan")]
    line("1", "Raw files unchanged", [len(raw.files)] * 2 + [""], "SHA-256 and row counts")
    line("2", "Raw rows = loaded + skipped + waiting", counts, f"{note}. Neo4j: loaded only")
    for number, name, link, side in (
        ("3a", "Schemes per fund house", "OFFERS", 0),
        ("3b", "Schemes per category", "IN_CATEGORY", 1),
    ):
        groups = [len({key[side] for key, _ in current(tables, link)}) for tables in sides]
        line(number, name, groups, "how many houses / categories have schemes")
    for kind in KINDS:
        ended = len(full[kind]) - len(current(full, kind)) if kind in ENDS else 0
        counts = [len(expected[kind]), len(view[kind]), in_neo4j(kind)]
        note = f"and {ended} ended links" if ended else ""
        line(CHECK_OF[kind], f"Every row and field: {kind}", counts, note)
    unknown = sum(len(rows) for kind, rows in graph.items() if kind not in CHECK_OF)
    line(OTHER, "Anything else in Neo4j", ["", "", unknown])
    summary.append(["5", "Holdings", "", "", "", "", "NOT APPLICABLE (stage 2)", ""])
    counts = ["", loaded, in_neo4j("Plan")]
    line("6", "One current scheme, house and category", counts, "loaded plans")
    line("7", "Sample, side by side", [len({row[0] for row in sample})] * 3, f"seed {SEED}")
    line("8", "verify.py --graph funds", [""] * 3, "fingerprint " + " ".join(sum(prints, ())))
    return Result(summary, differences, raw.skipped, sample, list_waiting(raw, csvs))


# --------------------------------------------------------------------------------------- output

HEADERS = {
    "Summary": ["No.", "Check", "Raw", "CSV", "Neo4j", "Differences", "Result", "Note"],
    "Differences": ["Check", "Where", "Kind", "Key", "Field", "Raw", "CSV", "Neo4j"],
    "Skipped": ["Code", "House / company", "Plan name", "Reason"],
    "Unmatched ISINs": ["ISIN", "Name", "Reason"],
    "Sample": ["Code", "Field", "Raw", "CSV", "Neo4j", "Match"],
    "Waiting": ["Code", "House", "Plan name", "State", "Plan", "Option", "CSV note", "Found here"],
}


def write_report(result: Result, folder: Path, today: str) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    unmatched = [["Not applicable: this sheet belongs to stage 2 (holdings).", "", ""]]
    tables: list[Any] = [result.summary, result.differences, result.skipped, unmatched]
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
    result = reconcile(read_raw(chosen.raw_root / day, day), csvs, read_neo4j(), run_verify())
    print(f"Raw files of {day}. {EXACT}\n")
    print_summary(result)
    path = write_report(result, chosen.out, date.today().isoformat())  # noqa: DTZ011 - local day
    print(f"\n{'OK' if result.passed else 'FAILED'}. Report: {path}")
    return 0 if result.passed else 1


if __name__ == "__main__":
    cli(main)

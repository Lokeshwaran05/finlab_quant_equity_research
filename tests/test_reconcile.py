"""The reconciler finds planted errors. Small made-up files; no running Neo4j."""

from __future__ import annotations

import csv
import hashlib
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("pdfplumber")
openpyxl = pytest.importorskip("openpyxl")

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "Neo4J" / "scripts"))
sys.path.insert(0, str(REPO / "Neo4J" / "mutual_funds" / "scripts"))

import reconcile as rec  # noqa: E402
from common import GraphError  # noqa: E402

DAY = "2026-12-30"
FUND, TAX = "Alpha Flexi Cap Fund", "Beta Tax Saver"
FLEXI, ELSS = "Equity Schemes - Flexi Cap Fund", "Equity Scheme - ELSS"
VERIFIED = (0, "fingerprint  abc123  abc123\n")
RULES = {"Flexi Cap Fund": "65% in equity", "ELSS - Tax Saver Fund": "80% in equity"}


def isin(number: int) -> str:
    body = f"INF{number:08d}"
    return next(body + str(digit) for digit in range(10) if rec.valid_isin(body + str(digit)))


# code, house, scheme, category, plan column, option column, NAV name, reinvestment ISIN
PLANS = [
    (101, "Alpha", FUND, FLEXI, "Regular Plan", "Growth Option", f"{FUND} - Growth", False),
    (102, "Alpha", FUND, FLEXI, "Direct Plan", "IDCW", f"{FUND} - Direct Plan-Regular IDCW", True),
    (103, "Alpha", FUND, FLEXI, "", "Growth", f"{FUND} - Eco Plan", False),
    (201, "Beta", TAX, ELSS, "Direct Plan", "GROWTH", f"{TAX} - Direct Growth", False),
]


# Two made-up portfolios: ISINs of two companies, a bill that both funds hold, and a future.
ONE, TWO, BILL = "INE001A01011", "INE002A01012", "IN0020260013"
AS_OF = "2026-11-30"
QUANT = [
    ["", "", FUND],
    ["", "", "MONTHLY PORTFOLIO STATEMENT AS ON 30 Nov 2026"],
    "SR|ISIN|NAME OF THE INSTRUMENT|RATING|INDUSTRY|QUANTITY|MARKET VALUE(Rs.in Lakhs)|% to NAV",
    ["", "", "EQUITY & EQUITY RELATED"],
    ["", "", "(a) Listed / awaiting listing on Stock Exchanges"],
    [1, ONE, "One Ltd", "N.A.", "Banks", 100, 600.5, 60.05],
    ["", "", "Sub Total", "", "", "", 600.5, 60.05],
    ["", "", "(b) Unlisted"],
    ["", "", "Sub Total", "", "", "", "", ""],
    ["", "", "Total", "", "", "", 600.5, 60.05],
    ["", "", "DERIVATIVES"],
    ["", "", "(a) Index / Stock Futures"],
    [2, ONE, "One Ltd", "N.A.", "Banks", -5, -10, -1],
    ["", "", "Total", "", "", "", -10, -1],
    ["", "", "MONEY MARKET INSTRUMENTS"],
    ["", "", "c) Treasury Bills"],
    [3, BILL, "91 Days Bill", "SOV", "N.A.", 40, 409.5, 40.95],
    ["", "", "Total", "", "", "", 409.5, 40.95],
    ["", "", "Grand Total", "", "", "", 1000, 100],
    ["", "Notes that are not holdings"],
]
SBI = [
    ["", "", "SCHEME NAME :", TAX],
    ["", "", "PORTFOLIO STATEMENT AS ON :", datetime(2026, 11, 30)],  # noqa: DTZ001
    "|| Name of the Instrument / Issuer|ISIN|Rating / Industry^|Quantity|Market value|% to AUM",
    ["", "", "EQUITY & EQUITY RELATED"],
    ["", "", "Equity Shares"],
    ["", 1, "Two Limited", TWO, "Finance", 10, 1500, 75],
    ["", "", "Total", "", "", "", 1500, 75],
    ["", "", "b) Unlisted", "", "", "", "NIL", "NIL"],
    ["", "", "MONEY MARKET INSTRUMENTS"],
    ["", "", "Treasury Bills"],
    ["", 2, "91 DAY T-BILL", BILL, "Sovereign", 50, 500, 25],
    ["", "", "Total", "", "", "", 500, 25],
    ["", "", "GRAND TOTAL (AUM)", "", "", "", 2000, 100],
    ["", "", "DERIVATIVES"],
    ["", "", "Name of the Instrument", "Long / Short", "Industry ^", "Quantity"],
    ["", "", "Index Futures"],
    ["", 3, "Nifty Index", "Long", "Index", 7, 200, 10],
    ["", "", "Derivatives Total", "", "", "", 200, 10],
    ["", "", "A note", "", "", "", 5, 5],
]


def cells(rows: list[Any]) -> list[tuple[Any, ...]]:
    return [tuple(row.split("|") if isinstance(row, str) else row) for row in rows]


def pdf(texts: list[tuple[int, int, str]]) -> bytes:
    """A one-page PDF with each text at its place."""
    draw = "".join(f"BT /F 9 Tf {x} {y} Td ({text}) Tj ET\n" for x, y, text in texts)
    page = "/Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< {page} /Resources << /Font << /F 5 0 R >> >> >>",
        f"<< /Length {len(draw)} >>\nstream\n{draw}endstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    body, places = "%PDF-1.4\n", []
    for number, text in enumerate(objects, start=1):
        places.append(len(body))
        body += f"{number} 0 obj\n{text}\nendobj\n"
    table = "".join(f"{place:010d} 00000 n \n" for place in places)
    end = f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{len(body)}\n%%EOF\n"
    return f"{body}xref\n0 6\n0000000000 65535 f \n{table}{end}".encode()


def write_raw(folder: Path) -> None:
    folder.mkdir(parents=True)
    nav, rows, section, last = [rec.NAV_HEADER, " "], [], "", ""
    for code, house, scheme, category, plan, option, name, second in PLANS:
        if section != category:
            section = category
            nav.append(f"Open Ended Schemes({category})")
        if last != house:
            last = house
            nav.append(f"{house} Mutual Fund")
        pair = isin(code), isin(code + 5000) if second else ""
        nav.append(f"{code};{pair[0]};{pair[1] or '-'};{scheme};{plan};{option};10;29-Dec-2026")
        start = [f"{house} AMC", code, scheme, "Open Ended", category, name, "100"]
        rows.append([*start, "01-Jan-2013", "", "".join(pair)])
    # Rows to skip. The section has the same house as the one before: AMFI leaves the line out.
    nav.append("Open Ended Schemes(Income)")
    nav.append(f"301;{isin(301)};-;Beta Debt;Direct Plan;Growth;9;29-Dec-2026")
    nav.append(f"Open Ended Schemes({ELSS})")
    nav.append(f"302;{isin(302)};-;Old;Direct Plan;Growth;9;01-Dec-2026")
    for code, kind, category in (
        (301, "Open Ended", "Income"),
        (302, "Open Ended", ELSS),
        (303, "Open Ended", ELSS),
        (304, "Close Ended", "ELSS"),
    ):
        rows.append(["Beta AMC", code, "Old", kind, category, "Old", "1", "01-Jan-2013", "", ""])
    (folder / rec.NAV).write_text("\n".join(nav) + "\n", encoding="utf-8")
    with (folder / rec.SCHEMES).open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows([rec.SCHEME_HEADER.split(","), *rows])
    table = [(72, 700, "A. Equity Schemes:")]
    table += [(72, 680, "No."), (103, 680, "Category"), (168, 680, "Scheme"), (405, 680, "Type")]
    table += [(80, 660, "1"), (103, 660, "Flexi cap"), (168, 660, "65% in"), (405, 660, "Open")]
    table += [(103, 645, "Fund"), (168, 645, "equity"), (405, 645, "ended")]
    table += [(80, 630, "2"), (99, 630, "ELSS - Tax"), (168, 630, "80% in equity")]
    table += [(103, 615, "Saver Fund"), (79, 590, "2.6.3.1"), (115, 590, "Other text")]
    (folder / rec.SEBI).write_bytes(pdf(table))
    for layout, rows in (("quant", QUANT), ("sbi", SBI)):
        book = openpyxl.Workbook()
        book.active.title = "S"
        for row in cells(rows):
            book.active.append([None if cell == "" else cell for cell in row])
        book.save(folder / f"{layout}_portfolio_{AS_OF}.xlsx")


def write_csv(folder: Path, name: str, rows: list[list[Any]]) -> None:
    with (folder / f"{name}.csv").open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows([rec.CSV_HEADERS[name].split(","), *rows])


def write_source(folder: Path, raw: Path) -> None:
    folder.mkdir()
    nav, schemes, sebi = (f"{DAY}/{name}" for name in (rec.NAV, rec.SCHEMES, rec.SEBI))
    listed = []
    quant, sbi = (f"{DAY}/{name}_portfolio_{AS_OF}.xlsx" for name in ("quant", "sbi"))
    for source, rows in ((nav, 6), (schemes, 8), (sebi, 2), (quant, 3), (sbi, 3)):
        digest = hashlib.sha256((raw / source).read_bytes()).hexdigest()
        day = AS_OF if source in (quant, sbi) else DAY
        listed.append([source, "", "", day, "", digest, rows, ""])
    write_csv(folder, "raw_manifest", listed)
    houses = [[f"{name} Mutual Fund", f"{name} AMC", DAY, schemes] for name in ("Alpha", "Beta")]
    write_csv(folder, "fund_houses", houses)
    rules = [[name, "Equity", rule, DAY, sebi, ""] for name, rule in RULES.items()]
    write_csv(folder, "fund_categories", rules)
    labels = [[FLEXI, "Flexi Cap Fund"], [ELSS, "ELSS - Tax Saver Fund"]]
    write_csv(folder, "fund_category_labels", labels)
    names = [["MF-101", FUND], ["MF-201", TAX]]
    write_csv(folder, "schemes", [[*row, "2013-01-01", DAY, schemes] for row in names])
    plans, links = [], []
    for code, _, scheme, _, plan, option, name, second in PLANS:
        answer = [plan.split()[0], rec.option_of(option)] if plan else ["", ""]
        pair = [isin(code), isin(code + 5000) if second else ""]
        end = [DAY, nav, "yes", ""] if plan else [DAY, nav, "no", "no plan"]
        plans.append([code, name, *answer, plan, option, *pair, *end])
        links.append(["MF-101" if scheme == FUND else "MF-201", code, DAY, "", schemes])
    write_csv(folder, "scheme_plans", plans)
    write_csv(folder, "scheme_plan_links", links)
    owners = [["Alpha Mutual Fund", "MF-101"], ["Beta Mutual Fund", "MF-201"]]
    write_csv(folder, "scheme_houses", [[*row, DAY, "", schemes] for row in owners])
    kinds = [["MF-101", *labels[0][::-1]], ["MF-201", *labels[1][::-1]]]
    write_csv(folder, "scheme_categories", [[*row, DAY, "", schemes] for row in kinds])
    write_csv(folder, "scheme_history", [])
    sheets = [["MF-101", "quant", "S", FUND], ["MF-201", "sbi", "S", TAX]]
    write_csv(folder, "portfolio_sheets", sheets)
    folios = [["MF-101", AS_OF, "1000.0", 3, quant], ["MF-201", AS_OF, "2000", 3, sbi]]
    write_csv(folder, "portfolios", folios)
    equity, money = "EQUITY & EQUITY RELATED > ", "MONEY MARKET INSTRUMENTS > "
    listing, bill = f"{equity}(a) Listed / awaiting listing on Stock Exchanges", "Treasury bill"
    futures = "DERIVATIVES > (a) Index / Stock Futures"
    lines = [
        ["MF-101", 6, "One Ltd", ONE, "Equity", listing, "Banks", "", 100, 600.5, 60.05],
        ["MF-101", 13, "One Ltd", ONE, "Future", futures, "Banks", "", -5, "-10.0", -1],
        ["MF-101", 17, "91 Days Bill", BILL, bill, f"{money}c) Treasury Bills"],
        ["MF-201", 6, "Two Limited", TWO, "Equity", f"{equity}Equity Shares", "Finance", ""],
        ["MF-201", 11, "91 DAY T-BILL", BILL, bill, f"{money}Treasury Bills"],
        ["MF-201", 17, "Nifty Index", "", "Future", "DERIVATIVES > Index Futures", "Index", ""],
    ]
    lines[2] += ["", "SOV", 40, 409.5, 40.95]
    lines[3] += [10, 1500, 75]
    lines[4] += ["", "Sovereign", 50, 500, 25]
    lines[5] += [7, 200, 10]
    rows = [[r[0], AS_OF, *r[1:], "true", quant if r[0] == "MF-101" else sbi] for r in lines]
    rows[-1][-2] = "false"
    write_csv(folder, "holdings", rows)


# The company files. The second company has a reviewed group, the first an unreviewed one.
COMPANIES: rec.Csvs = {
    "companies": [
        {"company_id": "C1", "name": "One", "symbol": "ONE", "isin": ONE, "listed": "true"},
        {"company_id": "C2", "name": "Two", "symbol": "", "isin": TWO, "listed": "false"},
    ],
    "isins": [
        {"company_id": "C1", "isin": ONE, "first_seen": "2026-12-29"},
        {"company_id": "C2", "isin": TWO, "first_seen": "2026-12-29"},
    ],
    "groups": [{"name": "Good"}, {"name": "Maybe"}],
    "group_members": [
        dict(zip(rec.COMPANY_HEADERS["group_members"].split(","), row.split("|"), strict=True))
        for row in ("C1|Maybe|2026-12-29||x.csv|no|", "C2|Good|2026-12-29||x.csv|yes|")
    ],
}


class Graph:
    """The Neo4j side as the driver would return it, built from the CSVs."""

    def __init__(self, folder: Path) -> None:
        csvs = rec.read_csvs(folder / "source")
        tables = rec.csv_tables(csvs)
        tables = rec.add_holdings(tables, csvs["portfolios"], csvs["holdings"], COMPANIES)
        self.nodes: list[tuple[list[str], dict[str, Any]]] = []
        self.links: list[tuple[Any, ...]] = []
        for kind, name in rec.KEYS.items():
            for key, fields in tables[kind]:
                kept = {k: self.value(k, v) for k, v in fields.items() if k not in rec.WORDING}
                self.nodes.append(([kind], {name: key[0]} | kept))
        for kind, (start, end) in rec.JOINS.items():
            since = "as_of" if kind == "HOLDS" else "from"
            for key, fields in tables[kind]:
                link = {k: self.value(k, v) for k, v in ({since: key[2]} | fields).items()}
                ends = {rec.KEYS[start]: key[0]}, {rec.KEYS[end]: key[1]}
                self.links.append(([start], ends[0], kind, link, [end], ends[1]))

    @staticmethod
    def value(name: str, text: str) -> Any:
        if name in rec.DIGITS:
            return float(text)
        if name == "listed":
            return text == "true"
        return date.fromisoformat(text) if name in rec.DATES else text

    def props(self, value: str) -> dict[str, Any]:
        return next(props for _, props in self.nodes if value in props.values())

    def link(self, kind: str, end: str) -> dict[str, Any]:
        return next(link[3] for link in self.links if link[2] == kind and end in link[5].values())


World = tuple[Path, Graph]


@pytest.fixture
def world(tmp_path: Path) -> World:
    write_raw(tmp_path / "raw" / DAY)
    write_source(tmp_path / "source", tmp_path / "raw")
    return tmp_path, Graph(tmp_path)


def run(world: World, verify: tuple[int, str] = VERIFIED) -> rec.Result:
    folder, graph = world
    raw = rec.read_raw(folder / "raw" / DAY, DAY)
    csvs = rec.read_csvs(folder / "source")
    rec.read_portfolios(folder / "raw", csvs, raw)
    tables = rec.graph_tables(graph.nodes, graph.links)
    return rec.reconcile(raw, csvs, COMPANIES, tables, verify)


def edit(folder: Path, table: str, change: Callable[[list[str]], list[str]]) -> None:
    path = folder / "source" / f"{table}.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join([lines[0], *change(lines[1:])]) + "\n", encoding="utf-8")


def failed(result: rec.Result) -> set[str]:
    return {line[0] for line in result.summary if line[6] == "FAIL"}


def has(result: rec.Result, where: str, kind: str, key: str, field: str) -> bool:
    return any(d[1:3] == (where, kind) and key in d.key and d.field == field for d in result[1])


def test_everything_agrees(world: World) -> None:
    result = run(world)
    assert result.differences == []
    assert result.passed
    assert result.summary[1][2:5] == [8, 8, 3]
    reasons = [reason for *_, reason in result.skipped]
    assert reasons[:3] == ["not an equity scheme", "old NAV (2026-12-01)", "no NAV published"]
    assert reasons[3:] == ["not open-ended"]
    assert [row[0] for row in result.waiting] == ["103"]
    counts = {line[0]: line[2:5] for line in result.summary}
    assert counts["2b"] == [6, 6, 4]
    assert [counts[rec.CHECK_OF[kind]] for kind in ("Security", "HOLDS")] == [[3] * 3, [4] * 3]
    assert [counts[rec.CHECK_OF[kind]] for kind in ("ISSUED_BY", "PART_OF")] == [[2] * 3, [1] * 3]
    assert result.unmatched == [
        [BILL, "91 Days Bill", "Treasury bill", "MF-101, MF-201", "in Neo4j"]
    ]


def test_wrong_value_in_a_csv(world: World) -> None:
    edit(world[0], "scheme_plans", lambda rows: [r.replace(isin(201), isin(999)) for r in rows])
    result = run(world)
    assert {"4e", "7a"} <= failed(result)
    assert has(result, "raw vs CSV", "changed", "Plan: 201", "isin")
    assert has(result, "CSV vs Neo4j", "changed", "Plan: 201", "isin")


def test_same_wrong_value_in_csv_and_neo4j(world: World) -> None:
    edit(world[0], "schemes", lambda rows: [rows[0].replace("2013-01-01", "2013-01-02"), rows[1]])
    result = run((world[0], Graph(world[0])))
    assert has(result, "raw vs CSV", "changed", "Scheme: MF-101", "inception_date")
    assert not any(d.where == "CSV vs Neo4j" for d in result.differences)


@pytest.mark.parametrize("value", ["Bonus", "", 7])
def test_wrong_value_only_in_neo4j(world: World, value: object) -> None:
    world[1].props("101")["option"] = value
    result = run(world)
    assert has(result, "CSV vs Neo4j", "changed", "Plan: 101", "option")
    assert not any(d.where == "raw vs CSV" for d in result.differences)


def test_date_stored_as_text_in_neo4j(world: World) -> None:
    world[1].props("MF-101")["inception_date"] = "2013-01-01"
    assert has(run(world), "CSV vs Neo4j", "changed", "Scheme: MF-101", "inception_date")


def test_things_only_in_neo4j(world: World) -> None:
    graph, robot = world[1], (["Robot"], {"name": "Y"})
    graph.nodes += [(["Scheme"], {"scheme_id": "MF-9", "name": "X"}), robot]
    graph.props("Beta AMC")["phone"] = "1"
    graph.links.append((["Scheme"], {"scheme_id": "MF-101"}, "LIKES", {}, *robot))
    result = run(world)
    assert has(result, "CSV vs Neo4j", "extra", "Scheme: MF-9", "whole row")
    assert has(result, "CSV vs Neo4j", "extra", "Robot", "whole row")
    assert has(result, "CSV vs Neo4j", "extra", "Scheme-LIKES->Robot", "whole row")
    assert has(result, "CSV vs Neo4j", "changed", "FundHouse: Beta Mutual Fund", "phone")
    assert {"4a", "4d", rec.OTHER, "6"} <= failed(result)


def test_missing_link_in_neo4j(world: World) -> None:
    graph = world[1]
    graph.links = [link for link in graph.links if link[5] != {"amfi_code": "201"}]
    result = run(world)
    assert has(result, "CSV vs Neo4j", "missing", "HAS_PLAN: MF-201 -> 201", "whole row")
    assert has(result, "Neo4j", "not exactly one", "Plan: 201", "HAS_PLAN")


def test_missing_link_in_a_csv(world: World) -> None:
    edit(world[0], "scheme_houses", lambda rows: rows[:1])
    result = run(world)
    assert {"3a", "4g", "6"} <= failed(result)
    assert has(result, "raw vs CSV", "missing", "OFFERS: Beta Mutual Fund -> MF-201", "whole row")


def test_missing_and_extra_plans_in_a_csv(world: World) -> None:
    edit(world[0], "scheme_plans", lambda rows: [*rows[:3], rows[3].replace("201,", "777,", 1)])
    result = run(world)
    assert "2" in failed(result)
    assert has(result, "raw vs CSV", "missing", "Plan: 201", "whole row")
    assert has(result, "raw vs CSV", "extra", "Plan: 777", "whole row")


@pytest.mark.parametrize("table", ["schemes", "scheme_plans", "scheme_categories"])
def test_duplicated_row(world: World, table: str) -> None:
    edit(world[0], table, lambda rows: [*rows, rows[0]])
    result = run(world)
    assert not result.passed
    assert any(d.kind == "duplicate" and "101" in d.key for d in result.differences)


def test_altered_raw_file(world: World) -> None:
    path = world[0] / "raw" / DAY / rec.NAV
    path.write_text(path.read_text(encoding="utf-8").replace(";10;", ";11;"), encoding="utf-8")
    result = run(world)
    assert failed(result) == {"1"}
    assert has(result, "raw vs manifest", "changed", rec.NAV, "sha256")


@pytest.mark.parametrize(("name", "old"), [(rec.NAV, "Option;"), (rec.SCHEMES, "Launch Date")])
def test_changed_raw_columns(world: World, name: str, old: str) -> None:
    path = world[0] / "raw" / DAY / name
    path.write_text(path.read_text(encoding="utf-8").replace(old, "New", 1), encoding="utf-8")
    with pytest.raises(GraphError, match="columns have changed"):
        run(world)


def test_changed_csv_columns(world: World) -> None:
    path = world[0] / "source" / "schemes.csv"
    path.write_text(path.read_text(encoding="utf-8").replace("inception", "x"), encoding="utf-8")
    with pytest.raises(GraphError, match=r"schemes\.csv: the columns should be"):
        run(world)


def test_raw_files_that_disagree_fail(world: World) -> None:
    path = world[0] / "raw" / DAY / rec.NAV
    text = path.read_text(encoding="utf-8").replace(f";{TAX};", ";Beta Tax Saver Fund;")
    path.write_text(text, encoding="utf-8")
    assert has(run(world), "raw", "files disagree", "201", "scheme name")


def test_ended_links_are_history(world: World) -> None:
    folder, source = world[0], f"{DAY}/{rec.SCHEMES}"
    edit(folder, "schemes", lambda rows: [*rows, f"MF-9,Gone,2001-01-01,{DAY},{source}"])
    ended = f"Beta Mutual Fund,MF-9,{DAY},{DAY},{source}"
    edit(folder, "scheme_houses", lambda rows: [*rows, ended])
    graph = Graph(folder)
    assert run((folder, graph)).differences == []
    graph.links = [link for link in graph.links if link[5] != {"scheme_id": "MF-9"}]
    assert has(run((folder, graph)), "CSV vs Neo4j", "missing", "-> MF-9", "whole row")


def test_plan_reviewed_by_a_person(world: World) -> None:
    def review(rows: list[str]) -> list[str]:
        answer = rows[2].replace("Eco Plan,,", "Eco Plan,Regular,Growth").replace(",no,", ",yes,")
        return [*rows[:2], answer, rows[3]]

    edit(world[0], "scheme_plans", review)
    result = run((world[0], Graph(world[0])))
    assert result.differences == []
    assert result.waiting[0][3:6] == ["reviewed by a person", "Regular", "Growth"]


@pytest.mark.parametrize(
    ("plan", "option", "name", "problem"),
    [
        ("Direct Plan", "Growth", "X Fund - Direct Plan - Growth", ""),
        ("Direct Plan", "IDCW", "X Fund - Direct Plan-Regular IDCW", ""),
        ("Direct Plan", "Growth", "X Fund - Regular Premium - Growth", ""),
        ("Direct Plan", "Growth", "X Fund - Dividend Yield - Growth", ""),
        ("Regular Plan", "Growth", "X Fund - Direct - Growth", "plan column says Regular"),
        ("Regular Plan", "Growth- Direct", "X Fund", "plan column says Regular"),
        ("Regular Plan", "Growth", "X Fund - IDCW", "name says IDCW"),
        ("Regular Plan", "Growth", "X Fund - INSTITUTIONAL Growth", "institutional"),
        ("Regular Plan", "Institutional Growth", "X Fund", "institutional"),
        ("Regular Plan", "Cumulative", "X Fund", "option column is"),
        ("", "Growth", "X Fund", "plan column is"),
    ],
)
def test_unclear_plans(plan: str, option: str, name: str, problem: str) -> None:
    nav = ["1", isin(1), "-", "X Fund", plan, option, "10", "29-Dec-2026"]
    row = {"Scheme Name": "X Fund", "Scheme NAV Name": name}
    problems = rec.read_fields(row, nav, isin(1))[1]
    assert len(problems) == bool(problem)
    assert problem in "".join(problems)


def test_isins_must_be_valid_and_the_same_in_both_files() -> None:
    row = {"Scheme Name": "X", "Scheme NAV Name": "X"}
    wrong = isin(1)[:-1] + str((int(isin(1)[-1]) + 1) % 10)
    for first, second, joined, problem in (
        ("-", isin(1), isin(1), []),
        ("-", "", "", ["no valid ISIN"]),
        (wrong, "", wrong, ["no valid ISIN"]),
        (isin(1), "", isin(2), ["ISINs differ between the files"]),
    ):
        nav = ["1", first, second, "X", "Direct Plan", "Growth", "10", "29-Dec-2026"]
        assert rec.read_fields(row, nav, joined)[1] == problem


@pytest.mark.parametrize("verify", [(1, VERIFIED[1]), (0, "fingerprint  abc  abd\n"), (0, "")])
def test_verify_must_pass(world: World, verify: tuple[int, str]) -> None:
    assert failed(run(world, verify)) == {"8"}


def test_report_keeps_text_as_text(world: World) -> None:
    result = run(world)
    result.skipped.append(["=1+1", "+x", "-y", "@z"])
    book = openpyxl.load_workbook(rec.write_report(result, world[0] / "out", DAY))
    assert book.sheetnames == list(rec.HEADERS)
    last = list(book["Skipped"].iter_rows())[-1]
    assert [cell.value for cell in last] == ["=1+1", "+x", "-y", "@z"]
    assert {cell.data_type for cell in last} == {"s"}
    assert book["Skipped"].freeze_panes == "A2"
    assert book["Summary"]["A1"].font.bold
    assert rec.EXACT in [row[0].value for row in book["Summary"].iter_rows()]


@pytest.mark.parametrize(
    ("old", "new", "field", "checks"),
    [
        ("600.5,60.05", "600.6,60.05", "market_value", {"4l", "4n", "5d", "7b"}),
        ("1500,75", "1500,76", "percent", {"4l", "4n", "5a MF-201", "5d", "7b"}),
        (f"One Ltd,{ONE},Equity", f"One Ltd,{ONE},Future", "asset_type", {"2b", "4l", "4n"}),
        (",Sovereign,", ",AAA,", "credit_rating", {"4l", "4n", "7b"}),
    ],
)
def test_wrong_holding_in_a_csv(
    world: World, old: str, new: str, field: str, checks: set[str]
) -> None:
    edit(world[0], "holdings", lambda rows: [row.replace(old, new) for row in rows])
    result = run(world)
    assert checks <= failed(result)
    assert has(result, "raw vs CSV", "changed", "Portfolio line: MF-", field)


@pytest.mark.parametrize(
    ("kind", "end", "name", "value"),
    [
        ("HOLDS", ONE, "percent", 60.06),
        ("HOLDS", ONE, "quantity", "100"),
        ("HOLDS", BILL, "credit_rating", "AAA"),
        ("ISSUED_BY", "C1", "source", "guess"),
        ("PART_OF", "Good", "source", "guess"),
    ],
)
def test_wrong_holding_only_in_neo4j(
    world: World, kind: str, end: str, name: str, value: object
) -> None:
    world[1].link(kind, end)[name] = value
    result = run(world)
    assert has(result, "CSV vs Neo4j", "changed", kind, name)
    assert not any(d.where == "raw vs CSV" for d in result.differences)


def test_wrong_company_scheme_and_missing_group_in_neo4j(world: World) -> None:
    graph = world[1]
    graph.props("C1")["listed"] = False
    graph.props("MF-101")["aum_cr"] = 11.0
    graph.nodes = [node for node in graph.nodes if node[0] != ["Group"]]
    result = run(world)
    assert has(result, "CSV vs Neo4j", "changed", "Company: C1", "listed")
    assert has(result, "CSV vs Neo4j", "changed", "Scheme: MF-101", "aum_cr")
    assert has(result, "CSV vs Neo4j", "missing", "Group: Good", "whole row")


def test_missing_holding_in_a_csv(world: World) -> None:
    edit(world[0], "holdings", lambda rows: rows[1:])
    assert {"2b", "4l", "4m", "4n", "5a MF-101", "5b MF-101"} <= failed(run(world))


def test_wrong_number_in_a_raw_portfolio(world: World) -> None:
    path = world[0] / "raw" / DAY / f"quant_portfolio_{AS_OF}.xlsx"
    book = openpyxl.load_workbook(path)
    book["S"]["G6"] = 601.5
    book.save(path)
    result = run(world)
    assert {"1", "4l", "4n", "5b MF-101", "5c", "5d"} <= failed(result)
    assert has(result, "raw", "subtotal", "line 7, Sub Total", "market_value")


def test_unlisted_and_missing_portfolio_files(world: World) -> None:
    folder = world[0] / "raw" / DAY
    (folder / f"sbi_portfolio_{AS_OF}.xlsx").rename(folder / "sbi_portfolio_other.xlsx")
    result = run(world)
    assert has(result, "raw vs manifest", "changed", "sbi_portfolio_other", "file")
    assert has(result, "raw vs manifest", "missing", f"sbi_portfolio_{AS_OF}", "file")


def test_axis_and_hdfc_layouts() -> None:
    axis = [
        ["", "Axis Fund"],
        ["", "Monthly Portfolio Statement as on November 30, 2026"],
        "|Name of the Instrument|ISIN|Industry|Quantity|Market/Fair Value\n Rs|% to Net\n Assets",
        ["", "Equity & Equity related"],
        ["", "(a) Listed / awaiting listing on Stock Exchanges"],
        ["", "One Ltd", ONE, "Banks", 5, 70.1234, 0.7012],
        ["", "Total", "", "", "", 70.1234, 0.7012],
        ["", "Money Market Instruments"],
        ["", "Treasury Bill"],
        ["", "Bill", BILL, "Sovereign", 5, 20, 0.2],
        ["", "Total", "", "", "", 20, 0.2],
        ["", "Reverse Repo / TREPS"],
        ["", "Clearing House", "", "", "", 10, 0.1],
        ["", "Total", "", "", "", 10, 0.1],
        ["", "Net Receivables / (Payables)", "", "", "", -0.1234, -0.0012],
        ["", "GRAND TOTAL", "", "", "", 100, 1],
        ["", "A note", "", "", "", 1, 1],
    ]
    hdfc = [
        ["HDFC Fund (An open ended scheme)", "HDFC Fund (An open ended scheme)"],
        ["Portfolio as on 30-Nov-2026"],
        "|ISIN|Coupon (%)|Name Of the Instrument|Industry+ /Rating|Quantity|Market/ Fair|% to NAV",
        ["", "EQUITY & EQUITY RELATED"],
        ["", "(a) Listed / awaiting listing on Stock Exchanges"],
        ["", "Equity"],
        ["", ONE, "", "One Ltd", "Banks", 5, 90, 90],
        ["", "Sub Total", "", "", "", "", 90.00000000001, 90],
        ["", "OTHERS"],
        ["", "Net Current Assets"],
        ["", "", "", "Net Current Assets", "", "", 10, 10],
        ["", "Grand Total", "", "", "", "", 100.00000000001, 99.9999999999],
        ["|", "Top Ten Holdings"],
    ]
    found = {}
    for layout, name, rows in (("axis", "Axis Fund", axis), ("hdfc", "HDFC Fund", hdfc)):
        sheet = {"scheme_id": "MF-1", "layout": layout, "sheet": "S", "fund_name": name}
        folio = rec.read_sheet(cells(rows), sheet, "file")
        assert (folio.row["as_of"], folio.row["aum_lakh"]) == (AS_OF, "100.0")
        found[layout] = [(r["asset_type"], r["percent"], r["credit_rating"]) for r in folio.lines]
        raw = rec.Raw(DAY, [], {}, portfolios={("MF-1", AS_OF): folio})
        assert rec.check_totals(raw, {"holdings": folio.lines})[1] == []
    assert found["axis"][:2] == [("Equity", "70.12", ""), ("Treasury bill", "20.0", "Sovereign")]
    assert found["axis"][2:] == [("TREPS", "10.0", ""), ("Cash", "-0.12", "")]
    assert found["hdfc"] == [("Equity", "90.0", ""), ("Cash", "10.0", "")]


@pytest.mark.parametrize(
    ("place", "row", "message"),
    [
        (2, "SR|ISIN|NAME OF THE INSTRUMENT|INDUSTRY|QUANTITY|% to NAV", "columns have changed"),
        (0, ["", "", "Another Fund"], "this is not"),
        (18, ["", "", "The End"], "no grand total"),
        (5, [1, ONE, "One Ltd", "", "Banks", 100, "", ""], "without a value"),
    ],
)
def test_changed_portfolio_sheet_stops(place: int, row: Any, message: str) -> None:
    rows = [*QUANT[:place], row, *QUANT[place + 1 :]]
    sheet = {"scheme_id": "MF-101", "layout": "quant", "sheet": "S", "fund_name": FUND}
    with pytest.raises(GraphError, match=message):
        rec.read_sheet(cells(rows), sheet, "file")


def test_unknown_heading_is_not_guessed() -> None:
    assert rec.type_of("EQUITY & EQUITY RELATED > (c) REIT") == "unknown heading"
    assert rec.type_of("DEBT INSTRUMENTS > (b) Unlisted / Privately Placed") == "unknown heading"

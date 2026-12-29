"""Monthly portfolio files -> holdings, securities and the companies behind them."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from test_company_graph import FakeNeo4j
from test_fund_graph import FIRST, apply, plan, read, source  # noqa: F401 - source is a fixture

REPO = Path(__file__).parents[1]
sys.path.insert(0, str(REPO / "Neo4J" / "scripts"))
sys.path.insert(0, str(REPO / "Neo4J" / "mutual_funds" / "scripts"))
import common  # noqa: E402
import load  # noqa: E402
import refresh_holdings as holdings  # noqa: E402

openpyxl = pytest.importorskip("openpyxl")

TCS, TCS_OLD, OTHER = "INE467B01029", "INE467B01011", "INE999Z01012"
BILL, DAY, FILE = "IN002026Y188", "2026-11-30", "2026-12-30/axis_portfolio_2026-11-30.xlsx"
Line = list[Any]


def sheet(**changes: Line | None) -> list[Line]:
    """A small portfolio in the layout of Axis. ``changes`` replaces lines by their name."""
    lines: dict[str, Line | None] = {
        "fund": ["AXISSCF", "Alpha Small Fund"],
        "blank": [],
        "day": [None, "Monthly Portfolio Statement as on November 30, 2026"],
        "header": [
            None,
            "Name of the Instrument",
            "ISIN",
            "Industry",
            "Quantity",
            "Market/Fair Value\n (Rs. in Lakhs)",
            "% to Net\n Assets",
        ],
        "equity": [None, "Equity & Equity related"],
        "listed": [None, "(a) Listed / awaiting listing on Stock Exchanges"],
        "tcs": ["T1", "Tata Consultancy Services Limited", TCS, "IT - Software", 100, 500.0, 0.5],
        "other": ["T2", "Unknown Limited", OTHER, "Chemicals", 50, 200.0, 0.2],
        "sub": [None, "Sub Total", None, None, None, 700.0, 0.7],
        "unlisted": [None, "(b) Unlisted", None, None, None, "NIL", "NIL"],
        "total": [None, "Total", None, None, None, 700.0, 0.7],
        "derivatives": [None, "Derivatives"],
        "futures": [None, "(a) Index / Stock Futures"],
        "future": ["F1", "TCS December 2026 Future", TCS, None, 10, 50.0, 0.05],
        "future total": [None, "Total", None, None, None, 50.0, 0.05],
        "money": [None, "Money Market Instruments"],
        "bills": [None, "Treasury Bill"],
        "bill": ["B1", "182 Days Tbill", BILL, "Sovereign", 1000, 150.0, 0.15],
        "bill total": [None, "Total", None, None, None, 150.0, 0.15],
        "repo": [None, "Reverse Repo / TREPS"],
        "treps": [None, "Clearing Corporation of India Ltd", None, None, None, 150.0, 0.15],
        "treps total": [None, "Total", None, None, None, 150.0, 0.15],
        "cash": [None, "Net Receivables / (Payables)", None, None, None, -50.0, -0.05],
        "grand": [None, "GRAND TOTAL", None, None, None, 1000.0, 1],
    }
    lines.update(changes)
    return [line for line in lines.values() if line is not None]


def parse(
    lines: list[Line], fund: str = "Alpha Small Fund", day: str = DAY, layout: str = "axis"
) -> tuple[Any, Any]:
    book = openpyxl.Workbook()
    for line in lines:
        book.active.append(line)
    found = holdings.Sheet(holdings.LAYOUTS[layout], book.active, "MF-1", FILE)
    return found.read(fund, day), found.rows


def store(folder: Path, portfolio: Any, rows: list[Any]) -> None:
    old = {n: common.read_rows(n, folder) for n in ("portfolios", "holdings", "raw_manifest")}
    common.write_rows("portfolios", holdings.merge(old["portfolios"], [portfolio]), folder)
    common.write_rows("holdings", holdings.merge(old["holdings"], rows), folder)
    facts = {"url": "u", "publisher": "Alpha", "as_of": DAY, "downloaded_at": DAY, "rows": 1}
    entry = common.RawFileRow(file=FILE, sha256="0" * 64, **facts)
    manifest = holdings.add_to_manifest(old["raw_manifest"], [entry])
    common.write_rows("raw_manifest", manifest, folder)


@pytest.fixture
def funds(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:  # noqa: F811
    """One scheme, and a company graph that knows TCS under two ISINs."""
    apply(source, FIRST, plan(1, "Alpha Small"))
    companies = tmp_path / "companies" / "source"
    company = {"company_id": TCS, "name": "TCS Limited", "symbol": "TCS", "isin": TCS}
    rows = {
        "companies": [common.CompanyRow(**company, listed=True)],
        "isins": [
            common.IsinRow(company_id=TCS, isin=isin, first_seen=FIRST) for isin in (TCS, TCS_OLD)
        ],
        "groups": [common.GroupRow(name="Tata")],
        "group_members": [
            common.PartOfRow.model_validate(
                {
                    "company_id": TCS,
                    "group": "Tata",
                    "from": FIRST,
                    "source": "s",
                    "reviewed": "yes",
                }
            )
        ],
    }
    for name, found in rows.items():
        common.write_rows(name, found, companies)
    changed = common.Graph("companies", "neo4j_database", companies.parent, (), ())
    monkeypatch.setattr(common, "COMPANIES", changed)
    return source


def test_every_line_keeps_its_type_and_only_securities_reach_neo4j(funds: Path) -> None:
    portfolio, rows = parse(sheet())
    assert [r.asset_type for r in rows] == [
        "Equity",
        "Equity",
        "Future",
        "Treasury bill",
        "TREPS",
        "Cash",
    ]
    assert portfolio.aum_lakh == 1000
    bill = rows[3]
    assert (bill.credit_rating, bill.industry, bill.percent) == ("Sovereign", None, 15.0)
    store(funds, portfolio, rows)
    snap = read(funds)
    assert {key[1] for key in snap.items["HOLDS"]} == {TCS, OTHER, BILL}
    held = snap.items["HOLDS"][("MF-1", TCS, DAY)]
    assert (held["percent"], held["quantity"]) == (50.0, 100), "the future is not added to it"
    assert snap.items["Scheme"][("MF-1",)]["aum_cr"] == 10.0


def test_a_share_with_an_unknown_isin_gets_no_company(funds: Path) -> None:
    store(funds, *parse(sheet()))
    snap = read(funds)
    assert (OTHER,) in snap.items["Security"]
    assert [key[:2] for key in snap.items["ISSUED_BY"]] == [(TCS, TCS)]
    assert list(snap.items["Company"]) == [(TCS,)]
    assert [key[:2] for key in snap.items["PART_OF"]] == [(TCS, "Tata")]


def test_an_old_isin_finds_the_same_company(funds: Path) -> None:
    line = ["T1", "Tata Consultancy", TCS_OLD, "IT - Software", 100, 500.0, 0.5]
    store(funds, *parse(sheet(tcs=line)))
    assert [key[:2] for key in read(funds).items["ISSUED_BY"]] == [(TCS_OLD, TCS)]


def test_loading_holdings_twice_changes_nothing(
    funds: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store(funds, *parse(sheet()))
    monkeypatch.setattr(load, "read_source", lambda graph: common.read_source(funds, graph))
    neo4j = FakeNeo4j()
    assert load.load(neo4j, common.FUNDS) > 0
    assert load.load(neo4j, common.FUNDS) == 0
    before = read(funds).fingerprint()
    store(funds, *parse(sheet()))
    assert read(funds).fingerprint() == before


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"tcs": ["T1", "TCS", TCS, "IT", 100, 501.0, 0.5]}, "add up to"),
        ({"tcs": ["T1", "TCS", TCS, "IT", 100, 500.0, 0.51]}, "add up to"),
        ({"cash": None}, "GRAND TOTAL"),
        ({"grand": None}, "was found"),
        ({"listed": [None, "(a) Something new"]}, "unknown heading"),
        ({"header": [None, "Name of the Instrument", "ISIN", "Sector"]}, "not there exactly once"),
        ({"tcs": ["T1", "TCS", None, "IT", 100, 500.0, 0.5]}, "needs an ISIN"),
        ({"tcs": ["T1", "TCS", TCS, "IT", None, "NIL", "NIL"]}, "without a value"),
        ({"future": ["F1", "Future", None, None, "ten", 50.0, 0.05]}, "is not a quantity"),
        ({"unlisted": ["T3", "Late", TCS_OLD, "IT", 1, 1.0, 0.001]}, "stands below no heading"),
        ({"tcs": ["T1", None, TCS, "IT", 100, 500.0, 0.5]}, "has no name"),
        ({"tcs": ["T1", "TCS", TCS, "IT", 100, "500 Lakh", 0.5]}, "is not a value"),
    ],
)
def test_a_wrong_number_or_a_changed_layout_stops_the_run(
    changes: dict[str, Line | None], message: str
) -> None:
    with pytest.raises(common.GraphError, match=message):
        parse(sheet(**changes))


def test_two_swapped_percents_are_caught_although_the_total_fits() -> None:
    swapped = {
        "tcs": ["T1", "TCS", TCS, "IT", 100, 500.0, 0.2],
        "other": ["T2", "Unknown", OTHER, "Chemicals", 50, 200.0, 0.5],
    }
    with pytest.raises(common.GraphError, match="should be"):
        parse(sheet(**swapped))


def test_headings_in_the_isin_column_are_read_like_hdfc_writes_them() -> None:
    lines: list[Line] = [
        ["Alpha Small Fund (An open ended equity scheme)"],
        ["Portfolio as on 30-Nov-2026"],
        [None, *holdings.LAYOUTS["hdfc"].columns.values()],
        [None, None, "EQUITY & EQUITY RELATED"],
        [None, None, "Equity"],
        ["|", "TCS", TCS, "IT", 100, 900.1, 90.01],
        [None, None, "Sub Total", None, None, 900.1000000001, 90.0099999997],
        [None, None, "OTHERS"],
        [None, None, "Net Current Assets"],
        [None, "Net Current Assets", None, None, None, 99.9, 9.99],
        [None, None, "Grand Total", None, None, 1000.0000000001, 99.9999999997],
    ]
    portfolio, rows = parse(lines, layout="hdfc")
    assert portfolio.aum_lakh == 1000
    assert [(r.name, r.asset_type) for r in rows] == [
        ("TCS", "Equity"),
        ("Net Current Assets", "Cash"),
    ]


def test_the_wrong_fund_or_month_is_refused() -> None:
    with pytest.raises(common.GraphError, match="the fund is"):
        parse(sheet(), fund="Beta Fund")
    with pytest.raises(common.GraphError, match="the portfolio is from"):
        parse(sheet(), day="2026-10-31")


def test_one_share_on_two_lines_becomes_one_link_with_the_sum(funds: Path) -> None:
    line = ["T2", "TCS locked in", TCS, "IT", 50, 200.0, 0.2]
    portfolio, rows = parse(sheet(other=line))
    assert len(rows) == 6, "both lines stay in the CSV"
    store(funds, portfolio, rows)
    held = read(funds).items["HOLDS"][("MF-1", TCS, DAY)]
    assert (held["quantity"], held["market_value"], held["percent"]) == (150, 700.0, 70.0)


def test_a_share_that_lists_later_changes_its_type(funds: Path) -> None:
    portfolio, rows = parse(sheet())
    before = {"as_of": "2026-10-31", "asset_type": "Unlisted equity"}
    old = [row.model_copy(update=before) for row in rows if row.isin == OTHER]
    store(funds, portfolio.model_copy(update={"as_of": "2026-10-31", "rows": 1}), old)
    assert read(funds).items["Security"][(OTHER,)]["asset_type"] == "Unlisted equity"
    store(funds, portfolio, rows)
    assert read(funds).items["Security"][(OTHER,)]["asset_type"] == "Equity"


def test_an_empty_line_is_not_taken_for_a_heading() -> None:
    empty = [None, "Margin money", None, None, None, "NIL", "NIL"]
    _, rows = parse(sheet(unlisted=None, sub=None, blank=[], other=empty, **REST))
    assert [r.asset_type for r in rows][:2] == ["Equity", "Equity"]


REST: dict[str, Line | None] = {
    "total": ["T2", "Unknown Limited", OTHER, "Chemicals", 50, 200.0, 0.2],
    "derivatives": [None, "Total", None, None, None, 700.0, 0.7],
    "futures": [None, "Derivatives"],
    "future": [None, "(a) Index / Stock Futures"],
    "future total": ["F1", "TCS December 2026 Future", TCS, None, 10, 50.0, 0.05],
    "money": [None, "Total", None, None, None, 50.0, 0.05],
    "bills": [None, "Money Market Instruments"],
    "bill": [None, "Treasury Bill"],
    "bill total": ["B1", "182 Days Tbill", BILL, "Sovereign", 1000, 150.0, 0.15],
}


def test_a_tiny_holding_has_no_percent() -> None:
    lines = sheet(
        tcs=["T1", "TCS", TCS, "IT", 100, 699.99, 0.7],
        other=["T2", "Tiny Limited", OTHER, "Chemicals", 1, 0.01, "$0.00%"],
    )
    _, rows = parse(lines)
    assert rows[1].percent is None


def test_an_older_folder_does_not_replace_a_revised_file() -> None:
    portfolio, _ = parse(sheet())
    revised = portfolio.model_copy(update={"source": FILE.replace("2026-12-30", "2027-01-15")})
    with pytest.raises(common.GraphError, match="is newer than"):
        holdings.refuse_older_files([revised], [portfolio])
    holdings.refuse_older_files([portfolio], [revised])


def test_a_sheet_linked_to_the_wrong_scheme_is_refused(
    funds: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(holdings, "FUND_SOURCE", funds)
    row = {"scheme_id": "MF-1", "layout": "axis", "sheet": "S"}
    holdings.check_schemes([common.PortfolioSheetRow(**row, fund_name="ALPHA SMALL")])
    with pytest.raises(common.GraphError, match="not 'Beta Small'"):
        holdings.check_schemes([common.PortfolioSheetRow(**row, fund_name="Beta Small")])


def test_an_isin_of_two_companies_is_refused(funds: Path) -> None:
    folder = common.COMPANIES.folder / "source"
    rows = common.read_rows("isins", folder)
    extra = rows[0].model_copy(update={"company_id": "OTHER"})
    common.write_rows("isins", [*rows, extra], folder)
    store(funds, *parse(sheet()))
    with pytest.raises(common.GraphError, match="belongs to two companies"):
        read(funds)


def test_a_revised_file_that_drops_a_holding_is_refused() -> None:
    _, rows = parse(sheet())
    with pytest.raises(common.GraphError, match="no longer has 1 holdings"):
        holdings.refuse_lost_holdings(rows, rows[1:])
    holdings.refuse_lost_holdings(rows, rows)


def test_the_committed_holdings_are_complete() -> None:
    rows = common.read_rows("holdings", common.FUND_SOURCE)
    for portfolio in common.read_rows("portfolios", common.FUND_SOURCE):
        mine = [r for r in rows if (r.scheme_id, r.as_of) == (portfolio.scheme_id, portfolio.as_of)]
        assert len(mine) == portfolio.rows
        total = sum(r.market_value for r in mine if r.in_total)
        assert total == pytest.approx(portfolio.aum_lakh, abs=1)

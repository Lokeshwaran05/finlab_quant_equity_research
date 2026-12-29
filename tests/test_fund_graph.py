"""The mutual fund graph, from small AMFI files made here to a stand-in for Neo4j."""

from __future__ import annotations

import csv
import io
import sys
from pathlib import Path
from typing import Any

import pytest
from test_company_graph import FakeNeo4j

REPO = Path(__file__).parents[1]
sys.path.insert(0, str(REPO / "Neo4J" / "scripts"))
sys.path.insert(0, str(REPO / "Neo4J" / "mutual_funds" / "scripts"))

import common  # noqa: E402
import load  # noqa: E402
import rebuild  # noqa: E402
import refresh_funds as funds  # noqa: E402

HOUSE, COMPANY = "Alpha Mutual Fund", "Alpha AMC Limited"
SMALL, NEW_SMALL = "Equity Scheme - Small Cap Fund", "Equity Schemes - Small Cap Fund"
MID = "Equity Scheme - Mid Cap Fund"
FIRST, LATER = "2026-01-05", "2026-06-05"


def plan(code: int, name: str, category: str = SMALL, **extra: str) -> dict[str, str]:
    """One plan, as both AMFI files describe it."""
    return {
        "code": str(code),
        "name": name,
        "category": category,
        "plan": "Direct Plan",
        "option": "Growth Option",
        "full": f"{name} - Direct Plan - Growth",
        "isin": f"INF{code:08d}1",
        "reinvest": "",
        "day": "02-Jan-2026",
        "kind": "Open Ended",
        **extra,
    }


def amfi(*plans: dict[str, str]) -> tuple[bytes, bytes]:
    nav = [";".join(funds.NAV_HEADER)]
    table = io.StringIO()
    writer = csv.writer(table)
    writer.writerow(funds.SCHEME_HEADER)
    for p in plans:
        section = f"{p['kind']} Schemes({p.get('nav category', p['category'])})"
        nav += [" ", section, " ", p.get("house", HOUSE), " "]
        name = p.get("nav name", p["name"])
        cells = [p["code"], p["isin"] or "-", p["reinvest"] or "-", name, p["plan"]]
        nav.append(";".join([*cells, p["option"], "10.5", p["day"]]))
        row = [COMPANY, p["code"], p["name"], p["kind"], p["category"], p["full"], "500"]
        writer.writerow([*row, p.get("launched", "01-Jan-2013"), "", p["isin"] + p["reinvest"]])
    return "\r\n".join(nav).encode(), table.getvalue().encode()


def apply(folder: Path, today: str, *plans: dict[str, str]) -> None:
    nav, schemes = amfi(*plans)
    selection = funds.select(funds.parse_nav(nav), funds.parse_schemes(schemes), today)
    for name, rows in funds.refresh(selection, folder, today, today).items():
        common.write_rows(name, rows, folder)
    names = (funds.NAV_FILE, funds.SCHEME_FILE)
    old = funds.rows_or_empty("raw_manifest", folder)
    facts = {"url": "u", "publisher": "AMFI", "as_of": today, "downloaded_at": today, "rows": 1}
    new = [common.RawFileRow(file=f"{today}/{n}", sha256="0" * 64, **facts) for n in names]
    common.write_rows("raw_manifest", funds.add_to_manifest(old, new), folder)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    folder = tmp_path / "source"
    labels = {SMALL: "Small Cap Fund", NEW_SMALL: "Small Cap Fund", MID: "Mid Cap Fund"}
    common.write_rows(
        "fund_category_labels",
        [common.CategoryLabelRow(amfi_label=a, category=c) for a, c in labels.items()],
        folder,
    )
    common.write_rows(
        "fund_categories",
        [
            common.FundCategoryRow(name=n, asset_class="Equity", as_of=FIRST, source="s")
            for n in sorted(set(labels.values()))
        ],
        folder,
    )
    for name in ("portfolio_sheets", "portfolios", "holdings"):
        common.write_rows(name, [], folder)
    return folder


def read(folder: Path) -> common.Snapshot:
    return common.read_source(folder, common.FUNDS)


def spans(folder: Path, name: str, *columns: str) -> list[tuple[Any, ...]]:
    return [
        (*(getattr(row, c) for c in columns), row.start, row.end)
        for row in common.read_rows(name, folder)
    ]


def decide(folder: Path, what: Any, old: str, new: str) -> None:
    row = common.SchemeHistoryRow(
        scheme_id=old, what=what, old=old, new=new, date=LATER, source="notice"
    )
    common.write_rows("scheme_history", [row], folder)


def test_the_committed_fund_files_are_valid() -> None:
    snap = read(common.FUND_SOURCE)
    assert snap.counts()["Scheme"] > 500
    small = {key[0] for key in snap.items["IN_CATEGORY"] if key[1] == "Small Cap Fund"}
    houses = {key[0] for key in snap.items["OFFERS"] if key[1] in small}
    wanted = {f"{n} Mutual Fund" for n in ("quant", "HDFC", "SBI", "Axis")}
    assert wanted <= houses


def test_one_scheme_has_many_plans_and_loading_twice_changes_nothing(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regular = plan(101, "Alpha Small", plan="Regular Plan", full="Alpha Small - Regular - Growth")
    apply(source, FIRST, plan(102, "Alpha Small"), regular)
    for module in (load, rebuild):
        monkeypatch.setattr(module, "read_source", lambda graph: common.read_source(source, graph))
    neo4j = FakeNeo4j()
    assert rebuild.rebuild(neo4j, common.FUNDS) is True
    assert {k: len(v) for k, v in neo4j.items.items()} == {
        "FundHouse": 1,
        "Scheme": 1,
        "FundCategory": 2,
        "Plan": 2,
        "OFFERS": 1,
        "IN_CATEGORY": 1,
        "HAS_PLAN": 2,
    }
    assert ("MF-101",) in neo4j.items["Scheme"]
    before = neo4j.writes
    assert load.load(neo4j, common.FUNDS) == 0
    assert neo4j.writes == before


def test_the_same_files_again_change_nothing(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"))
    before = read(source).fingerprint()
    apply(source, LATER, plan(1, "Alpha Small"))
    assert read(source).fingerprint() == before
    assert common.read_rows("scheme_history", source) == []


def test_a_renamed_scheme_keeps_its_id_and_its_old_name(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"))
    apply(source, LATER, plan(1, "Alpha Tiny Companies"))
    (scheme,) = common.read_rows("schemes", source)
    assert (scheme.scheme_id, scheme.name) == ("MF-1", "Alpha Tiny Companies")
    assert spans(source, "scheme_houses", "scheme_id") == [("MF-1", FIRST, None)]
    old = {(r.what, r.old) for r in common.read_rows("scheme_history", source)}
    assert old == {("name", "Alpha Small"), ("plan name", "Alpha Small - Direct Plan - Growth")}


def test_a_changed_category_ends_the_old_link(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Fund"))
    apply(source, LATER, plan(1, "Alpha Fund", MID))
    assert spans(source, "scheme_categories", "category") == [
        ("Mid Cap Fund", LATER, None),
        ("Small Cap Fund", FIRST, LATER),
    ]
    read(source)


def test_amfis_new_wording_is_not_a_changed_category(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Fund"))
    apply(source, LATER, plan(1, "Alpha Fund", NEW_SMALL))
    links = spans(source, "scheme_categories", "category", "amfi_label")
    assert links == [("Small Cap Fund", NEW_SMALL, FIRST, None)]
    (row,) = common.read_rows("scheme_history", source)
    assert (row.what, row.old) == ("category label", SMALL)


def test_a_wording_not_seen_before_stops_the_refresh(source: Path) -> None:
    with pytest.raises(common.GraphError, match="not seen before"):
        apply(source, FIRST, plan(1, "Alpha Fund", "Equity Schemes - Nano Cap Fund"))


def test_merging_schemes_keeps_the_survivor_and_ends_the_other(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"), plan(2, "Alpha Tiny"))
    apply(source, LATER, plan(1, "Alpha Small"), plan(2, "Alpha Small"))
    assert spans(source, "scheme_houses", "scheme_id") == [
        ("MF-1", FIRST, None),
        ("MF-2", FIRST, LATER),
    ]
    assert spans(source, "scheme_plan_links", "scheme_id", "amfi_code") == [
        ("MF-1", "1", FIRST, None),
        ("MF-1", "2", LATER, None),
        ("MF-2", "2", FIRST, LATER),
    ]
    assert len(read(source).items["Scheme"]) == 2, "the merged scheme stays in the history"
    history = [(r.what, r.old, r.new) for r in common.read_rows("scheme_history", source)]
    assert ("merged", "MF-2", "MF-1") in history


def test_a_merger_under_a_new_name_needs_a_person(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"), plan(2, "Alpha Tiny"))
    merged = (plan(1, "Alpha Emerging"), plan(2, "Alpha Emerging"))
    with pytest.raises(common.GraphError, match="Say which one continues"):
        apply(source, LATER, *merged)
    decide(source, "merged", "MF-1", "MF-2")
    apply(source, LATER, *merged)
    current = [r.scheme_id for r in common.read_rows("scheme_houses", source) if not r.end]
    assert current == ["MF-2"]


def test_a_plan_without_a_recent_nav_ends(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"), plan(2, "Alpha Tiny"))
    stale = plan(2, "Alpha Tiny", day="01-Dec-2025")
    apply(source, LATER, plan(1, "Alpha Small"), stale)
    assert ("MF-2", FIRST, LATER) in spans(source, "scheme_houses", "scheme_id")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"plan": ""}, "plan column says ''"),
        ({"option": "Cumulative"}, "option column says 'Cumulative'"),
        ({"option": "IDCW"}, "but the plan name says Growth"),
        ({"plan": "Regular Plan"}, "another field says Direct"),
        ({"option": "INSTITUTIONAL Plan - Growth"}, "institutional plan"),
        ({"plan": "Regular Plan", "full": "Regular Premium - Direct"}, "another field says Direct"),
        ({"isin": ""}, "no ISIN"),
        ({"isin": "INE467B01029"}, "not a fund ISIN"),
    ],
)
def test_unclear_plans_wait_for_review(source: Path, change: dict[str, str], reason: str) -> None:
    apply(source, FIRST, plan(1, "Alpha Small", **change))
    (row,) = common.read_rows("scheme_plans", source)
    assert row.reviewed == "no"
    assert reason in row.note
    snap = read(source)
    assert snap.items["Plan"] == snap.items["HAS_PLAN"] == {}
    assert len(snap.items["OFFERS"]) == 1, "the scheme itself is clear"


def test_a_reviewed_plan_stays_reviewed_while_amfi_says_the_same(source: Path) -> None:
    unclear = plan(1, "Alpha Small", plan="")
    apply(source, FIRST, unclear)
    (row,) = common.read_rows("scheme_plans", source)
    settled = row.model_copy(update={"plan": "Direct", "option": "Growth", "reviewed": "yes"})
    common.write_rows("scheme_plans", [settled], source)
    apply(source, LATER, unclear)
    assert common.read_rows("scheme_plans", source) == [settled]


def test_a_loaded_plan_that_becomes_unclear_keeps_its_values_and_is_reported(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"))
    before = read(source).fingerprint()
    for _ in range(2):
        apply(source, LATER, plan(1, "Alpha Small", option="IDCW"))
    assert read(source).fingerprint() == before, "it is in Neo4j already, and nothing is deleted"
    (row,) = common.read_rows("scheme_history", source)
    assert (row.what, row.old) == ("unclear", "1")


# --------------------------------------------------------------------------- later refreshes


def test_names_that_swap_do_not_swap_the_ids(source: Path) -> None:
    apply(source, FIRST, plan(1, "One"), plan(2, "Two"))
    apply(source, LATER, plan(1, "Two"), plan(2, "One"))
    names = {r.scheme_id: r.name for r in common.read_rows("schemes", source)}
    assert names == {"MF-1": "Two", "MF-2": "One"}


def test_taking_the_name_of_a_stopped_scheme_does_not_take_its_id(source: Path) -> None:
    apply(source, FIRST, plan(1, "One"), plan(2, "Two"))
    apply(source, LATER, plan(1, "One", day="01-Dec-2025"), plan(2, "One"))
    current = [r.scheme_id for r in common.read_rows("scheme_houses", source) if not r.end]
    assert current == ["MF-2"]


def test_a_half_finished_rename_waits_and_a_real_split_needs_a_person(source: Path) -> None:
    apply(source, FIRST, plan(1, "One"), plan(2, "One"))
    split = (plan(1, "One B"), plan(2, "One"))
    with pytest.raises(common.GraphError, match="under two names"):
        apply(source, LATER, *split)
    decide(source, "split", "MF-1", "One B")
    apply(source, LATER, *split)
    names = {r.scheme_id: r.name for r in common.read_rows("schemes", source)}
    assert names == {"MF-1": "One", "MF-1-2": "One B"}
    read(source)


@pytest.mark.parametrize(
    "field", [{"nav name": "Alpha New"}, {"nav category": MID}], ids=["name", "category"]
)
def test_amfi_files_that_disagree_about_a_scheme_stop_the_refresh(
    source: Path, field: dict[str, str]
) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"))
    with pytest.raises(common.GraphError, match="Download both again"):
        apply(source, LATER, plan(1, "Alpha Small", **field))
    assert spans(source, "scheme_houses", "scheme_id") == [("MF-1", FIRST, None)]


def test_a_wrong_date_or_a_cut_off_file_cannot_end_every_scheme(source: Path) -> None:
    many = [plan(n, f"Alpha {n}") for n in range(1, 31)]
    apply(source, FIRST, *many)
    with pytest.raises(common.GraphError, match="after the download"):
        apply(source, LATER, *many, plan(99, "Alpha 99", day="02-Jan-2027"))
    with pytest.raises(common.GraphError, match="may be incomplete"):
        apply(source, LATER, *many[:10])
    assert all(end is None for *_, end in spans(source, "scheme_houses"))


def test_a_fund_house_line_that_went_missing_is_noticed() -> None:
    nav, schemes = amfi(plan(1, "A"), plan(2, "B", house="Beta Mutual Fund"))
    with pytest.raises(common.GraphError, match="joins"):
        funds.select(funds.parse_nav(nav), funds.parse_schemes(schemes), LATER)


def test_a_change_undone_on_the_same_day_leaves_no_duplicate(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Fund"))
    for category in (MID, SMALL, MID):
        apply(source, LATER, plan(1, "Alpha Fund", category))
        read(source)
    current = [r.category for r in common.read_rows("scheme_categories", source) if not r.end]
    assert current == ["Mid Cap Fund"]


def test_two_launch_dates_keep_the_known_one(source: Path) -> None:
    apply(source, FIRST, plan(1, "One"), plan(2, "One"))
    apply(source, LATER, plan(1, "One"), plan(2, "One", launched="01-Jan-2020"))
    (scheme,) = common.read_rows("schemes", source)
    assert scheme.inception_date == "2013-01-01"


def test_new_files_are_checked_before_they_replace_the_old_ones(source: Path) -> None:
    apply(source, FIRST, plan(1, "One"), plan(2, "Two"))
    rows = common.read_rows("scheme_plans", source)
    same = [row.model_copy(update={"isin": rows[0].isin}) for row in rows]
    names = (*(n for n in common.FILES if n.startswith("scheme")), "fund_houses", "raw_manifest")
    result = {name: common.read_rows(name, source) for name in (*names, "fund_categories")}
    with pytest.raises(common.GraphError, match="belongs to plans"):
        funds.check_together({**result, "scheme_plans": same}, source)
    assert common.read_rows("scheme_plans", source) == rows


def test_a_reinvestment_only_plan_and_growth_in_a_name_are_clear() -> None:
    cases = [
        plan(1, "A", option="IDCW Reinvestment", isin="", reinvest="INF000000001", full="A-Direct"),
        plan(2, "Alpha Growth Fund", option="IDCW", full="Alpha Growth Fund - Direct - IDCW"),
        plan(3, "Alpha Dividend Yield Fund", full="Alpha Dividend Yield Fund Direct Growth"),
        plan(4, "Alpha", option="Bonus", full="Alpha - Direct Plan Growth Plan - Bonus Option"),
    ]
    nav, schemes = amfi(*cases)
    chosen = funds.select(funds.parse_nav(nav), funds.parse_schemes(schemes), LATER).plans
    assert [found.unclear for found in chosen.values()] == [()] * 4
    assert [found.option for found in chosen.values()] == ["IDCW", "IDCW", "Growth", "Bonus"]


def test_every_plan_is_chosen_or_skipped_with_a_reason() -> None:
    nav, schemes = amfi(
        plan(1, "Alpha Small"),
        plan(2, "Alpha Debt", "Debt Scheme - Gilt Fund"),
        plan(3, "Alpha Closed", kind="Close Ended"),
        plan(4, "Alpha Old", day="01-Dec-2025"),
    )
    chosen = funds.select(funds.parse_nav(nav), funds.parse_schemes(schemes), LATER)
    assert list(chosen.plans) == ["1"]
    assert chosen.skipped == {
        "2": "not an equity scheme: Debt Scheme - Gilt Fund",
        "3": "not open-ended: Close Ended",
        "4": "last NAV is from 2025-12-01",
    }


def test_a_changed_layout_is_refused() -> None:
    nav, schemes = amfi(plan(1, "Alpha Small"))
    for content in (
        nav.replace(b"Plan;Option", b"Option;Plan"),
        nav.replace(b";10.5;", b";"),
        nav.replace(b"02-Jan-2026", b"2026-01-02"),
        b"<html>not found</html>",
    ):
        with pytest.raises(common.GraphError, match="layout"):
            funds.parse_nav(content)
    for content in (schemes.replace(b"AMC,Code", b"Code,AMC"), b"<html></html>"):
        with pytest.raises(common.GraphError, match="layout"):
            funds.parse_schemes(content)


def test_a_raw_file_must_stay_the_file_in_the_manifest() -> None:
    facts = {"url": "u", "publisher": "AMFI", "as_of": FIRST, "downloaded_at": FIRST, "rows": 1}
    old = common.RawFileRow(file="a", sha256="0" * 64, **facts)
    with pytest.raises(common.GraphError, match="no longer the file"):
        funds.add_to_manifest([old], [old.model_copy(update={"sha256": "1" * 64})])


def test_the_fund_graph_refuses_the_company_database() -> None:
    """Companies and groups are in both graphs, so the other kinds must tell them apart."""

    class CompanyDatabase:
        def run(self, query: str, known: list[str]) -> Any:
            kinds = common.COMPANIES.links if "-[r]->" in query else common.COMPANIES.nodes
            odd = sum(kind not in known for kind in kinds)
            return type("Result", (), {"single": lambda self: {"n": odd}})()

    with pytest.raises(common.GraphError, match="not in the source"):
        common.read_graph(CompanyDatabase(), common.FUNDS)


def test_two_schemes_cannot_share_a_plan(source: Path) -> None:
    apply(source, FIRST, plan(1, "Alpha Small"), plan(2, "Alpha Tiny"))
    links = common.read_rows("scheme_plan_links", source)
    extra = links[0].model_copy(update={"scheme_id": "MF-2"})
    common.write_rows("scheme_plan_links", [*links, extra], source)
    with pytest.raises(common.GraphError, match="overlapping HAS_PLAN"):
        read(source)

"""The company graph scripts and the MAX_GROUP check, without a running Neo4j.

``FakeNeo4j`` carries out the writes the scripts ask for, but it does not run Cypher. The real
check of the queries is rebuild.py and verify.py against an actual instance.
"""

from __future__ import annotations

import csv
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from conftest import AS_OF, BuildEngine, Engine, LiveDesk, make_request

from finlab_quant.config import Settings
from finlab_quant.render import slack_message
from finlab_quant.schemas import RiskCheck

REPO = Path(__file__).parents[1]
sys.path.insert(0, str(REPO / "Neo4J" / "scripts"))
sys.path.insert(0, str(REPO / "Neo4J" / "equity" / "scripts"))

import backup  # noqa: E402
import common  # noqa: E402
import export  # noqa: E402
import load  # noqa: E402
import rebuild  # noqa: E402
import refresh  # noqa: E402

DAY = AS_OF.date().isoformat()


class Result(list[Any]):
    def single(self) -> Any:
        return self[0]

    def consume(self) -> None: ...


class FakeNeo4j:
    def __init__(self) -> None:
        self.items: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
        self.writes = 0

    def execute_write(self, work: Any, *args: Any) -> None:
        work(self, *args)

    def run(self, query: str, **params: Any) -> Result:
        if query.startswith("UNWIND"):
            kind = re.search(r"MERGE \(n:`(\w+)`|-\[r:(\w+)", query)
            assert kind
            stored = self.items.setdefault(kind[1] or kind[2], {})
            for row in params["rows"]:
                props = {k: v for k, v in row["props"].items() if v is not None}
                stored[tuple(row["key"])] = props
                self.writes += 1
        elif "count(" in query:
            nodes = sum(len(self.items.get(kind, {})) for kind in common.NODES)
            return Result([{"n": 0 if "$known" in query else nodes}])
        elif found := re.match(r"MATCH \(n:`(\w+)`\)", query):
            node = common.NODES[found[1]]
            rows = self.items.get(found[1], {}).items()
            return Result([{"p": {node.key: key[0], **props}} for key, props in rows])
        elif found := re.match(r"MATCH \(a\)-\[r:(\w+)\]", query):
            link = common.LINKS[found[1]]
            return Result(
                {"la": link.start, "lb": link.end, "a": a, "b": b, "p": {link.key: at, **props}}
                for (a, b, at), props in self.items.get(found[1], {}).items()
            )
        return Result()


def write(folder: Path, name: str, *rows: dict[str, Any]) -> None:
    model = common.FILES[name]
    common.write_rows(name, [model.model_validate(row) for row in rows], folder)


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two listed companies, one unlisted parent, one reviewed group link."""
    folder = tmp_path / "source"
    tcs, tech = "INE467B01029", "INE142M01025"
    write(
        folder,
        "companies",
        {"company_id": "PARENT", "name": "Parent", "listed": False},
        {"company_id": tcs, "name": "TCS", "symbol": "TCS", "isin": tcs, "listed": True},
        {"company_id": tech, "name": "Tech", "symbol": "TATATECH", "isin": tech, "listed": True},
    )
    write(folder, "isins", *({"company_id": c, "isin": c, "first_seen": DAY} for c in (tcs, tech)))
    write(folder, "sectors", {"name": "IT", "app_sector": "NIFTY_IT"})
    write(folder, "groups", {"name": "Tata"})
    fifty = {"name": "Nifty 50", "category": "Broad based", "file": "x.csv", "companies": 50}
    write(folder, "indices", fifty, {"name": "No list", "category": "Strategy"})
    period = {"company_id": tcs, "from": DAY, "source": "file.csv"}
    write(folder, "in_sector", {**period, "sector": "IT"})
    write(folder, "caps", {**period, "cap": "Large"})
    write(folder, "index_members", {**period, "index": "Nifty 50"})
    write(folder, "group_members", {**period, "group": "Tata", "reviewed": "yes"})
    write(folder, "ownership")
    # read_source() binds its default folder when defined, so point the callers at this one.
    monkeypatch.setattr(load, "read_source", lambda graph: common.read_source(folder, graph))
    monkeypatch.setattr(rebuild, "read_source", lambda graph: common.read_source(folder, graph))
    return folder


# --------------------------------------------------------------------------- the graph


def test_the_committed_source_files_are_valid() -> None:
    snap = common.read_source()
    assert snap.counts()["Company"] > 2_600
    assert {p["category"] for p in snap.items["Index"].values()} == set(common.Category.__args__)
    assert set(refresh.INDEX_FILES) == {name for (name,) in snap.items["Index"]}
    current = [key[1] for key, props in snap.items["MEMBER_OF"].items() if "to" not in props]
    for name, (_, expected) in refresh.INDEX_FILES.items():
        assert abs(current.count(name) - expected) <= max(2, expected // 10), name


def test_loading_twice_changes_nothing(source: Path) -> None:
    neo4j = FakeNeo4j()
    assert load.load(neo4j) > 0
    before = neo4j.writes
    assert load.load(neo4j) == 0
    assert neo4j.writes == before


def test_verify_reports_what_exists_only_in_neo4j(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    neo4j = FakeNeo4j()
    load.load(neo4j)
    neo4j.items["Company"][("GHOST",)] = {"name": "Ghost", "listed": False}
    graph = common.read_graph(neo4j)
    assert common.report(common.read_source(source), graph) is False
    assert "Company GHOST" in capsys.readouterr().out
    load.load(neo4j)
    assert ("GHOST",) in neo4j.items["Company"], "loading must never delete"


def test_rebuild_fills_an_empty_instance_and_refuses_any_other(source: Path) -> None:
    neo4j = FakeNeo4j()
    assert rebuild.rebuild(neo4j) is True
    with pytest.raises(common.GraphError, match="already contains"):
        rebuild.rebuild(neo4j)


def test_a_company_can_have_two_owners(source: Path) -> None:
    tech, filed = "INE142M01025", {"as_of": DAY, "source": "filing", "reviewed": "yes"}
    write(
        source,
        "ownership",
        {"owner_id": "PARENT", "owned_id": tech, "percent": 53.0, **filed},
        {"owner_id": "INE467B01029", "owned_id": tech, "percent": 2.0, **filed},
    )
    neo4j = FakeNeo4j()
    assert rebuild.rebuild(neo4j) is True
    assert sorted(p["percent"] for p in neo4j.items["OWNS"].values()) == [2.0, 53.0]


def test_unreviewed_rows_are_not_loaded_and_reviewed_ones_must_be_complete(source: Path) -> None:
    draft = {"owner_id": "PARENT", "owned_id": "INE142M01025", "reviewed": "no"}
    write(source, "ownership", draft)
    assert common.read_source(source).items["OWNS"] == {}
    text = (source / "ownership.csv").read_text().replace(",no,", ",yes,")
    (source / "ownership.csv").write_text(text)
    with pytest.raises(common.GraphError, match="needs percent, as_of and source"):
        common.read_source(source)


def test_overlapping_periods_and_unknown_companies_are_refused(source: Path) -> None:
    row = {"company_id": "INE467B01029", "from": DAY, "source": "x"}
    write(source, "caps", {**row, "cap": "Large"}, {**row, "cap": "Mid"})
    with pytest.raises(common.GraphError, match="overlapping"):
        common.read_source(source)
    write(source, "caps", {**row, "company_id": "NOBODY", "cap": "Large"})
    with pytest.raises(common.GraphError, match="unknown Company"):
        common.read_source(source)


# --------------------------------------------------------------------------- index reviews


def listing(symbol: str, isin: str, industry: str = "Power") -> dict[str, str]:
    values = (f"{symbol} Ltd.", industry, symbol, "EQ", isin)
    return dict(zip(refresh.HEADER, values, strict=True))


def nse_files(**lists: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    names = [*refresh.INDEX_FILES.values(), *refresh.CAP_FILES.values()]
    names += refresh.GROUP_FILES.values()
    return {name: lists.get(name.removesuffix(".csv"), []) for name, _ in names}


def apply(folder: Path, files: dict[str, list[dict[str, str]]], today: str) -> None:
    for name, rows in refresh.refresh(files, folder, today).items():
        common.write_rows(name, rows, folder)
    if not (folder / "ownership.csv").exists():
        common.write_rows("ownership", [], folder)


def test_a_stock_leaving_and_rejoining_an_index_keeps_both_periods(tmp_path: Path) -> None:
    a, b = listing("AAA", "INE000A01011"), listing("BBB", "INE000B01019")
    both, only_b = nse_files(ind_nifty50list=[a, b]), nse_files(ind_nifty50list=[b])
    apply(tmp_path, both, "2026-01-01")
    apply(tmp_path, only_b, "2026-04-01")
    apply(tmp_path, both, "2026-10-01")
    rows = common.read_rows("index_members", tmp_path)
    spans = [(r.start, r.end) for r in rows if r.company_id == "INE000A01011"]
    assert spans == [("2026-01-01", "2026-04-01"), ("2026-10-01", None)]
    neo4j = FakeNeo4j()
    common.write_graph(
        neo4j, common.compare(common.read_source(tmp_path), common.Snapshot()).missing
    )
    assert len(neo4j.items["MEMBER_OF"]) == 3


def test_a_refresh_keeps_groups_that_were_added_by_hand(tmp_path: Path) -> None:
    files = nse_files(
        ind_nifty50list=[listing("AAA", "INE000A01011")],
        ind_nifty_tatalist=[listing("BBB", "INE000B01019")],
    )
    apply(tmp_path, files, "2026-01-01")
    by_hand = {"company_id": "INE000A01011", "group": "Adani", "from": DAY, "source": "x"}
    row = common.PartOfRow.model_validate({**by_hand, "reviewed": "yes", "note": "AAA Ltd."})
    members = common.read_rows("group_members", tmp_path)
    common.write_rows("group_members", [*members, row], tmp_path)
    common.write_rows("groups", [common.GroupRow(name=n) for n in ("Adani", "Tata")], tmp_path)
    files["ind_nifty_tatalist.csv"] = []  # leaving NSE's Tata list still ends a Tata row
    apply(tmp_path, files, "2026-04-01")
    after = {r.group: r for r in common.read_rows("group_members", tmp_path)}
    assert after["Adani"] == row
    assert after["Tata"].end == "2026-04-01"
    assert [g.name for g in common.read_rows("groups", tmp_path)] == ["Adani", "Tata"]


def test_an_isin_change_does_not_create_a_second_company(tmp_path: Path) -> None:
    apply(tmp_path, nse_files(ind_nifty50list=[listing("AAA", "INE000A01011")]), "2026-01-01")
    apply(tmp_path, nse_files(ind_nifty50list=[listing("AAA", "INE000A01029")]), "2026-04-01")
    (company,) = common.read_rows("companies", tmp_path)
    assert (company.company_id, company.isin) == ("INE000A01011", "INE000A01029")
    assert len(common.read_rows("isins", tmp_path)) == 2
    assert len(common.read_rows("index_members", tmp_path)) == 1


def test_the_newest_file_decides_name_and_industry(tmp_path: Path) -> None:
    old = {**listing("OLD", "INE000A01011", "Power"), "Company Name": "Old Ltd."}
    new = listing("NEW", "INE000A01011", "Services")
    files = nse_files(ind_nifty50list=[old], ind_nifty100list=[new])  # fetch() puts oldest first
    apply(tmp_path, files, "2026-01-01")
    (company,) = common.read_rows("companies", tmp_path)
    assert (company.symbol, company.name) == ("NEW", "NEW Ltd.")
    assert [r.sector for r in common.read_rows("in_sector", tmp_path)] == ["Services"]


def test_a_sector_waiting_for_review_is_not_loaded(source: Path) -> None:
    (row,) = common.read_rows("in_sector", source)
    assert row.reviewed == "yes"
    common.write_rows("in_sector", [row.model_copy(update={"reviewed": "no"})], source)
    assert "IN_SECTOR" not in {k for k, n in common.read_source(source).counts().items() if n}


def test_a_refresh_keeps_a_waiting_sector_until_nse_names_one(tmp_path: Path) -> None:
    equities = [listing("BBB", "INE000B01019")]
    files = nse_files(ind_nifty50list=[listing("AAA", "INE000A01011")])
    for name, rows in refresh.refresh(files, tmp_path, "2026-01-01", equities).items():
        common.write_rows(name, rows, tmp_path)
    draft = common.InSectorRow.model_validate(
        {
            "company_id": "INE000B01019",
            "sector": "Services",
            "from": "2026-01-02",
            "source": "own classification: https://example.com",
            "reviewed": "no",
        }
    )
    common.write_rows("in_sector", [*common.read_rows("in_sector", tmp_path), draft], tmp_path)
    apply(tmp_path, files, "2026-02-01")
    assert draft in common.read_rows("in_sector", tmp_path)

    both = [listing("AAA", "INE000A01011"), listing("BBB", "INE000B01019", "Services")]
    apply(tmp_path, nse_files(ind_nifty50list=both), "2026-04-01")
    (row,) = [r for r in common.read_rows("in_sector", tmp_path) if r.company_id == "INE000B01019"]
    assert (row.sector, row.start, row.reviewed) == ("Services", "2026-04-01", "yes")


def test_companies_outside_every_index_are_added_without_a_sector(tmp_path: Path) -> None:
    files = nse_files(ind_nifty50list=[listing("AAA", "INE000A01011")])
    # AAA's new ISIN is in NSE's company list before it is in the index files.
    equities = [listing("AAA", "INE000A01029"), listing("BBB", "INE000B01019")]
    result = refresh.refresh(files, tmp_path, "2026-01-01", equities)
    assert [(c.symbol, c.isin) for c in result["companies"]] == [
        ("AAA", "INE000A01011"),
        ("BBB", "INE000B01019"),
    ]
    assert [r.company_id for r in result["in_sector"]] == ["INE000A01011"]
    assert {r.company_id: r.cap for r in result["caps"]}["INE000B01019"] == "Unclassified"


def test_a_download_that_is_not_the_list_names_the_file_to_save(tmp_path: Path) -> None:
    for name, _ in {**refresh.INDEX_FILES, **refresh.CAP_FILES, **refresh.GROUP_FILES}.values():
        (tmp_path / name).write_text("<html>not found</html>")
    with pytest.raises(common.GraphError, match=r"Save https://.*ind_nifty50list\.csv by hand"):
        refresh.fetch(tmp_path)


def test_placeholder_rows_are_skipped_and_industry_spellings_merged() -> None:
    rows = [listing("AAA", "INE000A01011"), listing("DUMMYX", "DUM510W01014")]
    text = "\n".join([",".join(refresh.HEADER), *(",".join(row.values()) for row in rows)])
    assert len(refresh.parse("x.csv", text.encode(), 2)) == 1
    files = {
        "a": [listing("AAA", "INE000A01011", "Oil Gas & Fuels")],
        "b": [listing("AAA", "INE000A01011", "Oil, Gas & Fuels")],
    }
    refresh.unify_industries(files)
    assert files["a"][0]["Industry"] == "Oil, Gas & Fuels"


# --------------------------------------------------------------------------- export and backup


def test_the_risk_table_lists_only_current_group_members(source: Path, tmp_path: Path) -> None:
    neo4j = FakeNeo4j()
    load.load(neo4j)
    graph = common.read_graph(neo4j)
    export.export(graph, tmp_path / "out", DAY)
    table = list(csv.DictReader((tmp_path / "out" / export.RISK_TABLE).open()))
    assert table == [{"symbol": "TCS", "group": "Tata", "since": DAY, "exported_on": DAY}]
    for props in graph.items["PART_OF"].values():
        props["to"] = DAY
    export.export(graph, tmp_path / "out", DAY)
    assert list(csv.DictReader((tmp_path / "out" / export.RISK_TABLE).open())) == []


def test_the_backup_folder_must_be_outside_the_repository(tmp_path: Path) -> None:
    assert backup.backup_root(tmp_path) == tmp_path.resolve()
    for bad in (None, REPO, REPO / "Neo4J" / "backups"):
        with pytest.raises(common.GraphError):
            backup.backup_root(bad)


def test_neo4j_switched_off_gives_a_plain_message(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("neo4j")
    monkeypatch.setenv("NEO4J_URI", "bolt://127.0.0.1:9")
    monkeypatch.setenv("NEO4J_PASSWORD", "not-a-real-password")
    with (
        pytest.raises(common.GraphError, match="Is the instance started") as caught,
        common.connect(),
    ):
        pass
    assert "not-a-real-password" not in str(caught.value)


# --------------------------------------------------------------------------- MAX_GROUP


@pytest.fixture
def table(tmp_path: Path) -> Path:
    path = tmp_path / "groups.csv"
    rows = "".join(f"{s},Tata,2026-01-01,2026-12-01\n" for s in ("TCS", "TITAN", "INFY"))
    path.write_text("symbol,group,since,exported_on\n" + rows)
    return path


def group_check(engine: Engine, ticker: str = "NSE:TCS", **exposure: float) -> RiskCheck:
    request = make_request(ticker=ticker, quantity=100)  # INR 10,100 of capital
    held = {f"NSE:{symbol}": value for symbol, value in exposure.items()}
    return engine.risk._check_group(request.bounds, ticker, held, AS_OF)


def test_max_group_adds_up_the_whole_group(build: BuildEngine, table: Path) -> None:
    engine = build(group_table=table)  # the limit is 20% of INR 1,000,000
    assert group_check(engine, TITAN=189_900.0).passed is True
    blocked = group_check(engine, TITAN=189_901.0)
    assert blocked.passed is False
    assert "Tata" in blocked.detail


def test_an_unknown_group_is_a_visible_warning(build: BuildEngine, table: Path) -> None:
    engine = build(group_table=table)
    for check in (
        group_check(engine, "NSE:SBIN", TITAN=500_000.0),
        group_check(engine, SBIN=500_000.0),
        group_check(build(group_table=table.with_name("missing.csv"))),
    ):
        assert (check.passed, check.warning) == (True, True)
        assert "group unknown" in check.detail


def test_a_damaged_table_blocks_the_trade(build: BuildEngine, table: Path) -> None:
    table.write_text("symbol,group\nTCS,Tata\n")
    assert group_check(build(group_table=table)).passed is False


def test_membership_does_not_apply_before_it_was_first_seen(
    build: BuildEngine, table: Path
) -> None:
    table.write_text("symbol,group,since,exported_on\nTCS,Tata,2027-01-01,2027-01-01\n")
    assert group_check(build(group_table=table)).warning is True


async def test_an_approved_trade_uses_up_the_group_limit(build: BuildEngine, table: Path) -> None:
    """Two trades, each fine alone, are checked again just before the second order."""
    engine = build(group_table=table, max_group_exposure_pct=10.0)
    other = make_request(ticker="NSE:TITAN", quantity=950)  # INR 95,950
    await engine.gateway.submit(other)
    assert engine.gateway.committed("BACKTEST", AS_OF.date()) == {}, "not approved yet"
    engine.gateway.record(engine.sign(other.proposal))
    assert engine.gateway.committed("BACKTEST", AS_OF.date()) == {"NSE:TITAN": 95_950.0}
    assert engine.gateway.committed("PAPER", AS_OF.date()) == {}
    assert engine.gateway.committed("BACKTEST", date(2026, 12, 29)) == {}
    (proposal,) = await engine.supervisor.run_cycle(["NSE:INFY"])
    assert proposal.risk_checks_passed is False
    checks = next(
        line for line in engine.audit.path.read_text().splitlines() if "RISK_CHECKS" in line
    )
    failed = [c["name"] for c in json.loads(checks)["payload"]["checks"] if not c["passed"]]
    assert failed == ["MAX_GROUP"]


async def test_manual_positions_at_the_broker_count_too(
    live: LiveDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    def row(symbol: str, quantity: int) -> dict[str, Any]:
        price = {"last_price": 100.0, "m2m": 0.0}
        return {"exchange": "NSE", "tradingsymbol": symbol, "quantity": quantity, **price}

    net = [row("TCS", 5), row("TCS", 5), row("TITAN", -3), row("INFY", 0)]
    monkeypatch.setattr(live.kite, "positions", lambda: {"net": net, "day": []})
    assert await live.adapter.open_positions() == {"NSE:TCS": 1_000.0, "NSE:TITAN": 300.0}


def test_warnings_reach_the_approver_in_slack() -> None:
    request = make_request()
    check = RiskCheck(name="MAX_GROUP", passed=True, detail="group unknown", warning=True)
    report = request.risk_report.model_copy(update={"checks": (check,)})
    message = str(slack_message(request.model_copy(update={"risk_report": report})))
    assert "WARNING MAX_GROUP: group unknown" in message


def test_the_risk_check_reads_the_file_that_export_writes() -> None:
    default = Settings.model_fields["group_table"].default
    assert REPO / default == common.COMPANIES.folder / "exports" / export.RISK_TABLE


def test_the_graph_folder_is_not_a_python_package() -> None:
    assert not list((REPO / "Neo4J").rglob("__init__.py"))

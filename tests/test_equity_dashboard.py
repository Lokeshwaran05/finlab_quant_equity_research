"""The equity dashboard: what it reads, and who can reach it. No Neo4j needed."""

import json
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).parents[1]
sys.path.insert(0, str(REPO / "Neo4J" / "scripts"))
sys.path.insert(0, str(REPO / "Neo4J" / "equity" / "scripts"))

import common  # noqa: E402
import dashboard  # noqa: E402

LOCAL = "http://127.0.0.1:8050"


class FakeSession:
    def __init__(self) -> None:
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def run(self, query: str, **params: Any) -> list[dict[str, Any]]:
        self.queries.append((query, params))
        if query == dashboard.INDICES_QUERY:
            return [
                {"name": "Nifty 100", "category": "Broad based"},
                {"name": "Nifty 50", "category": "Broad based"},
            ]
        return [{"id": "INE1", "name": "One Ltd.", "indices": ["Nifty 50", "Nifty 100"]}]


def client(session: FakeSession | None = None, problem: str = "") -> TestClient:
    @contextmanager
    def open_graph() -> Iterator[Any]:
        if problem:
            raise common.GraphError(problem)
        yield session or FakeSession()

    return TestClient(dashboard.create_app(open_graph), base_url=LOCAL)


def test_indices_are_sent_as_their_place_in_the_list() -> None:
    data = client().get("/api/graph").json()
    assert data["companies"][0]["indices"] == [0, 1]
    assert [index["name"] for index in data["indices"]] == ["Nifty 100", "Nifty 50"]


def test_today_is_a_date_because_neo4j_never_matches_text_with_a_date() -> None:
    session = FakeSession()
    dashboard.read_dashboard(session, datetime(2026, 12, 30, tzinfo=UTC))
    assert session.queries[0][1] == {"today": date(2026, 12, 30)}


def test_ended_links_are_left_out_and_nothing_is_written() -> None:
    query = dashboard.COMPANIES_QUERY
    assert query.count(dashboard.CURRENT) == 4  # sector, cap, group and index
    for word in ("CREATE", "MERGE", "SET ", "DELETE", "REMOVE"):
        assert word not in query + dashboard.INDICES_QUERY


def test_a_neo4j_problem_reaches_the_page() -> None:
    reply = client(problem="Is the instance started?").get("/api/graph")
    assert reply.status_code == 503
    assert reply.json() == {"error": "Is the instance started?"}


@pytest.mark.parametrize("path", ["/", "/app.js", "/style.css"])
def test_the_page_is_served_and_may_load_only_its_own_files(path: str) -> None:
    reply = client().get(path)
    assert reply.status_code == 200
    assert reply.headers["content-security-policy"].startswith("default-src 'self'")


def test_other_host_names_are_refused() -> None:
    assert client().get("/api/graph", headers={"host": "evil.example"}).status_code == 400


def test_the_neo4j_desktop_dashboard_only_reads_the_company_database() -> None:
    board = json.loads((dashboard.PAGE / "dashboard.json").read_text("utf-8"))
    known = {param["key"] for param in board["params"]} | {"input"}
    for card in (card for page in board["pages"] for card in page["widgets"]):
        settings = card["settings"]
        query = settings.get("query") or settings["customQuery"]
        assert settings["databaseName"] == "indiamarket"
        assert not re.search(r"\b(CREATE|MERGE|SET|DELETE|REMOVE)\b", query)
        assert set(re.findall(r"\$(\w+)", query)) <= known, card["title"]

"""The saved queries name their database, and sample.cypher lists everything in the graph."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "Neo4J" / "scripts"))

import common

DATABASES = {"companies": "indiamarket", "funds": "indiamutualfunds"}
GRAPHS = list(common.GRAPHS.values())


def statements(path: Path) -> list[str]:
    lines = [re.sub(r"(^|\s)//.*$", "", line) for line in path.read_text("utf-8").splitlines()]
    return [part.strip() for part in "\n".join(lines).split(";") if part.strip()]


@pytest.mark.parametrize("graph", GRAPHS, ids=lambda graph: graph.name)
def test_every_query_names_its_database(graph: common.Graph) -> None:
    for path in (graph.folder / "queries").glob("*.cypher"):
        for query in statements(path):
            assert query.startswith(f"USE {DATABASES[graph.name]}\n"), f"{path.name}: {query}"
            assert query.count("\nRETURN") + query.count(") RETURN") >= 1, f"{path.name}: {query}"


@pytest.mark.parametrize("graph", GRAPHS, ids=lambda graph: graph.name)
def test_sample_file_lists_every_node_and_link_with_all_columns(graph: common.Graph) -> None:
    queries = statements(graph.folder / "queries" / "sample.cypher")
    wanted = {kind: (rf"MATCH \((\w):{kind}\)\nRETURN", common.NODES[kind]) for kind in graph.nodes}
    for kind in graph.links:
        link = common.LINKS[kind]
        pattern = rf"MATCH \(\w:{link.start}\)-\[(\w):{kind}\]->\(\w:{link.end}\)\nRETURN"
        wanted[kind] = (pattern, link)
    for kind, (pattern, spec) in wanted.items():
        found = [(query, match[1]) for query in queries if (match := re.search(pattern, query))]
        complete = [
            query
            for query, name in found
            if all(re.search(rf"\b{name}\.{column}\b", query) for column in (spec.key, *spec.props))
            and "LIMIT" not in query
        ]
        assert complete, f"{graph.name}: no query lists every {kind} with all its columns"

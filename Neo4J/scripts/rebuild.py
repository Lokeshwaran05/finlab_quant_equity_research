"""One command: empty databases -> schema -> load -> verify. Refuses if there is any data."""

from common import (
    COMPANIES,
    Graph,
    GraphError,
    chosen_graphs,
    cli,
    connect,
    read_graph,
    read_source,
    report,
    settings,
)
from load import load


def refuse_unless_empty(session: object, graph: Graph) -> None:
    nodes = session.run("MATCH (n) RETURN count(n) AS n").single()["n"]  # type: ignore[attr-defined]
    if nodes:
        raise GraphError(
            f"the {graph.name} database already contains {nodes} nodes. rebuild.py only fills an "
            "empty one; use load.py to update an existing graph."
        )


def rebuild(session: object, graph: Graph = COMPANIES) -> bool:
    refuse_unless_empty(session, graph)
    load(session, graph)
    return report(read_source(graph=graph), read_graph(session, graph))


def main() -> int:
    graphs = chosen_graphs(__doc__)
    for graph in graphs:  # find every problem before writing anything
        read_source(graph=graph)
        with connect(graph) as session:
            refuse_unless_empty(session, graph)
    print(f"Rebuilding into {settings().neo4j_uri}")
    same = []
    for graph in graphs:
        with connect(graph) as session:
            same.append(rebuild(session, graph))
    return 0 if all(same) else 1


if __name__ == "__main__":
    cli(main)

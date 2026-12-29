"""Source CSVs -> Neo4j. Writes only what differs, so loading twice changes nothing."""

from common import (
    COMPANIES,
    Graph,
    apply_schema,
    chosen_graphs,
    cli,
    compare,
    connect,
    read_graph,
    read_source,
    write_graph,
)


def load(session: object, graph: Graph = COMPANIES) -> int:
    source = read_source(graph=graph)
    before = read_graph(session, graph)  # refuses a database that holds another graph
    apply_schema(session, graph)
    difference = compare(source, before)
    changes = difference.missing + difference.changed
    if changes:
        session.execute_write(write_graph, changes)  # type: ignore[attr-defined]
    print(f"{graph.name}: wrote {len(changes)} nodes and links.")
    if difference.only_in_graph:
        print(
            f"{len(difference.only_in_graph)} exist only in Neo4j and were left alone. "
            "Run verify.py to list them."
        )
    return len(changes)


def main() -> int:
    for graph in chosen_graphs(__doc__):
        with connect(graph) as session:
            load(session, graph)
    return 0


if __name__ == "__main__":
    cli(main)

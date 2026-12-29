"""Compares Neo4j with the source CSVs. Ends with an error if anything differs."""

from typing import Any

from common import chosen_graphs, cli, connect, read_graph, read_source, report, settings


def main() -> int:
    same = []
    for number, graph in enumerate(chosen_graphs(__doc__)):
        source = read_source(graph=graph)
        with connect(graph) as session:
            if number == 0:
                show_version(session)
            same.append(report(source, read_graph(session, graph)))
    return 0 if all(same) else 1


def show_version(session: Any) -> None:
    info = session.run(
        "CALL dbms.components() YIELD name, versions, edition "
        "RETURN name, versions[0] AS version, edition LIMIT 1"
    ).single()
    print(f"{info['name']} {info['version']} ({info['edition']}) at {settings().neo4j_uri}\n")


if __name__ == "__main__":
    cli(main)

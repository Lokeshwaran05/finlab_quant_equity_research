"""One command: empty instance -> schema -> load -> verify. Refuses if there is any data."""

from common import GraphError, cli, connect, read_graph, read_source, report, settings
from load import load


def rebuild(session: object) -> bool:
    nodes = session.run("MATCH (n) RETURN count(n) AS n").single()["n"]  # type: ignore[attr-defined]
    if nodes:
        raise GraphError(
            f"this instance already contains {nodes} nodes. rebuild.py only fills an empty one; "
            "use load.py to update an existing graph."
        )
    load(session)
    return report(read_source(), read_graph(session))


def main() -> int:
    read_source()  # find mistakes in the files before touching Neo4j
    print(f"Rebuilding into {settings().neo4j_uri}")
    with connect() as session:
        return 0 if rebuild(session) else 1


if __name__ == "__main__":
    cli(main)

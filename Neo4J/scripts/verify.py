"""Compares Neo4j with the source CSVs. Ends with an error if anything differs."""

from common import cli, connect, read_graph, read_source, report, settings


def main() -> int:
    source = read_source()
    with connect() as session:
        info = session.run(
            "CALL dbms.components() YIELD name, versions, edition "
            "RETURN name, versions[0] AS version, edition LIMIT 1"
        ).single()
        print(f"{info['name']} {info['version']} ({info['edition']}) at {settings().neo4j_uri}\n")
        return 0 if report(source, read_graph(session)) else 1


if __name__ == "__main__":
    cli(main)

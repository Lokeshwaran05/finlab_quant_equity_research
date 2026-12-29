"""Source CSVs -> Neo4j. Writes only what differs, so loading twice changes nothing."""

from common import apply_schema, cli, compare, connect, read_graph, read_source, write_graph


def load(session: object) -> int:
    source = read_source()
    apply_schema(session)
    difference = compare(source, read_graph(session))
    changes = difference.missing + difference.changed
    if changes:
        session.execute_write(write_graph, changes)  # type: ignore[attr-defined]
    print(f"Wrote {len(changes)} nodes and links.")
    if difference.only_in_graph:
        print(
            f"{len(difference.only_in_graph)} exist only in Neo4j and were left alone. "
            "Run verify.py to list them."
        )
    return len(changes)


def main() -> int:
    with connect() as session:
        load(session)
    return 0


if __name__ == "__main__":
    cli(main)

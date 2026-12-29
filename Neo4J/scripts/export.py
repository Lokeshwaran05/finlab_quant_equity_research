"""Neo4j -> dated CSVs, plus company_groups.csv, the only file the risk check reads."""

import csv
from datetime import date
from pathlib import Path

from common import (
    COMPANIES,
    LINKS,
    NODES,
    GraphError,
    Snapshot,
    chosen_graphs,
    cli,
    compare,
    connect,
    read_graph,
    read_source,
)

RISK_TABLE = "company_groups.csv"


def write_csv(path: Path, header: list[str], rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
    temporary.replace(path)  # the risk check never sees a half-written table


def export(graph: Snapshot, folder: Path, today: str) -> Path:
    for kind, items in graph.items.items():
        if kind in NODES:
            keys, props = [NODES[kind].key], NODES[kind].props
        else:
            keys, props = ["start", "end", LINKS[kind].key], LINKS[kind].props
        rows = [[*key, *(p.get(name, "") for name in props)] for key, p in sorted(items.items())]
        write_csv(folder / today / f"{kind}.csv", [*keys, *props], rows)
    if graph.graph is not COMPANIES:
        print(f"Exported {graph.graph.name} to {folder / today}.")
        return folder / today
    current = [
        [graph.items["Company"][(company,)]["symbol"], group, start, today]
        for (company, group, start), props in sorted(graph.items["PART_OF"].items())
        if start <= today < props.get("to", "9999-12-31")
        and "symbol" in graph.items["Company"][(company,)]
    ]
    write_csv(folder / RISK_TABLE, ["symbol", "group", "since", "exported_on"], sorted(current))
    print(f"Exported to {folder / today}. Risk table: {len(current)} company-group rows.")
    return folder / today


def main() -> int:
    snapshots = []
    for graph in chosen_graphs(__doc__):
        with connect(graph) as session:
            snapshots.append(read_graph(session, graph))
        if not compare(read_source(graph=graph), snapshots[-1]).same:
            raise GraphError("Neo4j differs from the source files. Run verify.py, then load.py.")
    for snapshot in snapshots:
        today = date.today().isoformat()  # noqa: DTZ011 - the user's own day
        export(snapshot, snapshot.graph.folder / "exports", today)
    return 0


if __name__ == "__main__":
    cli(main)

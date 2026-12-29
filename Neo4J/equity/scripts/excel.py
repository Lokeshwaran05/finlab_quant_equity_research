"""Source files + Neo4j -> NSE_index_list.xlsx, with a check of every index against the graph."""

import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from common import (
    EQUITY_DIR,
    Category,
    GraphError,
    Snapshot,
    cli,
    compare,
    connect,
    read_graph,
    read_rows,
    read_source,
)

WORKBOOK = EQUITY_DIR / "NSE_index_list.xlsx"
Table = list[list[object]]


def members(snap: Snapshot) -> dict[str, set[str]]:
    found: dict[str, set[str]] = defaultdict(set)
    for (company, index, _), props in snap.items["MEMBER_OF"].items():
        if "to" not in props:
            found[index].add(company)
    return found


def tables(source: Snapshot, graph: Snapshot) -> dict[str, Table]:
    listed, loaded = members(source), members(graph)
    names = {key[0]: props for key, props in source.items["Company"].items()}
    sector = {k[0]: k[1] for k, p in source.items["IN_SECTOR"].items() if "to" not in p}
    cap = {k[0]: k[1] for k, p in source.items["HAS_CAP"].items() if "to" not in p}

    indices: Table = [
        ["Category", "Index", "In source", "In Neo4j", "Status", "Verification", "File", "Note"]
    ]
    listing: Table = [["Category", "Index", "Symbol", "Company", "ISIN", "Sector", "Size"]]
    total, done, matched = Counter[str](), Counter[str](), Counter[str]()
    links, unique = Counter[str](), defaultdict[str, set[str]](set)
    of: dict[str, list[str]] = defaultdict(list)
    for row in read_rows("indices"):
        total[row.category] += 1
        if not row.file:
            indices.append(
                [row.category, row.name, "", "", "No usable list", "Not applicable", "", row.note]
            )
            continue
        a, b = listed[row.name], loaded[row.name]
        same = bool(a) and a == b
        done[row.category] += bool(b)
        matched[row.category] += same
        links[row.category] += len(b)
        unique[row.category] |= b
        indices.append(
            [
                row.category,
                row.name,
                len(a),
                len(b),
                "Loaded" if b else "Missing",
                "Match" if same else "MISMATCH",
                row.file,
                row.note,
            ]
        )
        for company in sorted(a, key=lambda c: names[c]["symbol"]):
            of[company].append(row.name)
            who = names[company]
            listing.append(
                [
                    row.category,
                    row.name,
                    who["symbol"],
                    who["name"],
                    who["isin"],
                    sector.get(company, ""),
                    cap.get(company, ""),
                ]
            )
    summary: Table = [
        [
            "Category",
            "Indices on NSE's site",
            "With a company list",
            "Loaded",
            "Verified",
            "No usable list",
            "Different companies",
            "Index links",
        ]
    ]
    for name in Category.__args__:  # type: ignore[attr-defined]
        with_list = sum(r.category == name and bool(r.file) for r in read_rows("indices"))
        summary.append(
            [
                name,
                total[name],
                with_list,
                done[name],
                matched[name],
                total[name] - with_list,
                len(unique[name]),
                links[name],
            ]
        )
    companies: Table = [
        ["Symbol", "Company", "ISIN", "Listed", "Sector", "Size", "Number of indices", "Indices"]
    ]
    for company, who in sorted(names.items(), key=lambda item: item[1].get("symbol", "~")):
        companies.append(
            [
                who.get("symbol", ""),
                who["name"],
                who.get("isin", ""),
                who["listed"],
                sector.get(company, "Unknown"),
                cap.get(company, ""),
                len(of[company]),
                ", ".join(of[company]),
            ]
        )
    return {
        "Summary": summary,
        "Indices": indices,
        "Index members": listing,
        "Companies": companies,
    }


def main() -> int:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    source = read_source()
    with connect() as session:
        graph = read_graph(session)
    if not compare(source, graph).same:
        raise GraphError("Neo4j differs from the source files. Run verify.py, then load.py.")
    book = Workbook()
    book.remove(book.active)
    for title, rows in tables(source, graph).items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F3864")
        for number, column in enumerate(zip(*rows, strict=True), start=1):
            width = min(60, max(len(str(value or "")) for value in column) + 3)
            sheet.column_dimensions[get_column_letter(number)].width = width
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
    book.save(WORKBOOK)
    print(f"Wrote {WORKBOOK}")
    return 0


if __name__ == "__main__":
    cli(main)

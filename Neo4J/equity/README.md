# Equity (Phase 0B)

Everything about the company graph is in this folder: `source/` (the master copy), `schema/`, `queries/`,
`exports/`, `dashboard/`, `NSE_index_list.xlsx` and its three own scripts. The shared scripts in `Neo4J/scripts/` load,
verify, export, rebuild and back up both graphs. [Neo4J/README.md](../README.md) explains the setup.

## Commands

| Command | What it does |
|---|---|
| `uv run --extra graph python Neo4J/equity/scripts/refresh.py` | Downloads NSE's lists and shows what changed. Add `--apply` to update `source/` |
| `uv run --extra graph python Neo4J/scripts/load.py --graph companies` | Writes what changed in `source/` to Neo4j |
| `uv run --extra graph python Neo4J/scripts/verify.py --graph companies` | Compares `source/` with Neo4j |
| `uv run --extra graph python Neo4J/scripts/export.py --graph companies` | Writes dated CSVs and `exports/company_groups.csv`, the table the risk check reads |
| `uv run --extra graph python Neo4J/equity/scripts/dashboard.py` | Opens the dashboard at http://127.0.0.1:8050. Ctrl+C stops it. `--port` picks another port |
| `uv run --extra graph python Neo4J/equity/scripts/excel.py` | Checks every index against Neo4j and writes `NSE_index_list.xlsx` |

Each saved query names its own database, so it works whichever one is selected. Copy one query at a time.
Start with `queries/sample.cypher`: it lists everything in the graph with all columns, then answers questions.

**Changing something:** edit the CSV, run `load.py`, `verify.py`, `export.py` and `excel.py`, then commit
the CSV and the workbook.

**After an NSE index review:** run `refresh.py`, read the changes, run it again with `--apply`, then
`load.py`, `verify.py`, `export.py` and `excel.py`. If a download fails, it names the files to save by hand.

## Dashboard in Neo4j Desktop

[dashboard/dashboard.json](dashboard/dashboard.json) is a dashboard for Neo4j Desktop 2, with five pages:
Overview, One index, Find companies, One company and Overlap. All but Overview have filters.

To open it: **Dashboards** in the left sidebar, connect to the local instance, **Import**, and choose the
file. Its cards read `indiamarket` by name; a different database name must be changed in the file.
Desktop keeps its own copy. After changing the dashboard there, use **Export file** and save it over this one.

## Dashboard as a web page

A local page that reads the graph and never changes it. Start Neo4j, run `dashboard.py` and open the address.

- **Companies:** search, filter by index, sector and size, and open a company to see all its indices.
- **Indices:** every loaded index, its number of companies and its largest sector.
- **Overlap:** the companies two indices share, and the indices most similar to the first.

Only this PC can open it, because it has no login. It shows no prices or index weights: the graph has none.

## The rules behind the data

```
(Company)-[:OWNS {percent, as_of, source}]->(Company)
(Company)-[:PART_OF {from, to, source}]->(Group)
(Company)-[:IN_SECTOR {from, to, source}]->(Sector)
(Company)-[:HAS_CAP {from, to, source}]->(Cap)
(Company)-[:MEMBER_OF {from, to, source}]->(Index)
```

- **`company_id` never changes.** It starts as the first ISIN seen. If NSE changes the ISIN, the new
  one is added to `isins.csv` and the company stays the same. Unlisted companies have an ID such as
  `UNLISTED-TATA-SONS`.
- **`from` is the day we first saw a fact**, not the day it became true. NSE's files list today's
  members without joining dates. Earlier days are unknown, not "no".
- **Links are never deleted.** When something ends, `to` is filled in: the first day it no longer
  applies. A company that rejoins an index gets a second link.
- **Each index comes from its own NSE file.** `source/indices.csv` lists NSE's broad-based,
  sectoral, thematic and strategy indices. One without a `file` is not loaded; its `note` says why
  (futures and leveraged indices have no companies, and two of NSE's lists date from 2022).
- **Links carry no weights.** Indices such as Nifty500 Multicap 50:25:25 have the same members as
  Nifty 500 and differ only in weights.
- **Some NSE files are out of date.** `refresh.py` warns when one is over 30 days old, and the `note`
  in `indices.csv` names them.
- **Companies in no index** come from NSE's main-board list, `src/finlab_quant/data/EQUITY_L.csv`.
  It has no industries, so they have no sector. SME-board companies are there only if they are in
  Nifty SME Emerge.
- **Cap:** Nifty 100 = Large, Midcap 150 = Mid, Smallcap 250 = Small, Microcap 250 = Micro, anything
  else = Unclassified.
- **Sectors use the industry names of the broad-based lists.** Some thematic files use other names;
  those are ignored.
- **NSE placeholders are skipped.** During a demerger NSE may list a "Dummy" company with an invented
  ISIN.
- **Group, ownership and sector rows load only when `reviewed` is `yes`.** Each needs a source and a
  date. Sectors from NSE's files are marked `yes`. A source starting with "own classification" is ours,
  not NSE's: it is added by hand as `no`, and set to `yes` once approved.
  Ownership percentages come from the company's shareholding filing. A `note` says where a row
  rests on a shareholding tracker instead.
- **NSE publishes a list only for the Tata group.** Every other group in `group_members.csv` was added
  by hand from the page in `source`. `refresh.py` keeps those rows and never ends them, so check
  them yourself.
- `sectors.csv` also shows which sector the trading app uses. It is a reference: the app does not
  read it.

## MAX_GROUP

Before every approval and again before every order, the risk check adds up the capital in one group:
this trade, other approved trades and the broker's open positions. Above `MAX_GROUP_EXPOSURE_PCT`
(20% of trading capital) the trade is blocked. It reads `exports/company_groups.csv` in this folder and never
Neo4j, so Neo4j can be switched off. Without a known group, the approver sees a warning.

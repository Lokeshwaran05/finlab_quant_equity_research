# Company and mutual fund graphs (Phases 0B and 0C)

Two graphs, each in its own Neo4j database. The company graph holds who owns whom, and the group,
sector, size and indices of each company. The [mutual fund graph](#mutual-funds) holds fund houses,
schemes, categories and plans. The files in `source/` are
the master copy. Neo4j is only a copy of them, so a broken or deleted Neo4j loses nothing: one
command rebuilds the whole graph from this repository. No AI model is involved.

## Set up, or restore on a new PC

Run every command in PowerShell from the repository folder.

1. Install [Git](https://git-scm.com/download/win), [uv](https://docs.astral.sh/uv/getting-started/installation/)
   and [Neo4j Desktop](https://neo4j.com/download/).
2. Get the code (skip this if you have it):

   ```bash
   git clone https://github.com/Lokeshwaran05/finlab_quant_equity_research.git
   ```

3. In Neo4j Desktop, create a local instance and start it. Leave it empty: no sample data. Under
   Databases, create two databases: `indiamarket` and `indiamutualfunds`.
4. Create the file `.secrets\master.env` in your Windows user folder. It holds the logins for all
   your local tools, outside any repository. (A `.env` in this repository also works, and wins if
   both set the same line; `.env.example` shows every setting.) Open the file in Notepad
   and fill in these lines. Put single quotes around the password. `NEO4J_DATABASE` is the name
   of the company database. The fund database is `indiamutualfunds` unless you add a line
   `NEO4J_FUND_DATABASE=` with another name.

   ```
   NEO4J_PASSWORD='the password you chose in Desktop'
   NEO4J_DATABASE=indiamarket
   BACKUP_DIR=D:\equity_backups
   ```

   `BACKUP_DIR` must be outside this repository. Never commit either file; git ignores `.env`.
5. Fill both graphs:

   ```bash
   uv run --extra graph python Neo4J/scripts/rebuild.py
   ```

Each graph ends with a table of counts and `OK: Neo4j matches the source files.` If it says a
database already contains data, it has changed nothing: use `load.py` below, or an empty database.

## Everyday commands

`load.py`, `verify.py`, `export.py` and `rebuild.py` work on both graphs. Add `--graph companies` or
`--graph funds` for one of them.

| Command | What it does |
|---|---|
| `uv run --extra graph python Neo4J/scripts/load.py` | Copies changes from `source/` into Neo4j. Running it twice changes nothing |
| `uv run --extra graph python Neo4J/scripts/verify.py` | Compares the two, and lists anything that exists only in Neo4j |
| `uv run --extra graph python Neo4J/scripts/export.py` | Writes dated CSVs and `exports/company_groups.csv`, the table the risk check reads |
| `uv run --extra graph python Neo4J/scripts/excel.py` | Checks every index against Neo4j and writes `NSE_index_list.xlsx` |
| `uv run --extra graph python Neo4J/scripts/backup.py` | Exports, verifies and copies everything, `raw/` included, to `BACKUP_DIR` |
| `uv run --extra graph python Neo4J/scripts/refresh.py` | Downloads NSE's lists and shows what changed. Add `--apply` to update `source/` |
| `uv run --extra graph python Neo4J/scripts/refresh_funds.py --raw 2026-12-30` | Reads the AMFI and SEBI files in `raw/2026-12-30/`. Add `--apply` to update `source/` |
| `uv run --extra graph python Neo4J/scripts/reconcile.py` | Checks raw file, CSV and Neo4j against each other and writes `exports/reconciliation_<date>.xlsx` |

Ready-made questions are in `queries/`. Paste one into the Query tab in Desktop. Choose the right
database there first: files starting with `fund_` are for the fund database. `fund_queries_later.cypher`
needs holdings and expense ratios, which are not loaded yet.

**Changing something:** edit the CSV, run `load.py`, `verify.py`, `export.py` and `excel.py`, then commit
the CSV and the workbook. Never edit data inside Neo4j.

**After an NSE index review:** run `refresh.py`, read the changes, run it again with `--apply`, then
`load.py`, `verify.py`, `export.py` and `excel.py`. If a download fails, it names the files to save by hand.

## Is a rebuild really the same?

1. Stop your main instance, so that both can use the same address.
2. Create and start an empty instance named `equity_test`. Give it the same password, or change
   `NEO4J_PASSWORD` in `master.env` for the test. Set `NEO4J_DATABASE` to a database that exists there
   (a new instance has `neo4j`), and change it back afterwards. The same goes for
   `NEO4J_FUND_DATABASE`, which must be a different database.
3. Run `rebuild.py`. The counts and the fingerprint must equal what `verify.py` shows on the main
   instance. Two graphs have the same fingerprint only if their contents are the same.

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
- **Group and ownership rows load only when `reviewed` is `yes`.** Each needs a source and a date.
  Ownership percentages come from the company's shareholding filing.
- `sectors.csv` also shows which sector the trading app uses. It is a reference: the app does not
  read it.

## Mutual funds

```
(FundHouse)-[:OFFERS {from, to, source}]->(Scheme)
(Scheme)-[:IN_CATEGORY {from, to, source, amfi_label}]->(FundCategory)
(Scheme)-[:HAS_PLAN {from, to, source}]->(Plan)
```

Stage 1 holds every open-ended equity scheme, ELSS included. Holdings come in stage 2.

- **Official files only.** AMFI's NAV and scheme files, and SEBI's category circular. They are kept
  unchanged in `raw/<date>/`, which git ignores. `source/raw_manifest.csv` has each file's address,
  date and SHA-256. A rebuild needs only `source/`.
- **One scheme has many plans.** "Quant Small Cap Fund" is one scheme. Direct Growth is one plan.
- **`scheme_id` never changes.** It starts as the lowest AMFI code first seen. Schemes are followed by
  their plans' codes, so a new name keeps the ID. Old names, codes and category wordings are in
  `scheme_history.csv`.
- **A merger** ends the links of the scheme that disappears. If the merged scheme has a new name,
  `refresh_funds.py` stops and asks which one continues.
- **The category is AMFI's, never read from the name.** AMFI uses two wordings while it moves to
  SEBI's rules of February 2026. `fund_category_labels.csv` says what each stands for, and the link
  keeps AMFI's own words. The older "Sectoral/ Thematic" stays as it is, because AMFI does not say
  which of the two new categories such a scheme belongs to.
- **A FundCategory is not a Cap.** "Small Cap Fund" is a kind of fund. "Small" is a company's size.
- **A plan stops when its NAV is over 7 days older than the newest one in the file.**
- **Unclear plans wait.** If AMFI's files leave out or contradict a plan's type, its row in
  `scheme_plans.csv` has `reviewed=no` and a `note`, and it is not loaded. To settle one, fill in `plan`
  and `option` and set `reviewed` to `yes`, but keep the `note`: it marks the choice as yours. The choice
  holds while AMFI's own words stay the same. A plan that is already loaded and becomes unclear keeps
  its last clear values, and `scheme_history.csv` gets an `unclear` row.
- **The refresh stops, and writes nothing,** if AMFI's two files disagree about a scheme, if a scheme
  splits in two, or if more than 5% of the plans would end at once. The message says what to do.

**Each month:** save the three files into a new `raw/<date>/` folder (`refresh_funds.py` names any that
are missing, with addresses), run `refresh_funds.py --raw <date>`, read the changes, run it again with
`--apply`, then `load.py`, `verify.py`, `export.py` and `reconcile.py`.

## MAX_GROUP

Before every approval and again before every order, the risk check adds up the capital in one group:
this trade, other approved trades and the broker's open positions. Above `MAX_GROUP_EXPOSURE_PCT`
(20% of trading capital) the trade is blocked. It reads `exports/company_groups.csv` and never
Neo4j, so Neo4j can be switched off. Without a known group, the approver sees a warning.

## Dump files (optional)

A dump is a full copy of one database in a single file. The CSVs already rebuild everything, so a
dump is only a convenience. **Stop the instance before making or loading one.**

Open a terminal in the instance's own folder (in Desktop, look in the instance's `...` menu) and
run this, with your own database name and `BACKUP_DIR`. The folder must already exist:

```bash
.\bin\neo4j-admin.bat database dump indiamarket --to-path=D:\equity_backups
```

To load it, stop the instance and run the next command. **It replaces everything in that database.**

```bash
.\bin\neo4j-admin.bat database load indiamarket --from-path=D:\equity_backups --overwrite-destination=true
```

Start the instance and run `verify.py`. Never put dump files in git. Neo4j's own guide:
[Back up an offline database](https://neo4j.com/docs/operations-manual/current/backup-restore/offline-backup/).

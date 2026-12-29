# Company and mutual fund graphs (Phases 0B and 0C)

Two graphs, each in its own Neo4j database and its own folder:

| Folder | What it holds |
|---|---|
| [`equity/`](equity/README.md) | Who owns whom, and the group, sector, size and indices of each company |
| [`mutual_funds/`](mutual_funds/README.md) | Fund houses, schemes, categories and plans |
| `scripts/` | The scripts both graphs share |

The files in each folder's `source/` are the master copy. Neo4j is only a copy of them, so a broken or deleted Neo4j loses nothing: one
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
| `uv run --extra graph python Neo4J/scripts/export.py` | Writes dated CSVs to each graph's `exports/`, and the table the risk check reads |
| `uv run --extra graph python Neo4J/scripts/backup.py` | Exports, verifies and copies everything, `raw/` included, to `BACKUP_DIR` |

Each graph's own commands, queries and rules are in [`equity/`](equity/README.md) and
[`mutual_funds/`](mutual_funds/README.md). Never edit data inside Neo4j: change the CSVs and load them.

## Is a rebuild really the same?

1. Stop your main instance, so that both can use the same address.
2. Create and start an empty instance named `equity_test`. Give it the same password, or change
   `NEO4J_PASSWORD` in `master.env` for the test. Set `NEO4J_DATABASE` to a database that exists there
   (a new instance has `neo4j`), and change it back afterwards. The same goes for
   `NEO4J_FUND_DATABASE`, which must be a different database.
3. Run `rebuild.py`. The counts and the fingerprint must equal what `verify.py` shows on the main
   instance. Two graphs have the same fingerprint only if their contents are the same.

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

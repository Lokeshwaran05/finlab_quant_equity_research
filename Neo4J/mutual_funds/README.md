# Mutual funds (Phase 0C)

Everything about the mutual fund graph is in this folder: `source/` (the master copy), `raw/`, `schema/`,
`queries/`, `exports/` and its two own scripts. The shared scripts in `Neo4J/scripts/` load, verify,
export, rebuild and back up both graphs. [Neo4J/README.md](../README.md) explains the setup.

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

## Commands

| Command | What it does |
|---|---|
| `uv run --extra graph python Neo4J/mutual_funds/scripts/refresh_funds.py --raw 2026-12-30` | Reads the AMFI and SEBI files in `raw/2026-12-30/`. Add `--apply` to update `source/` |
| `uv run --extra graph python Neo4J/mutual_funds/scripts/reconcile.py` | Checks raw file, CSV and Neo4j against each other and writes `exports/reconciliation_<date>.xlsx` |
| `uv run --extra graph python Neo4J/scripts/load.py --graph funds` | Writes what changed in `source/` to Neo4j |
| `uv run --extra graph python Neo4J/scripts/verify.py --graph funds` | Compares `source/` with Neo4j |

Run the queries in the `indiamutualfunds` database. `fund_queries_later.cypher` needs holdings and expense
ratios, which are not loaded yet.

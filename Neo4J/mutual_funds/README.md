# Mutual funds (Phase 0C)

Everything about the mutual fund graph is in this folder: `source/` (the master copy), `raw/`, `schema/`,
`queries/`, `dashboard/`, `exports/` and its own scripts. The shared scripts in `Neo4J/scripts/` load, verify,
export, rebuild and back up both graphs. [Neo4J/README.md](../README.md) explains the setup.

```
(FundHouse)-[:OFFERS {from, to, source}]->(Scheme)
(Scheme)-[:IN_CATEGORY {from, to, source, amfi_label}]->(FundCategory)
(Scheme)-[:HAS_PLAN {from, to, source}]->(Plan)
(Scheme)-[:HOLDS {as_of, percent, quantity, market_value, credit_rating, source}]->(Security)
(Security)-[:ISSUED_BY {from, source}]->(Company)-[:PART_OF {from, to, source}]->(Group)
```

It holds every open-ended equity scheme, ELSS included. [Holdings](#holdings) are a pilot: the Small Cap
funds of quant, HDFC, SBI and Axis on 30 November 2026.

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

## Dashboard

[dashboard/dashboard.json](dashboard/dashboard.json) is a dashboard for Neo4j Desktop 2. It has five pages:
Overview, Fund house, Holdings, One fund and One stock. Fund house and the last two have a filter.
One stock starts with a heatmap that ranks every stock by how many of the loaded funds hold it.

To open it: **Dashboards** in the left sidebar, connect to the local instance, **Import**, and choose the
file. Its cards read `indiamutualfunds` by name; a different database name must be changed in the file.
Desktop keeps its own copy. After changing the dashboard there, use **Export file** and save it over this one.

## Holdings

- **`holdings.csv` has every line of a portfolio,** with its row number in the fund house's sheet. The type
  comes from the heading above the line. Cash, TREPS, deposits, futures and options stay in the CSV only,
  because they are not something two funds can both hold.
- **Units:** `market_value` is in lakh rupees, as in the files. `percent` is of net assets. A scheme's
  `aum_cr` is its newest portfolio's grand total in crore rupees.
- **A stock is matched to its company by ISIN only,** old ISINs included. A share without a match is loaded
  without a company and listed by `refresh_holdings.py`. Neo4j cannot link two databases, so the
  companies that funds hold, and their reviewed groups, are copied here from the company graph's CSVs.
- **SBI lists futures below its grand total,** the others inside it. `in_total=false` marks such lines.
- **`reconcile.py` ends as FAILED for November 2026, on purpose.** SBI prints its "Net Receivable /
  Payable" line as -0.58%, but its value is -0.56% of the fund. The CSV copies SBI's figure. The check
  stays strict, so read the Differences sheet: any other line there is a new problem.
- **Each fund house has its own layout,** described in `refresh_holdings.py`. A new heading, a missing
  column, or a total or percent that does not add up stops the run, and nothing is written.

**Each month:** save each file as `raw/<date>/<layout>_portfolio_<month-end>.xlsx`, such as
`axis_portfolio_2026-11-30.xlsx`, and add its address to `raw/<date>/portfolio_urls.csv` (columns `file`,
`url`, `publisher`, `note`). HDFC blocks scripted downloads, so save that file by hand from its
[portfolio page](https://www.hdfcfund.com/statutory-disclosure/portfolio/monthly-portfolio). Run `refresh_holdings.py --raw <date>`, then again with `--apply`, then `load.py`.
To add a scheme of a known fund house, add its sheet to `source/portfolio_sheets.csv`.

## Commands

| Command | What it does |
|---|---|
| `uv run --extra graph python Neo4J/mutual_funds/scripts/refresh_funds.py --raw 2026-12-30` | Reads the AMFI and SEBI files in `raw/2026-12-30/`. Add `--apply` to update `source/` |
| `uv run --extra graph python Neo4J/mutual_funds/scripts/refresh_holdings.py --raw 2026-12-30` | Reads the portfolio files in `raw/2026-12-30/`. Add `--apply` to update `source/` |
| `uv run --extra graph python Neo4J/mutual_funds/scripts/reconcile.py` | Checks raw file, CSV and Neo4j against each other and writes `exports/reconciliation_<date>.xlsx` |
| `uv run --extra graph python Neo4J/scripts/load.py --graph funds` | Writes what changed in `source/` to Neo4j |
| `uv run --extra graph python Neo4J/scripts/verify.py --graph funds` | Compares `source/` with Neo4j |

Each saved query names its own database, so it works whichever one is selected. Copy one query at a time.
Start with `sample.cypher`: it lists everything in the graph with all columns, then answers simple questions.
`fund_queries.cypher` has houses, categories and plans, `holding_queries.cypher` who holds what, and
`fund_queries_later.cypher` mostly needs data that is not loaded yet; each query there says what.

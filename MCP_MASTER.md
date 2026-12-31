# MCP master list

Every MCP server available to this project, checked on 2026-12-30. No URLs or tokens are kept
here; those belong in `.env`.

## Summary

| Server | Purpose | Tools | Status | Used by repo code |
| --- | --- | --- | --- | --- |
| **NSE_live_mcp** | Live NSE prices, indices, movers | 18 | Connected, tested | Daily scan |
| **NSE_IND_History_mcp** | Daily NSE history, index valuation, corporate actions | 25 | Connected, tested | See the note below |
| **Tickertape** | Company news, stock fundamentals, live prices, daily closes | 5 used | Signed in | Daily scan |
| Notion | Notes, databases, calendar | 68 | Connected | No |
| Claude Docs | Shared documents | 8 | Connected | No |
| claude-artifacts | Published web pages | 43 | Connected | No |
| claude-platform docs | Claude API documentation | 4 | Connected | No |
| scheduled-tasks | Scheduled Claude tasks | 6 | Connected | No |

**Connected here does not mean connected to the app.** These servers are connected to Claude, not
to the Python code. `src/finlab_quant/market_context.py` connects by itself, using `NSE_MCP_URL`
and, if needed, `NSE_MCP_TOKEN` from `.env`. It calls `get_market_breadth` and `get_index_history`,
which NSE_IND_History_mcp offers. The daily scan uses the same setting, plus `NSE_LIVE_MCP_URL` and
`TICKERTAPE_MCP_URL`. Tickertape signs in with OAuth: see the section below.

**Neo4j is not an MCP server here.** The scripts in `Neo4J/` use the `neo4j` Python driver.

## NSE_live_mcp

Prices and indices refresh every minute, gainers and losers every 5 minutes, during market hours
(09:15-15:30 IST, Monday to Friday). Outside those hours it returns the last published values.

| Tool | Returns | Inputs |
| --- | --- | --- |
| `cm_get_stock_quote` | Live quote for one stock | `symbol` |
| `cm_get_equity_stocks` | Live prices, equity stocks | `limit`, `symbolFilter` |
| `cm_get_sme_stocks` | Live prices, SME stocks | `limit`, `symbolFilter` |
| `cm_get_bond_stocks` | Live prices, bonds and debt | `limit`, `symbolFilter` |
| `cm_get_call_auction_stocks` | Live prices, call auction stocks | `limit`, `symbolFilter` |
| `cm_get_live_indices` | Live values of about 140 indices | `group`, `nameFilter` |
| `cm_get_index_quote` | Live quote for one index | `indexName` |
| `nse_get_market_movers` | Top gainers and losers, sorted | `indexName`, `limit` |
| `nse_get_gainers` | Top gainers, sorted | `limit` |
| `nse_get_losers` | Top losers, sorted | `limit` |
| `cm_get_live_gainers` | Raw gainers by index, unsorted | - |
| `cm_get_live_losers` | Raw losers by index, unsorted | - |
| `cm_get_live_market_data` | Gainers or losers | `index`: `gainers` or `loosers` (server's spelling) |
| `cm_get_open_bell` | Morning brief | - |
| `cm_get_market_wrap` | Market summary | - |
| `cm_get_closing_bell` | End-of-day summary | - |
| `cm_get_data_status` | Freshness of gainers and losers | - |
| `cm_get_allstocks_status` | Freshness of stock prices | - |

## NSE_IND_History_mcp

End-of-day data. When checked, it held 7,223 symbols from 2021-12-30 to 2026-12-29.

| Tool | Returns | Inputs |
| --- | --- | --- |
| `nse_lookup_symbol` | Matching tickers only | `query` |
| `search_symbols` | Matching tickers with latest close | `query` |
| `get_stock_history` | Daily prices and volume, 3 months per call | `symbol`, `months`, `endDate` |
| `get_bulk_quote` | Latest daily prices, up to 50 stocks | `symbols` |
| `get_ltp_by_date` | Close on a date | `symbol`, `date` |
| `get_price_performance` | Returns from 1 week to 1 year | `symbol` |
| `get_52_week_high_low` | 52-week range | `symbol` |
| `get_corporate_actions` | Splits, bonuses, dividends | `symbol`, `fromDate`, `toDate` |
| `moving_average` | Simple moving average | `symbol`, `days` |
| `get_volatility` | Historical volatility | `symbol`, `days` |
| `get_volume_analysis` | Volume trend and spikes | `symbol`, `days` |
| `compare_stocks` | Up to 10 stocks, ranked by return | `symbols`, `months` |
| `get_stock_vs_index` | Outperformance, beta, correlation | `symbol`, `indexName`, `months`, `date` |
| `get_top_movers` | Top gainers or losers on a date | `date`, `n`, `direction` |
| `get_top_by_volume` | Most traded stocks on a date | `date`, `n`, `sortBy` |
| `get_market_breadth` | Advances and declines | `date` |
| `get_market_mood` | India VIX and breadth | `date` |
| `get_index_snapshot` | All indices on a date | `date`, `filter` |
| `get_index_history` | Daily index values, P/E, P/B, yield | `indexName`, `months`, `endDate` |
| `get_index_performance` | Index returns, 1 day to 2 years | `indexName`, `date` |
| `get_index_valuation` | Index P/E, P/B, yield and percentile | `indexName`, `months`, `date` |
| `get_index_movers` | Top and bottom indices | `date`, `period`, `n`, `scope` |
| `compare_indices` | 2 to 10 indices side by side | `indexNames`, `months`, `date` |
| `get_cache_status` | Data range and server health | - |
| `force_gc` | Clears expired server cache; maintenance only | - |

### Data cautions

- Stock prices are **not adjusted** for splits and bonuses, except in `get_stock_vs_index`. Call
  `get_corporate_actions` before using returns, averages or 52-week ranges.
- `get_index_history` gave volume 0 for Nifty Bank on 2026-12-03, so treat zero volume as missing.
- In NSE_live_mcp, a HDFCBANK quote showed a change of -10.60, but last price minus previous close
  was -10.35. Calculate the change from the two prices if it matters.

## What the daily scan needs

| Data | Source | Available |
| --- | --- | --- |
| Live price | `cm_get_stock_quote`, else `in_stock_overview_read` (Tickertape) | Yes |
| Sector P/E | `get_index_valuation` on the sector index, else Tickertape's sector average (`indpe`) | Yes |
| Technicals | `src/finlab_quant/indicators.py`, with prices from `get_stock_history`, else Tickertape daily closes (`in_stock_chart_read`) | Yes |
| Tracked stocks, sectors, groups | Neo4j, through the Python driver | Yes, when Neo4j is running |
| Filings and results | RSS feeds in `src/finlab_quant/feeds.py` | Yes; not an MCP server |
| Stock P/E, ROCE, ROE, Debt/Equity | `in_screen_stocks_read` (Tickertape) | Yes, after sign-in |
| Promoter pledge | `in_screen_stocks_read` (Tickertape) | Yes, after sign-in |
| Company news | `in_market_news_read` (Tickertape) | Yes, after sign-in |
| Releases and newspapers | RSS feeds in `SCAN_OFFICIAL_FEEDS`, `SCAN_NEWS_FEEDS` | Yes; not MCP |
| GNPA and NIM for banks and NBFCs | Not found in any connected server | **No** |

### Tickertape

The app uses `https://mcp.tickertape.in/mcp`. Set it as `TICKERTAPE_MCP_URL`, then run
`finlab-quant tickertape-login` once: it opens the browser and asks for the `market_data` scope only.
The scan calls `in_resolve_sid_read`, `in_screen_stocks_read`, `in_market_news_read` and
`in_stock_overview_read` (live price when NSE_LIVE_MCP_URL is not set or fails) and
`in_stock_chart_read` (a year of daily closes when NSE_MCP_URL is not set, and today's minute
prices or a past day's hourly prices to settle paper trades without NSE's daily bar), and refuses
every other Tickertape tool, including all trade, portfolio and watchlist tools. The connector in a
Claude session is separate from this sign-in.

Tickertape's daily closes have no open, high or low, so each bar is taken to be its close. The
average range is then the close-to-close move, a little smaller than the true range, which makes
stops a little tighter than with NSE history. Rows built this way say "from Tickertape daily
closes" in their technicals, and the scan's warnings say so too. Tickertape sends at most 200
points a reply, so the closes before its latest 200 are asked for in a second call by date range
(long ranges come back daily), which gives the 200-day average enough sessions.

## Built into the Claude desktop app

These control the app or the computer and hold no market data.

| Server | Purpose |
| --- | --- |
| `Claude_Browser` | Browser pane in the app |
| `claude-in-chrome` | Your own Chrome |
| `computer-use` | Desktop apps |
| `terminal` | Terminal panel |
| `visualize` | Inline charts and diagrams |
| `mcp-registry` | Search for connectors |
| `claude-code-remote` | Cloud session events |
| `ccd_connectors`, `ccd_directory`, `ccd_host`, `ccd_pr`, `ccd_session`, `ccd_session_mgmt`, `ccd_settings`, `ccd_sidebar`, `ccd_turn`, `ccd_view`, `ccd_window` | App sessions, settings and layout |

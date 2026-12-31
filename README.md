# FinLab Quant

A multi-agent system that analyses Indian equities (NSE/BSE), proposes intraday trades, and
executes them through Zerodha Kite Connect **only after a human approves each one**.

> Not investment advice. The strategies here have not been shown to be profitable. Trading can
> lose money, including more than the planned loss when a price gaps through a stop.

## Try it offline

Needs Python 3.11+, [uv](https://docs.astral.sh/uv/) and Linux, macOS or Windows. No broker account, API
key or market data.

```bash
uv sync
```

```bash
uv run finlab-quant init-env
```

```bash
uv run finlab-quant demo
```

`init-env` writes `.env` and prints an approver key. The demo analyses three synthetic stocks, one
of which has a filing containing a prompt injection, then asks you to approve or reject each trade.

## How it works

```mermaid
flowchart TD
    A[Supervisor<br/>kill switch and stage check] --> B[Fundamental agent<br/>one isolated LLM call per company]
    A --> C[Technical agent<br/>sector indicators, no LLM]
    B --> D[Strategy agents<br/>LLM gives direction and rationale]
    C --> D
    D --> E[Risk engine<br/>sets prices and quantity, no LLM]
    E --> F{{Human approval<br/>workflow is paused}}
    F -- reject or expire --> X[Closed, no order]
    F -- signed APPROVE --> G[Pre-trade risk checks again]
    G --> H[Tick watcher, no LLM]
    H --> I[Backtest, paper or Kite adapter]
```

The LLM returns only a catalyst score, a direction, a confidence and a rationale. It has no tools
and no way to express a price, a quantity or an approval. Those come from code and from people.

| Module | Role |
| --- | --- |
| `schemas.py` | Strict Pydantic models for every state, order and record |
| `sectors.py`, `indicators.py` | Company universe, sector profiles, indicator maths |
| `market_context.py` | Market breadth and index trend from an NSE MCP server |
| `agents.py`, `llm.py`, `feeds.py` | Screening, technical and strategy agents; Claude client; RSS and archives |
| `risk.py`, `market_calendar.py` | Position sizing, risk checks, kill switch, NSE holidays |
| `orchestrator.py` | LangGraph workflows, pause and resume, stage ladder |
| `hitl_gateway.py`, `approvals.py` | Approval queue, CLI and webhook, signatures, tick watcher |
| `adapters.py`, `market_data.py`, `kite_ticker.py` | Order placement for each mode; bars and live ticks |
| `groups.py` | Business group of each stock, from the table that the [company graph](Neo4J/README.md) exports |
| `security.py`, `audit.py`, `store.py` | Injection defence, masking, log redaction, audit log, state |

### Sector profiles

| Sector | Indicators |
| --- | --- |
| Bank | VWAP, Bollinger Bands, ATR, OBV |
| IT | EMA, MACD, RSI, ADX |
| Pharma | RSI, Supertrend, Ichimoku |
| FMCG | RSI, Supertrend, Donchian |
| Energy (this project's choice) | Donchian, ADX, OBV |
| Auto (this project's choice) | EMA, ADX, Supertrend |

Indicators are implemented here because neither `ta` nor `pandas-ta` had a current stable release.

### Signal strength

The directional indicator signals (-1 to +1, ATR has none) are averaged with equal weights. The size
of that average is shown as a percentage: under 20 is Neutral, 20 to 49 is Weak, 50 or more is Strong,
and the sign gives Bullish or Bearish. Beside it is how many indicators lean the same way, for example
"Weak bearish, 24%, 3 of 4 indicators agree". It appears in the daily scan and in approval requests.
It summarises the indicators only: it is not a probability of being right, the cut-offs have not been
tested against history, and no order or gate depends on it beyond the average it is made from.

## Safety model

**Approval**
- `REQUIRE_HUMAN_APPROVAL` is a constant, not an option. Changing it stops the engine.
- An approver signs a digest of the exact proposal with their own key. The gateway, the workflow
  and the broker adapter each verify it, so an edited, forged, expired or reused approval fails.
- An unanswered proposal expires as `REJECTED` after 15 minutes.
- Stages unlock in order: `BACKTEST`, `PAPER`, `LIVE_HITL`. Each needs a completed ticket and an
  approver at a terminal.

**Orders**
- The idempotency key is `sha256(ticker|date|strategy|decision)`. It is saved before the order is
  sent, and its prefix is the Kite order tag. After a timeout the order book is searched for the tag
  before anything is resent.
- Entry is a limit order that fills immediately inside the approved zone or is cancelled.
- A stop-loss order then rests at the exchange, so the position stays covered if this program dies.
  Target and end-of-day exits modify that same order, so a position cannot be sold twice.
- Entry is abandoned after a flash move (3% in 60 seconds) or any trade beyond the stop.

**Kill switch**
- Trips at `MAX_DAILY_DRAWDOWN_PCT`, or when an order's state cannot be confirmed. It blocks
  new proposals and entries but never exits, and stays tripped until an approver resets it.

**Untrusted text**
- Filings and news are normalised, scanned, and wrapped in `<untrusted_market_data>` with their
  angle brackets escaped. Text that looks like an instruction is withheld from the LLM and shown to
  the approver as a security flag. Scanning can miss new attacks, which is why the LLM has no power
  to act on one.

**Backtests**
- Company names, tickers and dates are masked before the LLM sees them. Only documents already
  published and bars already closed at the decision time are used. When one bar spans both the stop
  and the target, the stop is assumed to have come first.

**Audit**
- `var/audit.jsonl` is a hash chain keyed with `AUDIT_HMAC_KEY`. It records input hashes, agent
  reasoning, risk checks, approver and time, and every order. Removing records from the *end* is
  detectable only if you keep the head hash somewhere else: `audit-verify --expected-head <hash>`.

## Real use

### 1. Configure

Every setting is listed in [`.env.example`](.env.example). Set `LLM_MODEL`
([model IDs](https://platform.claude.com/docs/en/about-claude/models)) and sign in:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

For PAPER and LIVE_HITL, set `KITE_API_KEY` and `KITE_API_SECRET`, then run this each trading day:

```bash
uv run finlab-quant kite-login
```

### 2. Backtest a decision

Put these files in `DATA_DIR` (default `var/data`). Times without an offset are read as IST.

| File | Contents |
| --- | --- |
| `NSE_INFY.csv` | `timestamp,open,high,low,close,volume`, one row per bar, stamped with the bar's start |
| `NSE_INFY.ticks.csv` | Optional: `timestamp,last_price` for a tick-level replay |
| `documents.jsonl` | One filing per line: `source`, `title`, `body`, `published_at` (with offset), `url` |

```bash
uv run finlab-quant run --mode BACKTEST --tickers NSE:INFY,NSE:TCS --as-of 2026-12-28T11:00 --review
```

### 3. Paper, then live

```bash
uv run finlab-quant stage promote
```

```bash
uv run finlab-quant serve --mode PAPER
```

In a second terminal:

```bash
uv run finlab-quant run --mode PAPER --tickers NSE:INFY,NSE:TCS
```

`serve` accepts approvals and runs approved trades. To approve in the terminal instead, use
`finlab-quant review`. Whichever one accepted the approval must keep running until the trade closes.

### Test the rule-based strategies

`strategies.py` holds fixed buy and sell rules. They are for testing only: the agents do not use them
and they cannot place orders. All of them buy first, since shares cannot be sold short overnight.

| Strategy | Buy | Sell | Bars |
| --- | --- | --- | --- |
| Range breakout | Open after a close above the 20-day high | Close below the 10-day low, 2 ATR stop or 60 days | Daily |
| Turn of the month | Close of the second-last trading day | Close of the new month's third trading day | Daily |
| Snap back | Open 0.5 to 1.5 ATR below yesterday's close | Yesterday's close, an equal stop, or the day's close | Daily |
| Morning breakout (daily stand-in) | 0.5 ATR above the open | The day's close, or a stop 1 ATR lower | Daily |
| SuperTrend | Open after SuperTrend turns up | It turns down, or 3 ATR stop | Daily |
| EMA ribbon | Open after EMA 9 > 21 > 50 | EMA 9 below 21, or 3 ATR stop | Daily |
| Opening range breakout | Close above the 9:15-9:45 high, before 13:00 | That half hour's low, or the day's close | 15-minute |
| Late-day momentum | 14:45, if up 1% on the day | The day's close | 15-minute |

```bash
uv run --extra graph finlab-quant test-strategies
```

This downloads NSE's public daily files since October 2019 to `DATA_DIR/nse_daily` (a few minutes the
first time), adjusts prices for splits and bonuses, and tests the daily rules on the 200 most traded
shares. That list is drawn up again each month from earlier turnover, so shares that later collapsed
stay in. Results are after costs (0.24% for a trade held overnight, 0.085% within a day) and 0.05%
slippage each way. `Against market` compares each trade with the average listed share over the same time;
turn of the month, which buys the whole list, is compared with as many ordinary days.
Dividends and rights issues are not adjusted for.

NSE publishes no free 15-minute history. To test those two rules, save bars as described under
"Backtest a decision" and run `test-strategies --bars FOLDER`.

### Other commands

| Command | Purpose |
| --- | --- |
| `recover [ID]` | List approved trades cut off by a crash, or resume one. Run it promptly: a position may be open |
| `kill-switch status\|trip\|reset` | Inspect, trip or reset the global halt |
| `audit-verify` | Check the audit log |

### Market backdrop (NSE MCP)

Set `NSE_MCP_URL`, and `NSE_MCP_TOKEN` if the server needs one, to add three signals from the
previous trading session, each from -1 to +1:

| Signal | Meaning |
| --- | --- |
| `market_breadth` | (Advances - declines) / (advances + declines) |
| `nifty50_trend` | Nifty 50 close against its 20-session average; 3% away is full strength |
| `sector_index_trend` | The same for the stock's sector index |

The strategy LLM reads them as background and approvers see them. They do not change prices,
quantities or risk checks. If the server is down, analysis continues without them. The server must
offer the tools `get_market_breadth` and `get_index_history`. Sign-in by OAuth is not supported.

### Daily scan dashboard

```bash
uv run --extra graph finlab-quant daily-scan
```

This opens a local page at <http://localhost:8000>. It lists stocks with material news in the last 24
hours, with prices, fundamentals and technicals. It is separate from trading and places no orders.
Tick **Demo Mode** to try it with made-up data and no connections.

**Prices you can trust.** Each price comes from NSE's live quote, else Tickertape's, and the page says
which, with its time and age. During market hours a quote must be from today and at most 5 minutes old;
an older one is refused and the next source tried, and with none left the row says "Data incomplete".
Prices turn amber after 2 minutes and red when stale. Outside market hours the last trade is shown as
"Last traded …, market closed" and rows with levels say "Market closed" instead of a buy status. At
scan time each price is compared with the other source when both are connected, and a gap over 1% is
noted on the row. A failed re-price keeps the old price and says so.

**Buy setup checks.** Developer → Full Results (the first Developer tab) lists, for every stock, which
of the checks passed, failed or could not be run: news, fundamentals, technicals, the 200-day average
and the price levels. Any failure means "No buy setup".

**Storage.** Everything is kept in SQLite files in `var/daily_scan/db/`, so it survives a restart:

| File | Holds |
| --- | --- |
| `dashboard_2026-12-31_125210.db` | One day's scans and scan logs with their MCP calls; the name has the day and the time of its first scan |
| `trades.db` | All paper trades, because open trades and all-time figures need every one of them |

The page loads the newest `SCAN_LOG_DAYS` (10) day files. Older files are never deleted and are opened only when
you pick their date in Logs → Scan History or Developer → Live Log. To archive a day, move its file away. The
first start copies in what earlier versions saved as JSON files (`results/`, `latest_*.json`,
`trades_live.json`), which then stay as a backup. To back everything up, stop the dashboard and copy the
folder.

**Scan History.** Every scan is kept by date (an automatic one only when
it finds a new or changed stock), and Developer → Full Results and the Logs tab show them with the prices as they were then. A day's scans are joined into one list without
repeats: a stock is added again only when its price, buy status, signal, verdict or levels changed.

A stock with a paper trade today stays on top of Latest Scan at the levels it was started with, even when a
later scan no longer finds it.

**Live prices.** While the page is in view, every stock in Latest Scan and every unfinished paper trade is
re-priced every 15 seconds in market hours, every 5 minutes outside them. Paper trade entries and
exits are booked by the server's own check, every `SCAN_TRACK_SECONDS`.

**Extra technical checks.** Besides each sector's indicators, every stock gets three more, which join
the average signal and so raise or lower its bullish percentage:

| Check | Signal | Full +1 / -1 at |
|---|---|---|
| 200-day simple average | how far the last close is above or below it | 5% above / below |
| Volume | volume on up days less volume on down days, over the last 20 sessions | all on up / down days |
| Momentum | the return over the last 63 sessions (about three months) | +15% / -15% |

A stock whose last close is below its 200-day average gets no buy setup, however bullish the rest.
A stock with fewer than 200 sessions has no such average: its summary says so and the rest decide.

**Live window.** The latest scan is kept in memory, so opening the page shows its suggestions at once.
While the page is in view, prices and buy statuses are renewed every `SCAN_WATCH_SECONDS` (60) during
market hours, and a new scan runs every `SCAN_REFRESH_MINUTES` (5). Changes such as "INFY: Wait for
pullback → In buy zone" are listed. Hiding the page or pressing **Pause** stops it. These automatic
scans write no report and start no paper trades: only a scan you start with the button does. Levels
from an earlier day show as "Expired".

Connections stay open between scans. Price history, corporate actions, sector P/E and fundamentals are
reused for up to 30 minutes; prices and news are always fetched.

**How long does it take?** This times every connection, then a first and a repeated scan. It saves
nothing and does not call Claude:

```bash
uv run --extra graph finlab-quant scan-check
```

Its code is in [`live_dashboard/`](live_dashboard/), with its tests in `tests/test_scan_*.py`. It uses
the shared settings, feeds, calendar, indicators and risk rules in `src/finlab_quant/`.

| File | Integration |
| --- | --- |
| `graph.py` | Neo4j: tracked stocks, sectors and peers |
| `catalysts.py`, `rules.py` | NSE/SEBI filings, NSE, RBI and PIB feeds, newspapers; keyword rules |
| `mcp_tools.py` | MCP client for NSE live, NSE history and Tickertape |
| `tickertape.py`, `tickertape_auth.py` | Tickertape news, figures and prices; OAuth sign-in |
| `screener.py`, `technicals.py`, `fundamentals.py` | Agent 2: prices, ATR levels, ratio checks |
| `pipeline.py` | The LangGraph run of both agents |
| `store.py` | The SQLite files: one per day for scans and scan logs, one for paper trades |
| `trades.py` | Paper-trade tracking |
| `watch.py` | The live window: ready results and minute-by-minute renewal |
| `checkup.py` | `scan-check`: how long each connection and a scan take |
| `server.py`, `web/` | FastAPI server, live log stream and the page |

1. **News Scan** (Agent 1) reads the chosen index from the Neo4j company graph and matches the last 24 hours of
   filings and news to it. It drops routine notices and keeps material good or bad news.
2. **Stock Checks** (Agent 2) adds figures from the MCP servers and judges them by fixed rules. It uses no LLM.

| Source | Counts as | Matched to a company by |
| --- | --- | --- |
| NSE announcements, results, board meetings, corporate actions | Official | Company name |
| SEBI, RBI and PIB releases | Official | Full name in the title, or sector |
| Economic Times, Mint, BusinessLine | News report, not a filing | Name in the headline |
| Tickertape news (needs sign-in) | News report, not a filing | The stock tagged on the item |

Fixed wording rules score dividends, buybacks, mergers, acquisitions, demergers, launches, licences,
orders, ratings, results, resignations, whistleblower complaints, regulator bans, strikes and fires,
and promoter sales or pledges. Unknown wording scores nothing, and no rule judges the size of an
event. A dividend or buyback from the corporate-actions feed counts only before its ex-date.

**Sector news.** An RBI repo-rate change, or a PIB title that names a sector and a scheme, duty, tax
change or ban, gives that sector's stocks a weak catalyst marked "Sector news:". It goes only to
stocks with no news of their own, at most 10 per sector (alphabetically).

| Setting | Gives | If missing |
| --- | --- | --- |
| `NEO4J_PASSWORD` | Stocks to scan | A live scan cannot run |
| `NSE_LIVE_MCP_URL` | Current price | n/a |
| `NSE_MCP_URL` | Technicals, sector P/E, price levels | Tickertape daily closes and sector average, if signed in; else n/a |
| `TICKERTAPE_MCP_URL` and a sign-in | Tickertape news and fundamentals | n/a, and no buy setups |
| `SCAN_WATCH_SECONDS`, `SCAN_REFRESH_MINUTES` | How often the live window renews | 60 and 5 |
| `SCAN_OFFICIAL_FEEDS`, `SCAN_NEWS_FEEDS` | Releases and newspapers | Built-in lists |
| `LLM_MODEL` and `ANTHROPIC_API_KEY` | Claude reads filings and attachments | Keyword rules, which cannot judge size, if either is missing |

**Tickertape sign-in.** Set `TICKERTAPE_MCP_URL=https://mcp.tickertape.in/mcp`, then run
`uv run finlab-quant tickertape-login` and sign in in the browser. It asks for the `market_data`
permission only (no portfolio or trading), and the scan calls three read-only tools. The tokens are
kept in `daily_scan/tickertape_oauth/` under the state directory; delete that folder to sign out.
Tickertape gives no GNPA or NIM, so **banks and NBFCs show "Incomplete"** and get no buy setup.

Fundamentals are compared with these limits:

| Metric | Good | Neutral up to |
| --- | --- | --- |
| P/E | At or below the sector's | 15% above it |
| ROCE, ROE | 15% or more | Down to 10% |
| Debt/equity | 0.5 or less | 1.5 |
| ROE, banks and NBFCs | 12% or more | Down to 8% |
| GNPA, banks and NBFCs | 2% or less | 4% |
| NIM, banks and NBFCs | 3% or more | Down to 2.5% |

Banks and NBFCs are never judged on debt/equity. A promoter pledge above 20% counts against a stock.

Buy, target and stop prices appear only for good news with a "Good" verdict and a bullish trend. They
use the last completed daily close and its average daily range (ATR): buy from 0.25 ATR below to 0.10
above, stop 1.5 ATR below that zone, target at twice the risk. They are rules, not forecasts.

**Paper trades.** A scan never starts one. Press **Buy** in the last column of a buy setup in Latest Scan, and it is
followed on that day at the levels you saw; no order is placed. Each stock can be started once a day.
It is entered when a live price stamped after your click is inside the buy zone, and is
dropped if the stop is reached first or the day ends. It ends at the target or the stop, booked at
those signal levels rather than the price seen, or else at that day's close. **Exit** in the same column
ends it sooner: an open trade is closed at the live price ("Exited"), and one not entered yet is dropped
without a result ("Cancelled"). An open trade needs the market open for this. The quantity follows
`RISK_PER_TRADE_PCT`, `TRADING_CAPITAL_INR` and `MAX_CAPITAL_PER_TRADE_INR`, and charges are
`SIM_COST_BPS_PER_SIDE` of each side. Tracking needs the dashboard running during market hours (every
`SCAN_TRACK_SECONDS`, 0 turns it off), and a price that touches a level between two checks is missed.
For a day it missed, an untaken setup shows "Not tracked", and an open trade is settled from the
daily bar, counting the stop if the bar reached both levels. Mock mode shows made-up trades.

Limits: BSE filings, call transcripts and email newsletters are not read, and the graph holds no
supply-chain links. A headline that uses an unlisted short name is missed. The NSE announcements
feed restarts at midnight and newspaper feeds hold only their latest items, so a full 24 hours needs
the dashboard left running; it collects every `SCAN_POLL_MINUTES`, and the page names any gap.

### Slack alerts

Create an [incoming webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks)
in Slack and set `SLACK_WEBHOOK_URL`. Each proposal is then posted with its prices, risk and
rationale. The webhook only posts: to approve or reject, use `finlab-quant review` or the webhook
below. If Slack is down, the proposal still waits in the queue.

Treat the URL as a secret, and use a private channel, because messages contain your trade plans.

### Webhook

| Endpoint | Purpose |
| --- | --- |
| `GET /v1/approvals` | Pending requests with their digests |
| `GET /v1/approvals/{id}` | Current status and final report |
| `POST /v1/approvals/{id}/decision` | Submit a signed decision |

```python
from datetime import UTC, datetime

import httpx
from pydantic import SecretStr

from finlab_quant.approvals import sign_decision, sign_http_get
from finlab_quant.schemas import ApprovalRequest, from_plain, to_plain

approver, key, base = "owner", SecretStr("your approver key"), "http://127.0.0.1:8080"
stamp = datetime.now(UTC).isoformat()
headers = {
    "X-Approver-Id": approver,
    "X-Timestamp": stamp,
    "X-Signature": sign_http_get("/v1/approvals", stamp, key),
}
pending = httpx.get(f"{base}/v1/approvals", headers=headers).json()
request = from_plain(ApprovalRequest, pending[0]["request"])
# Show the whole request to a person here. Never sign automatically.
decision = sign_decision(
    request, "REJECT", approver_id=approver, key=key, decided_at=datetime.now(UTC)
)
url = f"{base}/v1/approvals/{request.proposal.proposal_id}/decision"
print(httpx.post(url, json=to_plain(decision)).json()["approval_status"])
```

The server listens on localhost. Put it behind HTTPS before exposing it.

## Before going live

Check these yourself. They could not be confirmed against a live account or the exchange's sites.

- **Static IP.** Kite order requests must come from an IP address registered with Zerodha
  ([forum post](https://kite.trade/forum/discussion/15912/preparing-to-comply-with-sebis-retail-algo-rules)).
- **Session times.** New entries stop at 14:45 and positions close at 15:05. Exchange closing times
  changed twice in 2026, so confirm them, along with Zerodha's own MIS square-off time.
- **Feeds.** The NSE results and SEBI feeds were last checked on 30 December 2026. The results feed
  held only three old items. For corporate announcements in the trading commands, copy the URL from [NSE's RSS page](https://www.nseindia.com/static/rss-feed)
  into `FEED_URLS`.
- **Symbol list.** `src/finlab_quant/data/EQUITY_L.csv` is NSE's list of equity symbols. It has no
  sector column, so the engine does not read it. Tests use it to check built-in tickers and masking.
- **Holidays.** `src/finlab_quant/data/nse_holidays.json` covers 2026 and 2027 and must be extended
  each year. PAPER and LIVE_HITL refuse to trade in a year it does not cover. Muhurat sessions are
  not included.

## Limitations

- On native Windows the tests pass, but the trading commands have not been used there with a broker.
  Windows also ignores the owner-only file permissions set on the store and audit log.
- Intraday (MIS) equity trades only. One entry, one stop and one target per trade.
- A backtest replays one decision time on one day. `test-strategies` covers years, but
  only for the fixed rules, not for the agents' decisions.
- Masking reduces, but cannot rule out, the LLM recognising a company from its figures.
- Feeds supply titles and descriptions. PDF attachments are not read.
- Limits apply per trade, per day and per business group. There is no cap on total or per-sector
  exposure. The group limit does not see long-term holdings.
- A stock whose group nobody has recorded passes the group limit with a warning. Only the Tata group
  is recorded so far.
- Simulated P&L uses assumed costs and slippage, and paper positions are lost on restart. The P&L
  in a trade report is before charges.
- Live daily P&L covers open and closed positions in the account, including manual trades, but not
  long-term holdings.
- `kiteconnect` does not check TLS certificates on its price socket and pins an old `autobahn`.
  `kite_ticker.py` adds the check. The version fix applies when you install with `uv sync`, not `pip`.

## Development

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run mypy
```

`tests/test_scenarios.py` covers flash crashes, prompt injection, look-ahead bias, circuit breakers
and approvals. `tests/test_live_path.py` runs the Kite adapter against a fake broker with timeouts,
lost replies and crashes. No test contacts a real service.

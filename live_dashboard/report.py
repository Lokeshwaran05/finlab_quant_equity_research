"""The result table as Markdown. The web page shows the same columns."""

from __future__ import annotations

from .models import ScanResult, ScanRow

COLUMNS = (
    "NSE Ticker",
    "Catalyst Signal",
    "Curr Mkt Price (₹)",
    "Buy Price (₹) / When to Buy",
    "Target Price (₹)",
    "Stop Loss (₹)",
    "P/E (Lower is Better)",
    "Sector P/E (Benchmark)",
    "ROCE % (Higher is Better)",
    "Debt/Equity (Lower is Better)",
    "ROE % (Higher is Better)",
    "Technicals Summary",
    "Fundamental Verdict",
    "Why Stock is Performing Good/Bad",
    "Verified Source",
)
NOT_USED = {"BANK": "banks", "NBFC": "NBFCs", "OTHER_FINANCIAL": "financials"}
DISCLAIMER = (
    "Buy, target and stop prices are fixed rules based on daily price swings (ATR), not forecasts "
    "or investment advice. They apply until the next scan."
)


def _number(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value:,.{digits}f}"


def _technicals(row: ScanRow) -> str:
    if row.technicals is None:
        return "n/a"
    strength = row.technicals.strength
    return f"{strength.text}. {row.technicals.summary}" if strength else row.technicals.summary


def cells(row: ScanRow) -> list[str]:
    f, levels = row.fundamentals, row.levels
    source = row.catalyst.sources[0]
    debt = _number(f.debt_to_equity, 2)
    if row.kind in NOT_USED:
        debt = f"Not used for {NOT_USED[row.kind]}"
        if row.kind != "OTHER_FINANCIAL":
            debt += f"; GNPA {_number(f.gnpa)}%, NIM {_number(f.nim)}%"
    zone = f"{levels.buy_low:,.2f} - {levels.buy_high:,.2f}; " if levels else ""
    link = f"[{source.publisher}]({source.url})" if source.url else source.publisher
    if not source.official:
        link = f"News report, not a filing: {link}"
    return [
        row.symbol,
        row.catalyst.signal,
        _number(row.price, 2),
        zone + row.buy_status,
        _number(levels.target, 2) if levels else "-",
        _number(levels.stop, 2) if levels else "-",
        _number(f.pe),
        _number(row.sector_pe) + (f" ({row.sector_index})" if row.sector_index else ""),
        "Not used" if row.kind in NOT_USED else _number(f.roce),
        debt,
        _number(f.roe),
        _technicals(row),
        row.view.verdict,
        row.why,
        f"{link}, {source.published_at:%d %b %Y %H:%M}",
    ]


def to_markdown(result: ScanResult) -> str:
    lines = [f"# Daily equity scan: {result.index}, {result.as_of:%d %B %Y %H:%M} IST", ""]
    if result.mode == "mock":
        lines += ["**Mock mode: every catalyst and figure is a made-up sample.**", ""]
    lines += [f"- {warning}" for warning in result.warnings] + [""]
    lines += ["| " + " | ".join(COLUMNS) + " |", "|" + " --- |" * len(COLUMNS)]
    for row in result.rows:
        text = (cell.replace("|", "\\|").replace("\n", " ") for cell in cells(row))
        lines.append("| " + " | ".join(text) + " |")
    if not result.rows:
        lines += ["", "No tracked stock had material news in the last 24 hours."]
    return "\n".join([*lines, "", DISCLAIMER, ""])

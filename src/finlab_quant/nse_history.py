"""Daily NSE prices for strategy tests, from the exchange's own files.

Two public files per day: every share's prices, and the list of coming corporate actions. Both are
kept in ``DATA_DIR/nse_daily``, so a second run downloads only new days. Prices are adjusted
for splits and bonuses here. Dividends are left out, which slightly understates long holdings.
"""

from __future__ import annotations

import io
import logging
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path

import httpx2
import numpy as np
import pandas as pd

from .indicators import Array
from .strategies import Counts, DailyBars

log = logging.getLogger(__name__)

HOST = "https://nsearchives.nseindia.com"
PRICES = HOST + "/products/content/sec_bhavdata_full_{:%d%m%Y}.csv"
ACTIONS = HOST + "/archives/equities/bhavcopy/pr/PR{:%d%m%y}.zip"
RENAMES = HOST + "/content/equities/symbolchange.csv"
FUNDS = HOST + "/content/equities/eq_etfseclist.csv"
FIRST_DAY = date(2019, 10, 1)  # the earliest price file
PARALLEL = 4  # gentle on the exchange's server
ATTEMPTS = 3
SERIES = ("EQ", "BE")
MAX_OVERNIGHT_MOVE = 0.30  # a larger one that no listed action explains cuts the history
LONGEST_CLOSURE = timedelta(days=7)  # a longer gap means that a download did not finish
LOOK_BACK = 120  # trading days of turnover that decide which shares count as most traded

_PRICE_COLUMNS = {
    "SYMBOL": "symbol",
    "SERIES": "series",
    "OPEN_PRICE": "open",
    "HIGH_PRICE": "high",
    "LOW_PRICE": "low",
    "CLOSE_PRICE": "close",
    "TTL_TRD_QNTY": "volume",
    "TURNOVER_LACS": "turnover",
}
_BONUS = re.compile(r"BONUS\D*?(\d+)\s*:\s*(\d+)")
_SPLIT = re.compile(r"SP(?:LIT|LT)\D*?(\d+(?:\.\d+)?)\D+?(\d+(?:\.\d+)?)")
_BREAK = re.compile(r"MERG|ARRANG|AMALG|CAP\w*\s*RED|RED\w*\s*(?:OF|IN)?\s*CAP|CONSOL|SPIN")


class HistoryError(RuntimeError):
    """Prices could not be downloaded or read. The text is safe to show."""


@dataclass(frozen=True, slots=True)
class Universe:
    """Adjusted daily bars of the most traded shares, on one shared list of trading days."""

    days: pd.DatetimeIndex
    shares: dict[str, DailyBars]
    positions: dict[str, Counts]  # each share's bars as positions in ``days``
    turnover: dict[str, Array]  # average of the days before, to choose between signals
    breaks: tuple[str, ...]  # where a share's history was cut in two, and why


# --------------------------------------------------------------------------- download


def download(folder: Path, first: date, last: date) -> int:
    """Fetch the days not stored yet. Returns how many trading days are stored in all."""
    folder.mkdir(parents=True, exist_ok=True)
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    # Weekends too: NSE has held special sessions on them.
    missing = [d for d in days if not _stored(folder, d).exists() and not _closed(folder, d)]
    headers = {"User-Agent": "Mozilla/5.0"}
    with httpx2.Client(headers=headers, timeout=30.0) as http:
        for name, address in (("renames.csv", RENAMES), ("funds.csv", FUNDS)):
            content = _get(http, address)
            if content is None:
                raise HistoryError(f"NSE's file {name} was not found")
            (folder / name).write_bytes(content)
        with ThreadPoolExecutor(PARALLEL) as pool:
            list(pool.map(lambda d: _fetch_day(http, folder, d, last), missing))
    return len(list(folder.glob("prices_*.csv.gz")))


def _stored(folder: Path, day: date) -> Path:
    return folder / f"prices_{day:%Y%m%d}.csv.gz"


def _closed(folder: Path, day: date) -> bool:
    return (folder / f"closed_{day:%Y%m%d}").exists()


def _fetch_day(http: httpx2.Client, folder: Path, day: date, last: date) -> None:
    content = _get(http, PRICES.format(day))
    prices = None if content is None else _read_prices(content, day)
    if prices is None:
        if day < last - timedelta(days=5):  # a recent file may only be late
            (folder / f"closed_{day:%Y%m%d}").touch()
        return
    archive = _get(http, ACTIONS.format(day))
    actions = None if archive is None else _read_actions(archive)
    if actions is None:
        log.warning("no list of corporate actions for %s", day)
    else:
        actions.to_csv(folder / f"actions_{day:%Y%m%d}.csv.gz", index=False)
    # Last, so that a day counts as stored only when all of it is.
    part = folder / f"prices_{day:%Y%m%d}.part"
    prices.to_csv(part, index=False, compression="gzip")
    part.replace(_stored(folder, day))


def _get(http: httpx2.Client, address: str) -> bytes | None:
    """The file, or None if there is none."""
    for attempt in range(ATTEMPTS):
        try:
            reply = http.get(address)
            if reply.status_code == 404:
                return None
            if reply.status_code == 200:
                return bytes(reply.content)
            problem = f"status {reply.status_code}"
        except httpx2.TransportError as exc:
            problem = type(exc).__name__
        time.sleep(2.0**attempt)
    raise HistoryError(f"NSE did not send {address.rsplit('/', 1)[-1]}: {problem}")


def _read_prices(content: bytes, day: date) -> pd.DataFrame | None:
    """None on a holiday: NSE then sends the file of the day before again."""
    if content.startswith(b"PK"):  # 8 August 2022 is an Excel workbook named .csv
        content = _workbook_as_csv(content, day)
    frame = pd.read_csv(io.BytesIO(content), skipinitialspace=True)
    frame.columns = frame.columns.str.strip()
    if not {"DATE1", *_PRICE_COLUMNS} <= set(frame.columns):
        raise HistoryError(f"NSE's price file for {day} has an unknown layout")
    dates = pd.to_datetime(frame["DATE1"].str.strip(), format="%d-%b-%Y", errors="coerce")
    if (dates != pd.Timestamp(day)).any():
        return None
    frame = frame[list(_PRICE_COLUMNS)].rename(columns=_PRICE_COLUMNS)
    frame["series"] = frame["series"].str.strip()
    return frame[frame["series"].isin(SERIES)]


def _workbook_as_csv(content: bytes, day: date) -> bytes:
    try:
        frame = pd.read_excel(io.BytesIO(content))
    except ImportError:
        raise HistoryError(
            f"NSE's prices for {day} are an Excel file; install with --extra graph to read it"
        ) from None
    dates = [c for c in frame.columns if str(c).strip() == "DATE1"]
    for column in dates:
        frame[column] = pd.to_datetime(frame[column]).dt.strftime("%d-%b-%Y")
    return frame.to_csv(index=False).encode()


def _read_actions(archive: bytes) -> pd.DataFrame | None:
    """None if the list is missing, empty or broken, as NSE's is on a few days."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            name = next(n for n in bundle.namelist() if n.lower().startswith("bc"))
            lines = bundle.read(name).decode("latin-1").splitlines()
    except (zipfile.BadZipFile, StopIteration):
        return None
    # The purpose comes last and can hold commas of its own, without quotes.
    rows = [[v.strip() for v in line.split(",", 9)] for line in lines if line.strip()]
    if not rows or not {"SERIES", "SYMBOL", "EX_DT", "PURPOSE"} <= set(rows[0]):
        return None
    frame = pd.DataFrame([row for row in rows[1:] if len(row) == len(rows[0])], columns=rows[0])
    frame = frame[frame["SERIES"].isin(SERIES)]
    dates = frame["EX_DT"]
    return pd.DataFrame(
        {
            "symbol": frame["SYMBOL"],
            # Written 28/10/2024 until 2024 or so, and 2024-10-28 since.
            "ex_date": pd.to_datetime(dates, format="%d/%m/%Y", errors="coerce").fillna(
                pd.to_datetime(dates, format="%Y-%m-%d", errors="coerce")
            ),
            "purpose": frame["PURPOSE"].str.upper(),
        }
    ).dropna()


# --------------------------------------------------------------------------- adjust


def price_factor(purpose: str) -> float | None:
    """What to multiply earlier prices by: 0.5 for a 1:1 bonus. None if it cannot be told."""
    if _BREAK.search(purpose):
        return None
    factor = 1.0
    if "BONUS" in purpose and not re.search(r"DEB|NCRPS|PREF", purpose):
        found = _BONUS.search(purpose)
        if not found:
            return None
        new, held = int(found[1]), int(found[2])
        factor *= held / (held + new)
    if "SPLT" in purpose or "SPLIT" in purpose:
        found = _SPLIT.search(purpose)
        if not found or float(found[1]) <= float(found[2]):
            return None
        factor *= float(found[2]) / float(found[1])
    return factor


def load(folder: Path, first: date, last: date, *, most_traded: int = 200) -> Universe:
    """Bars of every share that was among the ``most_traded`` at some month's start.

    The list is drawn up from the turnover before each month, so it holds shares that have since
    collapsed or left the exchange. Picking today's large companies would flatter every rule.
    """
    prices, actions = _stored_days(folder, first, last)
    changes = _renames(folder)
    prices["symbol"] = _rename(prices, changes)
    actions["symbol"] = _rename(actions, changes)
    funds = set(pd.read_csv(folder / "funds.csv", encoding="latin-1")["Symbol"].str.strip())
    prices = prices[~prices["symbol"].isin(funds)]
    # A share is on one series at a time; keep the busier row if a file has both.
    prices = prices.sort_values(["day", "symbol", "turnover"])
    prices = prices.drop_duplicates(["day", "symbol"], keep="last")
    days = pd.DatetimeIndex(np.sort(prices["day"].unique()))
    wide = prices.pivot(index="day", columns="symbol", values="turnover").reindex(days).fillna(0.0)
    average = wide.rolling(LOOK_BACK, min_periods=LOOK_BACK).mean().shift(1)
    month_day, days_left = month_places(days)
    # Ranks change on the first trading day of a month only.
    ranks = average.rank(axis=1, ascending=False)[month_day == 1].reindex(days).ffill()
    listed = (ranks <= most_traded) & (average > 0)

    by_share = {str(k): rows for k, rows in actions.groupby("symbol")}
    shares: dict[str, DailyBars] = {}
    positions: dict[str, Counts] = {}
    turnover: dict[str, Array] = {}
    breaks: list[str] = []
    wanted = prices[prices["symbol"].isin(listed.columns[listed.any()])]
    for symbol, rows in wanted.groupby("symbol"):
        rows = rows.set_index("day")
        at = np.asarray(days.get_indexer(pd.DatetimeIndex(rows.index)), dtype=np.int64)
        factors, cuts, notes = _changes(rows, days, by_share.get(str(symbol)))
        breaks += [f"{symbol} {note}" for note in notes]
        # Everything before a split is scaled to today's shares.
        later = np.concatenate((np.cumprod(factors[::-1])[::-1][1:], [1.0]))
        o, h, low, c = (rows[k].to_numpy(float) * later for k in ("open", "high", "low", "close"))
        bars = DailyBars(
            open=o,
            high=np.maximum.reduce([o, h, c]),
            low=np.minimum.reduce([o, low, c]),
            close=c,
            volume=rows["volume"].to_numpy(float) / later,
            may_enter=listed[symbol].to_numpy()[at],
            price_reset=factors != 1.0,
            month_day=month_day[at],
            days_left=days_left[at],
        )
        edges = [0, *cuts, len(rows)]
        for part, (a, b) in enumerate(pairwise(edges)):
            name = (
                str(symbol) if part == len(cuts) else f"{symbol} (before {days[int(at[b])].date()})"
            )
            shares[name] = DailyBars(*(getattr(bars, f)[a:b] for f in DailyBars.__slots__))
            positions[name] = at[a:b]
            turnover[name] = average[symbol].to_numpy()[at[a:b]]
    return Universe(days, shares, positions, turnover, tuple(breaks))


def month_places(days: pd.DatetimeIndex) -> tuple[Counts, Counts]:
    """Each day's number within its month, and how many trading days the month has left.

    The last month's end is not known yet, so its days left are -1.
    """
    month = pd.Series(np.asarray(days.year * 12 + days.month))
    number = month.groupby(month).cumcount().to_numpy() + 1
    left = month.groupby(month).cumcount(ascending=False).to_numpy().copy()
    left[month == month.iloc[-1]] = -1
    return np.asarray(number, dtype=np.int64), np.asarray(left, dtype=np.int64)


def _stored_days(folder: Path, first: date, last: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    files = {pd.Timestamp(path.name[7:15]): path for path in sorted(folder.glob("prices_*.csv.gz"))}
    files = {day: path for day, path in files.items() if first <= day.date() <= last}
    if not files:
        raise HistoryError(f"no NSE prices are stored from {first} to {last}")
    edges = [pd.Timestamp(first), *files, pd.Timestamp(last)]
    for earlier, later in pairwise(edges):
        if later - earlier > LONGEST_CLOSURE:
            raise HistoryError(
                f"no NSE prices are stored between {earlier.date()} and {later.date()}; "
                "run again without --offline to fetch them"
            )
    action_files = {
        day: path for day in files if (path := folder / f"actions_{day:%Y%m%d}.csv.gz").exists()
    }

    def read(item: tuple[pd.Timestamp, Path]) -> pd.DataFrame:
        return pd.read_csv(item[1]).assign(day=item[0])

    with ThreadPoolExecutor() as pool:
        prices = pd.concat(pool.map(read, files.items()), ignore_index=True)
        actions = pd.concat(pool.map(read, action_files.items()), ignore_index=True)
    actions["ex_date"] = pd.to_datetime(actions["ex_date"])
    return prices, actions


def _renames(folder: Path) -> list[tuple[str, str, pd.Timestamp]]:
    """(old symbol, new symbol, date), oldest first."""
    found = []
    for line in (folder / "renames.csv").read_text("latin-1").splitlines():
        parts = [p.strip() for p in line.rsplit(",", 3)]
        moment = pd.to_datetime(parts[-1], format="%d-%b-%Y", errors="coerce")
        if len(parts) == 4 and not pd.isna(moment):
            found.append((parts[1], parts[2], moment))
    return sorted(found, key=lambda change: change[2])


def _rename(frame: pd.DataFrame, changes: list[tuple[str, str, pd.Timestamp]]) -> list[str]:
    """Each row's symbol as it is today, so that a share keeps one history."""
    symbols, day = frame["symbol"].astype(str).to_numpy(dtype=object), frame["day"].to_numpy()
    codes, names = pd.factorize(symbols)
    known = {str(name): code for code, name in enumerate(names)}
    labels = [str(name) for name in names]
    for old, new, moment in changes:
        if old not in known:
            continue
        if new not in known:
            known[new] = len(labels)
            labels.append(new)
        codes[(codes == known[old]) & (day < moment.to_datetime64())] = known[new]
    return [labels[code] for code in codes.tolist()]


def _changes(
    rows: pd.DataFrame, days: pd.DatetimeIndex, actions: pd.DataFrame | None
) -> tuple[Array, list[int], list[str]]:
    """Per bar the split factor taking effect on it, and the bars where a new history starts."""
    index = pd.DatetimeIndex(rows.index)
    factors, cuts, notes = np.ones(len(rows)), set[int](), []
    if actions is not None:
        # An ex-date can be moved, so only lists from that day or the trading day before count.
        due = actions["ex_date"].to_numpy()
        day_before = days[np.maximum(days.searchsorted(pd.DatetimeIndex(due)) - 1, 0)]
        seen = actions["day"].to_numpy()
        current = actions[(seen == due) | (seen == day_before.to_numpy())]
        for ex_date, group in current.groupby("ex_date"):
            bar = int(index.searchsorted(pd.Timestamp(str(ex_date))))
            if not 0 < bar < len(rows):
                continue
            found = {price_factor(p) for p in group["purpose"]}
            if None in found:
                cuts.add(bar)
                notes.append(f"{index[bar].date()}: {', '.join(sorted(set(group['purpose'])))}")
            # The list repeats an action per series, sometimes worded differently. A bonus and a
            # split on one day are two actions, even when each halves the price.
            bonus = {price_factor(p) for p in group["purpose"] if "BONUS" in p}
            other = {price_factor(p) for p in group["purpose"] if "BONUS" not in p}
            for factor in [*(bonus - {None, 1.0}), *(other - {None, 1.0})]:
                factors[bar] *= factor or 1.0
    before = rows["close"].to_numpy(float)[:-1] * factors[1:]
    moves = rows["open"].to_numpy(float)[1:] / before - 1.0
    for bar in (np.flatnonzero(np.abs(moves) > MAX_OVERNIGHT_MOVE) + 1).tolist():
        if bar not in cuts:
            cuts.add(bar)
            notes.append(f"{index[bar].date()}: opened {moves[bar - 1]:+.0%}, no action listed")
    return factors, sorted(cuts), notes

"""Price adjustment, costs and statistics behind ``test-strategies``. No network."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from finlab_quant import nse_history
from finlab_quant.nse_history import (
    HistoryError,
    Universe,
    download,
    load,
    month_places,
    price_factor,
)
from finlab_quant.strategies import DailyBars, Trade
from finlab_quant.strategy_test import (
    account,
    likely_range,
    market_level,
    net_result,
    run_daily,
    summarise,
    verdict,
)


@pytest.mark.parametrize(
    ("purpose", "factor"),
    [
        ("BONUS 1:1", 0.5),
        ("BONUS 6:10", 0.625),
        ("FV SPLT FRM RS 5 TO RE 1", 0.2),
        ("FVSPLT FRM RS 10 TO RS 2", 0.2),
        ("FV SPLIT RS.10 TO RS.2", 0.2),
        ("INTERIM DIVIDEND", 1.0),
        ("BONUS 1:1/FVSPLT FRM RS 10 TO RS 5", 0.25),
        ("SCHEME OF ARRANGEMENT", None),
        ("DEMERGER", None),
        ("BONUS", None),
        ("SCH AGMT-BONUS NCRPS 4:1", 1.0),  # preference shares, not more of the same
    ],
)
def test_price_factor(purpose: str, factor: float | None) -> None:
    assert price_factor(purpose) == factor


def store(folder: Path, days: pd.DatetimeIndex, shares: dict[str, np.ndarray]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "renames.csv").write_text("Old Name, Limited,OLD,NEW,15-SEP-2025\n")
    (folder / "funds.csv").write_text("Symbol,Underlying\nGOLDBEES,Gold\n")
    for i, day in enumerate(days):
        rows = [
            {"symbol": name, "series": "EQ", "open": p[i], "high": p[i] * 1.01, "low": p[i] * 0.99,
             "close": p[i], "volume": 100, "turnover": 10.0}
            for name, p in shares.items()
            if np.isfinite(p[i])
        ]  # fmt: skip
        pd.DataFrame(rows).to_csv(folder / f"prices_{day:%Y%m%d}.csv.gz", index=False)
        none = pd.DataFrame(columns=["symbol", "ex_date", "purpose"])
        none.to_csv(folder / f"actions_{day:%Y%m%d}.csv.gz", index=False)


def announce(folder: Path, seen: pd.Timestamp, symbol: str, ex: pd.Timestamp, what: str) -> None:
    pd.DataFrame([{"symbol": symbol, "ex_date": ex, "purpose": what}]).to_csv(
        folder / f"actions_{seen:%Y%m%d}.csv.gz", index=False
    )


DAYS = pd.bdate_range("2025-01-01", periods=250)


def test_split_is_adjusted_and_a_postponed_one_is_not(tmp_path: Path) -> None:
    price = np.full(250, 100.0)
    price[200:] = 50.0
    store(tmp_path, DAYS, {"AAA": price, "GOLDBEES": price})
    announce(tmp_path, DAYS[150], "AAA", DAYS[160], "BONUS 1:1")  # moved afterwards
    announce(tmp_path, DAYS[200], "AAA", DAYS[200], "BONUS 1:1")
    universe = load(tmp_path, DAYS[0].date(), DAYS[-1].date())
    assert list(universe.shares) == ["AAA"]  # the fund is not a share
    bars = universe.shares["AAA"]
    assert np.allclose(bars.close, 50.0)
    assert np.flatnonzero(bars.price_reset).tolist() == [200]
    assert universe.breaks == ()


def test_bonus_and_split_on_one_day_both_count(tmp_path: Path) -> None:
    price = np.full(250, 100.0)
    price[200:] = 25.0
    store(tmp_path, DAYS, {"AAA": price})
    listed = ["BONUS 1:1", "FV SPLT FRM RS 4 TO RS 2", "BONUS 1:1"]  # one series repeated
    pd.DataFrame({"symbol": "AAA", "ex_date": DAYS[200], "purpose": listed}).to_csv(
        tmp_path / f"actions_{DAYS[200]:%Y%m%d}.csv.gz", index=False
    )
    universe = load(tmp_path, DAYS[0].date(), DAYS[-1].date())
    assert universe.breaks == ()
    assert np.allclose(universe.shares["AAA"].close, 25.0)


def test_demerger_and_unexplained_jump_cut_the_history(tmp_path: Path) -> None:
    demerged, jumped = np.full(250, 100.0), np.full(250, 100.0)
    demerged[180:], jumped[190:] = 90.0, 20.0
    store(tmp_path, DAYS, {"AAA": demerged, "BBB": jumped})
    announce(tmp_path, DAYS[179], "AAA", DAYS[180], "DEMERGER")
    universe = load(tmp_path, DAYS[0].date(), DAYS[-1].date())
    assert sorted(len(b) for b in universe.shares.values()) == [60, 70, 180, 190]
    assert len(universe.breaks) == 2
    assert all(np.ptp(b.close) == 0 for b in universe.shares.values())


def test_renamed_share_keeps_one_history(tmp_path: Path) -> None:
    old, new = np.full(250, 100.0), np.full(250, 100.0)
    change = int(DAYS.searchsorted(pd.Timestamp(2025, 9, 15)))
    old[change:], new[:change] = np.nan, np.nan
    store(tmp_path, DAYS, {"OLD": old, "NEW": new})
    universe = load(tmp_path, DAYS[0].date(), DAYS[-1].date())
    assert {name: len(b) for name, b in universe.shares.items()} == {"NEW": 250}


def test_list_uses_only_earlier_turnover(tmp_path: Path) -> None:
    store(tmp_path, DAYS, {"AAA": np.full(250, 100.0)})
    bars = load(tmp_path, DAYS[0].date(), DAYS[-1].date()).shares["AAA"]
    first = int(np.flatnonzero(bars.may_enter)[0])
    assert first >= nse_history.LOOK_BACK
    assert bars.month_day[first] == 1


def test_month_places() -> None:
    number, left = month_places(pd.bdate_range("2025-01-30", "2025-03-04"))
    assert number[:3].tolist() == [1, 2, 1]
    assert left[:2].tolist() == [1, 0]
    assert left[-2:].tolist() == [-1, -1]


def test_download_skips_what_is_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    header = (
        "SYMBOL, SERIES, DATE1, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, CLOSE_PRICE, "
        "TTL_TRD_QNTY, TURNOVER_LACS\n"
    )
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as bundle:
        bundle.writestr(
            "Bc020125.csv",
            "SERIES,SYMBOL,SECURITY,RECORD_DT,BC_STRT_DT,BC_END_DT,EX_DT,ND_STRT_DT,ND_END_DT,PURPOSE\n"
            "EQ,AAA,A Ltd,,,,03/01/2025,,,BONUS 1:1  \n"
            "EQ,BBB,B Ltd,,,,2025-01-06,,,INT DIV-RS 5, SPL DIV-RS\n",
        )
    asked = []

    def reply(_http: object, address: str) -> bytes | None:
        asked.append(address)
        if "bhavdata" in address:
            row = (
                "AAA, EQ, 02-Jan-2025, 1, 2, 1, 2, 5, 6\nBOND, GB, 02-Jan-2025, 1, 2, 1, 2, 5, 6\n"
            )
            return (header + row).encode() if "02012025" in address else None
        return packed.getvalue() if address.endswith(".zip") else b"Symbol\n"

    monkeypatch.setattr(nse_history, "_get", reply)
    span = (tmp_path, date(2025, 1, 1), date(2025, 1, 20))
    assert download(*span) == 1
    assert pd.read_csv(tmp_path / "prices_20250102.csv.gz")["symbol"].tolist() == ["AAA"]
    saved = pd.read_csv(tmp_path / "actions_20250102.csv.gz")
    assert saved["ex_date"].tolist() == ["2025-01-03", "2025-01-06"]
    assert saved["purpose"].tolist() == ["BONUS 1:1", "INT DIV-RS 5, SPL DIV-RS"]
    asked.clear()
    download(*span)
    assert not any("02012025" in a or "01012025" in a for a in asked)
    assert any("20012025" in a for a in asked)  # a recent day may only be late


def test_no_stored_prices_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(HistoryError, match="no NSE prices"):
        load(tmp_path, date(2025, 1, 1), date(2025, 2, 1))


def test_costs_depend_on_holding_overnight() -> None:
    assert net_result(Trade(5, 5, 100, 101, "close")) == pytest.approx(1 - 0.085 - 0.10)
    assert net_result(Trade(5, 6, 100, 101, "rule")) == pytest.approx(1 - 0.24 - 0.10)


def trades(nets: list[float], *, step: int = 1, share: str | None = None) -> pd.DataFrame:
    days = [DAYS[i * step] for i in range(len(nets))]
    return pd.DataFrame(
        {"strategy": "x", "share": [share or f"S{i}" for i in range(len(nets))],
         "entry_day": days, "exit_day": days, "entry_price": 100.0,
         "net": nets, "market": 0.0, "turnover": 1.0}
    )  # fmt: skip


def test_summary_of_known_trades() -> None:
    result = summarise(trades([2.0, -1.0, 2.0, -1.0], step=60))
    assert (result.trades, result.won) == (4, 50.0)
    assert (result.average_win, result.average_loss, result.average) == (2.0, -1.0, 0.5)
    assert result.low < 0.5 < result.high
    assert verdict(result) == "too few trades"


def test_many_trades_in_one_month_are_not_many_proofs() -> None:
    rng = np.random.default_rng(1)
    monthly = np.repeat(rng.normal(0, 1, 24), 50)
    months = np.repeat([f"m{i}" for i in range(24)], 50)
    _, low, high = likely_range(monthly, months)
    _, single_low, single_high = likely_range(monthly, np.arange(len(monthly)).astype(str))
    assert high - low > 5 * (single_high - single_low)


def one_share_each(prices: list[np.ndarray]) -> Universe:
    size = len(DAYS)
    ones = np.ones(size, dtype=bool)
    number, left = month_places(DAYS)
    shares = {
        f"S{i}": DailyBars(p, p, p, p, p, ones, ~ones, number, left) for i, p in enumerate(prices)
    }
    at = dict.fromkeys(shares, np.arange(size))
    return Universe(DAYS, shares, at, {name: np.ones(size) for name in shares}, ())


def test_account_holds_ten_at_most() -> None:
    same_day = trades([10.0] * 15)
    same_day["entry_day"] = same_day["exit_day"] = DAYS[0]
    result = account(same_day, one_share_each([np.full(250, 100.0)] * 15), DAYS)
    assert result.taken == 10
    assert result.value.iloc[-1] == pytest.approx(1.10)


def test_account_counts_a_fall_while_the_share_is_still_held() -> None:
    price = np.full(250, 100.0)
    price[10:20] = 60.0
    held = trades([5.0], share="S0")
    held["exit_day"] = DAYS[30]
    result = account(held, one_share_each([price]), DAYS)
    assert result.worst_fall == pytest.approx(-4.0)  # a tenth of the money fell by 40%
    assert result.value.iloc[-1] == pytest.approx(1.005)


def test_account_compounds() -> None:
    result = account(trades([10.0, 10.0]), one_share_each([np.full(250, 100.0)] * 2), DAYS)
    assert result.value.iloc[-1] == pytest.approx(1.01**2)


def test_unfinished_download_is_refused(tmp_path: Path) -> None:
    store(tmp_path, DAYS[:100].append(DAYS[120:]), {"AAA": np.full(250, 100.0)})
    with pytest.raises(HistoryError, match="run again"):
        load(tmp_path, DAYS[0].date(), DAYS[-1].date())
    with pytest.raises(HistoryError, match="run again"):
        load(tmp_path, DAYS[0].date(), date(2026, 6, 1))


def test_empty_or_broken_action_list_is_not_fatal() -> None:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as bundle:
        bundle.writestr("Bc240122.csv", "")
    assert nse_history._read_actions(packed.getvalue()) is None
    assert nse_history._read_actions(b"not a zip") is None


def test_turn_of_month_is_compared_with_ordinary_days() -> None:
    """Every share gains 1% on the last day of a month and nothing on other days."""
    price = 100 * np.cumprod(np.where(month_places(DAYS)[1] == 0, 1.01, 1.0))
    found = run_daily(one_share_each([price]))
    month_end = found[found["strategy"] == "Turn of the month"]
    assert np.allclose(month_end["net"], 1 - 0.24 - 0.10)
    assert month_end["market"].between(0.1, 0.3).all()  # four days' share of a month's 1%


def test_other_rules_are_compared_with_the_market_on_the_same_days() -> None:
    price = 100 * 1.002 ** np.arange(250.0)
    universe = one_share_each([price])
    opens, closes = market_level(universe)
    assert closes[-1] / closes[0] == pytest.approx(price[-1] / price[0])
    assert np.allclose(opens[1:], closes[1:])  # these shares move overnight only


def test_no_success_without_beating_the_market_in_both_halves() -> None:
    steady = trades([1.0, 0.8] * 60)
    assert verdict(summarise(steady)) == "held up"
    steady["market"] = np.where(steady["entry_day"] < DAYS[60], 0.0, 0.95)
    assert verdict(summarise(steady)) == "beat the market in one half"
    steady["market"] = np.nan
    assert verdict(summarise(steady)) == "no better than the market"


def test_prices_sent_as_a_workbook_are_read() -> None:
    pytest.importorskip("openpyxl")
    row = ["AAA", "EQ", pd.Timestamp(2022, 8, 8), 1, 2, 1, 2, 5, 6]
    columns = ["SYMBOL", " SERIES", " DATE1", " OPEN_PRICE", " HIGH_PRICE", " LOW_PRICE",
               " CLOSE_PRICE", " TTL_TRD_QNTY", " TURNOVER_LACS"]  # fmt: skip
    book = io.BytesIO()
    pd.DataFrame([row], columns=columns).to_excel(book, index=False)
    prices = nse_history._read_prices(book.getvalue(), date(2022, 8, 8))
    assert prices is not None
    assert prices[["symbol", "close"]].to_numpy().tolist() == [["AAA", 2]]

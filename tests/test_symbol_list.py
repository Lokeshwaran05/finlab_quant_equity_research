"""Built-in companies against NSE's own symbol list (EQUITY_L.csv)."""

from __future__ import annotations

import csv
from importlib import resources

import pytest

from finlab_quant.schemas import Company
from finlab_quant.sectors import Universe
from finlab_quant.security import Anonymizer

COMPANIES = Universe.load().all()


@pytest.fixture(scope="module")
def listed() -> dict[str, str]:
    path = resources.files("finlab_quant").joinpath("data/EQUITY_L.csv")
    rows = csv.DictReader(path.read_text("utf-8").splitlines())
    return {row["SYMBOL"]: row["NAME OF COMPANY"] for row in rows}


@pytest.mark.parametrize("company", COMPANIES, ids=lambda c: c.symbol)
def test_registered_name_is_masked_however_it_is_written(
    company: Company, listed: dict[str, str]
) -> None:
    masker = Anonymizer(COMPANIES)
    label = masker.label(company.ticker)
    name = listed[company.symbol]  # a KeyError means the ticker is not listed on NSE
    base = name.removesuffix(" Limited")
    spellings = {name, name.upper(), base, f"{base} Ltd", f"{base} Ltd."}
    spellings |= {s.replace("&", "and") for s in spellings}
    spellings |= {s.replace(" and ", " & ") for s in spellings}
    for spelling in spellings:
        masked = masker.mask(f"Shares of {spelling} rose")
        rest = masked.replace("Limited", "").replace("LIMITED", "").replace("Ltd.", "")
        assert rest.replace("Ltd", "").split() == ["Shares", "of", label, "rose"], spelling

"""Company universe and the sector -> indicator-profile registry."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import get_args

from .schemas import Company, Sector


@dataclass(frozen=True, slots=True)
class SectorProfile:
    """The only indicators computed for a sector, and the name used in idempotency keys."""

    indicators: tuple[str, ...]
    algo_strategy: str
    # Which computed value supplies the volatility unit for stops. ADX and Supertrend already
    # smooth the true range internally, so no profile has to compute ATR just for sizing.
    volatility_key: str


SECTOR_PROFILES: MappingProxyType[Sector, SectorProfile] = MappingProxyType(
    {
        "NIFTY_BANK": SectorProfile(
            ("VWAP", "BBANDS", "ATR", "OBV"), "BANK_VWAP_VOLATILITY_BREAKOUT", "ATR_14"
        ),
        "NIFTY_IT": SectorProfile(
            ("EMA", "MACD", "RSI", "ADX"), "IT_EMA_MACD_TREND_MOMENTUM", "ADX_ATR_14"
        ),
        "NIFTY_PHARMA": SectorProfile(
            ("RSI", "SUPERTREND", "ICHIMOKU"), "PHARMA_SUPERTREND_ICHIMOKU", "SUPERTREND_ATR_10"
        ),
        "NIFTY_FMCG": SectorProfile(
            ("RSI", "SUPERTREND", "DONCHIAN"), "FMCG_SUPERTREND_DONCHIAN", "SUPERTREND_ATR_10"
        ),
        # The brief names these two sectors without a profile; these are this project's choice.
        "NIFTY_ENERGY": SectorProfile(
            ("DONCHIAN", "ADX", "OBV"), "ENERGY_DONCHIAN_BREAKOUT", "ADX_ATR_14"
        ),
        "NIFTY_AUTO": SectorProfile(
            ("EMA", "ADX", "SUPERTREND"), "AUTO_EMA_SUPERTREND_TREND", "ADX_ATR_14"
        ),
    }
)
assert set(SECTOR_PROFILES) == set(get_args(Sector))

_UNIVERSE: dict[Sector, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    "NIFTY_IT": (
        ("INFY", "Infosys Limited", ("Infosys",)),
        ("TCS", "Tata Consultancy Services Limited", ("Tata Consultancy Services",)),
        ("WIPRO", "Wipro Limited", ("Wipro",)),
        ("HCLTECH", "HCL Technologies Limited", ("HCL Technologies", "HCL Tech")),
        ("TECHM", "Tech Mahindra Limited", ("Tech Mahindra",)),
        ("PERSISTENT", "Persistent Systems Limited", ("Persistent Systems",)),
        ("COFORGE", "Coforge Limited", ("Coforge",)),
        ("MPHASIS", "Mphasis Limited", ("Mphasis",)),
    ),
    "NIFTY_BANK": (
        ("HDFCBANK", "HDFC Bank Limited", ("HDFC Bank",)),
        ("ICICIBANK", "ICICI Bank Limited", ("ICICI Bank",)),
        ("SBIN", "State Bank of India", ("SBI",)),
        ("AXISBANK", "Axis Bank Limited", ("Axis Bank",)),
        ("KOTAKBANK", "Kotak Mahindra Bank Limited", ("Kotak Mahindra Bank", "Kotak Bank")),
        ("INDUSINDBK", "IndusInd Bank Limited", ("IndusInd Bank",)),
        ("BANKBARODA", "Bank of Baroda", ()),
    ),
    "NIFTY_PHARMA": (
        ("SUNPHARMA", "Sun Pharmaceutical Industries Limited", ("Sun Pharma",)),
        ("DRREDDY", "Dr. Reddy's Laboratories Limited", ("Dr. Reddy's", "Dr Reddys")),
        ("CIPLA", "Cipla Limited", ("Cipla",)),
        ("DIVISLAB", "Divi's Laboratories Limited", ("Divi's Laboratories", "Divi's")),
        ("LUPIN", "Lupin Limited", ("Lupin",)),
        ("AUROPHARMA", "Aurobindo Pharma Limited", ("Aurobindo Pharma", "Aurobindo")),
    ),
    "NIFTY_ENERGY": (
        ("RELIANCE", "Reliance Industries Limited", ("Reliance Industries",)),
        ("ONGC", "Oil and Natural Gas Corporation Limited", ("Oil and Natural Gas Corporation",)),
        ("NTPC", "NTPC Limited", ()),
        ("POWERGRID", "Power Grid Corporation of India Limited", ("Power Grid Corporation",)),
        ("BPCL", "Bharat Petroleum Corporation Limited", ("Bharat Petroleum",)),
        ("IOC", "Indian Oil Corporation Limited", ("Indian Oil",)),
        ("TATAPOWER", "Tata Power Company Limited", ("Tata Power",)),
        ("COALINDIA", "Coal India Limited", ("Coal India",)),
    ),
    "NIFTY_FMCG": (
        ("ITC", "ITC Limited", ()),
        ("HINDUNILVR", "Hindustan Unilever Limited", ("Hindustan Unilever", "HUL")),
        ("NESTLEIND", "Nestle India Limited", ("Nestle India", "Nestle")),
        ("BRITANNIA", "Britannia Industries Limited", ("Britannia Industries",)),
        ("DABUR", "Dabur India Limited", ("Dabur",)),
        ("MARICO", "Marico Limited", ("Marico",)),
    ),
    "NIFTY_AUTO": (
        ("MARUTI", "Maruti Suzuki India Limited", ("Maruti Suzuki",)),
        ("M&M", "Mahindra & Mahindra Limited", ("Mahindra & Mahindra", "Mahindra and Mahindra")),
        ("BAJAJ-AUTO", "Bajaj Auto Limited", ("Bajaj Auto",)),
        ("HEROMOTOCO", "Hero MotoCorp Limited", ("Hero MotoCorp",)),
        ("EICHERMOT", "Eicher Motors Limited", ("Eicher Motors", "Royal Enfield")),
        ("TVSMOTOR", "TVS Motor Company Limited", ("TVS Motor",)),
    ),
}


class UnknownTickerError(LookupError):
    """The ticker has no sector mapping, so no indicator profile applies."""


class Universe:
    def __init__(self, companies: dict[str, Company]) -> None:
        self._by_ticker = companies

    @classmethod
    def load(cls, extra_file: Path | None = None) -> Universe:
        """Built-in large caps plus an optional JSON list of ``Company`` objects."""
        companies = {
            f"NSE:{symbol}": Company(
                ticker=f"NSE:{symbol}", company_name=name, sector=sector, aliases=aliases
            )
            for sector, members in _UNIVERSE.items()
            for symbol, name, aliases in members
        }
        if extra_file is not None:
            for entry in json.loads(extra_file.read_text("utf-8")):
                company = Company.model_validate_json(json.dumps(entry))
                companies[company.ticker] = company
        return cls(companies)

    def get(self, ticker: str) -> Company:
        if ticker in self._by_ticker:
            return self._by_ticker[ticker]
        exchange, _, symbol = ticker.partition(":")
        nse_listing = self._by_ticker.get(f"NSE:{symbol}")
        if exchange == "BSE" and nse_listing is not None:
            return Company.model_validate({**nse_listing.model_dump(), "ticker": ticker})
        raise UnknownTickerError(f"{ticker} is not in the universe; add it to UNIVERSE_FILE")

    def all(self) -> list[Company]:
        return list(self._by_ticker.values())

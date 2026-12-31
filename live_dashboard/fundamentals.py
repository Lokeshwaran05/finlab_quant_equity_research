"""Fundamentals from Tickertape, judged by fixed thresholds. Missing values stay None."""

from __future__ import annotations

import math
from typing import Any

from finlab_quant.config import Settings

from .mcp_tools import TICKERTAPE_SCREEN, Tools
from .models import Check, Fundamentals, FundamentalView, Kind, Quality, Verdict
from .tickertape import resolve_sids

# Our name: Tickertape's screener field. It has no GNPA or NIM, so lenders stay "Incomplete".
# ROCE is EBIT / (total assets - current liabilities), and the pledge is the share of all shares.
SCREENER_FIELDS = {
    "pe": "ttmPe",
    "roce": "roce",
    "debt_to_equity": "dbtEqt",
    "roe": "roe",
    "promoter_pledge": "promShrPled",
    "sector_pe": "indpe",
}
LABELS = {
    "pe": "P/E",
    "sector_pe": "sector P/E",
    "roce": "ROCE",
    "debt_to_equity": "debt/equity",
    "roe": "ROE",
    "gnpa": "GNPA",
    "nim": "NIM",
}
REQUIRED: dict[Kind, tuple[str, ...]] = {
    "COMPANY": ("pe", "sector_pe", "roce", "debt_to_equity", "roe"),
    "BANK": ("pe", "sector_pe", "roe", "gnpa", "nim"),
    "NBFC": ("pe", "sector_pe", "roe", "gnpa", "nim"),
    "OTHER_FINANCIAL": ("pe", "sector_pe", "roe"),
}

PE_NEUTRAL_MULTIPLE = 1.15  # up to 15% above the sector is still neutral
ROCE_GOOD, ROCE_NEUTRAL = 15.0, 10.0
DEBT_GOOD, DEBT_NEUTRAL = 0.5, 1.5
ROE_GOOD, ROE_NEUTRAL = 15.0, 10.0
LENDER_ROE_GOOD, LENDER_ROE_NEUTRAL = 12.0, 8.0
PLEDGE_LOW, PLEDGE_HIGH = 5.0, 20.0
GNPA_GOOD, GNPA_NEUTRAL = 2.0, 4.0
NIM_GOOD, NIM_NEUTRAL = 3.0, 2.5


def _number(value: Any) -> float | None:
    if isinstance(value, str):
        value = value.strip().removesuffix("%").replace(",", "")
    elif isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


async def read_fundamentals(tools: Tools, symbol: str, settings: Settings) -> Fundamentals:
    """Tickertape's latest figures for one stock. Anything it does not give stays None."""
    if not tools.available("tickertape"):
        return Fundamentals()
    sid = (await resolve_sids(tools, [symbol])).get(symbol)
    if sid is None:
        return Fundamentals()
    arguments = {"sids": [sid], "project": list(SCREENER_FIELDS.values()), "match": "{}"}
    reply = await tools.call("tickertape", TICKERTAPE_SCREEN, arguments)
    results = reply.get("results") if isinstance(reply, dict) else None
    metrics: Any = {}
    for result in results if isinstance(results, list) else []:
        if isinstance(result, dict) and result.get("sid") == sid:
            metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        return Fundamentals()
    values = {name: _number(metrics.get(field)) for name, field in SCREENER_FIELDS.items()}
    found = any(value is not None for value in values.values())
    return Fundamentals.model_validate({**values, "source": "Tickertape" if found else None})


def _rank(value: float, good: float, neutral: float, *, higher_is_better: bool) -> Quality:
    sign = 1.0 if higher_is_better else -1.0
    if sign * value >= sign * good:
        return "good"
    return "neutral" if sign * value >= sign * neutral else "bad"


def _pe_check(pe: float, sector_pe: float | None) -> Check | None:
    if pe <= 0:
        return Check(metric="P/E", quality="bad", text=f"loss-making (P/E {pe:.1f})")
    if sector_pe is None or sector_pe <= 0:
        return None
    quality: Quality = "bad"
    words = "well above"
    if pe <= sector_pe:
        quality, words = "good", "at or below"
    elif pe <= sector_pe * PE_NEUTRAL_MULTIPLE:
        quality, words = "neutral", "slightly above"
    return Check(
        metric="P/E", quality=quality, text=f"P/E {pe:.1f} is {words} its sector's {sector_pe:.1f}"
    )


def _debt_check(debt: float) -> Check:
    if debt < 0:
        return Check(metric="Debt/Equity", quality="bad", text=f"equity is negative ({debt:.2f})")
    quality = _rank(debt, DEBT_GOOD, DEBT_NEUTRAL, higher_is_better=False)
    word = {"good": "low", "neutral": "moderate", "bad": "high"}[quality]
    return Check(metric="Debt/Equity", quality=quality, text=f"debt/equity {debt:.2f} is {word}")


def _level_check(metric: str, text: str, value: float, good: float, neutral: float) -> Check:
    """A metric where higher is better."""
    quality = _rank(value, good, neutral, higher_is_better=True)
    word = {"good": "strong", "neutral": "fair", "bad": "weak"}[quality]
    return Check(metric=metric, quality=quality, text=f"{text} is {word}")


def _pledge_check(pledge: float) -> Check:
    quality: Quality = "bad" if pledge > PLEDGE_HIGH else "neutral"
    word = "high" if pledge > PLEDGE_HIGH else "low" if pledge <= PLEDGE_LOW else "worth watching"
    return Check(
        metric="Promoter pledge", quality=quality, text=f"promoter pledge {pledge:.1f}% is {word}"
    )


def judge(kind: Kind, f: Fundamentals, sector_pe: float | None) -> FundamentalView:
    lender = kind in ("BANK", "NBFC")
    checks: list[Check] = []
    if f.pe is not None and (pe := _pe_check(f.pe, sector_pe)):
        checks.append(pe)
    if kind == "COMPANY":
        if f.roce is not None:
            text = f"ROCE {f.roce:.1f}%"
            checks.append(_level_check("ROCE", text, f.roce, ROCE_GOOD, ROCE_NEUTRAL))
        if f.debt_to_equity is not None:
            checks.append(_debt_check(f.debt_to_equity))
    if f.roe is not None:
        good, neutral = (LENDER_ROE_GOOD, LENDER_ROE_NEUTRAL) if lender else (ROE_GOOD, ROE_NEUTRAL)
        checks.append(_level_check("ROE", f"ROE {f.roe:.1f}%", f.roe, good, neutral))
    if lender:
        if f.gnpa is not None:
            quality = _rank(f.gnpa, GNPA_GOOD, GNPA_NEUTRAL, higher_is_better=False)
            word = {"good": "low", "neutral": "moderate", "bad": "high"}[quality]
            text = f"bad loans (GNPA {f.gnpa:.2f}%) are {word}"
            checks.append(Check(metric="GNPA", quality=quality, text=text))
        if f.nim is not None:
            checks.append(_level_check("NIM", f"NIM {f.nim:.2f}%", f.nim, NIM_GOOD, NIM_NEUTRAL))
    if f.promoter_pledge is not None:
        checks.append(_pledge_check(f.promoter_pledge))

    values = {**f.model_dump(), "sector_pe": sector_pe}
    missing = tuple(LABELS[name] for name in REQUIRED[kind] if values[name] is None)
    good_count = sum(c.quality == "good" for c in checks)
    bad_count = sum(c.quality == "bad" for c in checks)
    points = good_count - bad_count
    verdict: Verdict = "Mixed"
    if missing:
        verdict = "Incomplete"
    elif points >= 2 and bad_count <= 1:
        verdict = "Good"
    elif points <= -1:
        verdict = "Weak"
    return FundamentalView(verdict=verdict, checks=tuple(checks), missing=missing)

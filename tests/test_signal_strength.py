"""The Strong/Weak percentage: a summary of the indicator signals."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from conftest import make_request, rising_bars
from rich.console import Console

from finlab_quant.indicators import compute_profile, signal_strength
from finlab_quant.render import approval_panel, slack_message
from finlab_quant.sectors import SECTOR_PROFILES


def test_worked_example() -> None:
    strength = signal_strength([1.0, -0.5813, -0.3644, -1.0])
    assert strength.text == "Weak bearish, 24%, 3 of 4 indicators agree"
    assert (strength.direction, strength.label) == ("Bearish", "Weak")


@pytest.mark.parametrize(
    ("score", "label", "percent"),
    [
        (0.0, "Neutral", 0),
        (0.199, "Neutral", 19),  # rounding alone would show 20 beside "Neutral"
        (0.2, "Weak", 20),
        (0.499, "Weak", 49),
        (0.5, "Strong", 50),
        (1.0, "Strong", 100),
    ],
)
def test_bands(score: float, label: str, percent: int) -> None:
    for sign in (1.0, -1.0):
        strength = signal_strength([sign * score])
        assert (strength.label, strength.percent) == (label, percent)


def test_floating_point_does_not_drop_a_band() -> None:
    assert signal_strength([0.3, 0.3, 0.0]).label == "Weak"  # the mean is 0.19999999999999998


def test_numpy_signals_are_accepted() -> None:
    assert signal_strength([np.float64(0.9), np.float64(-0.1)]).agreeing == 1


def test_neutral_has_no_direction() -> None:
    strength = signal_strength([1.0, -1.0])
    assert (strength.direction, strength.agreeing, strength.text) == ("Neutral", 0, "Neutral, 0%")


@pytest.mark.parametrize("sector", sorted(SECTOR_PROFILES))
def test_strength_follows_the_composite(sector: Any) -> None:
    report = compute_profile("NSE:X", sector, rising_bars())
    strength = signal_strength(report.signals.values())
    assert strength.total == len(report.signals)
    assert strength.percent == pytest.approx(abs(report.composite_score) * 100, abs=1)


def test_the_approver_sees_it_on_screen_and_in_slack() -> None:
    request = make_request()  # its only signal is RSI +0.5
    console = Console(width=120, record=True)
    console.print(approval_panel(request))
    expected = "Strong bullish, 50%"
    assert expected in console.export_text()
    assert f"Indicator lean: {expected}" in str(slack_message(request))

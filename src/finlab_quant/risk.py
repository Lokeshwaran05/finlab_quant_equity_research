"""Deterministic risk engine: position bounds, pre-trade checks and the global kill switch."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from .audit import AuditTrail
from .config import Settings
from .groups import GroupTableError, load_memberships
from .market_calendar import CalendarUnavailableError, MarketCalendar, now_ist
from .schemas import (
    Decision,
    ExecutionBounds,
    ExecutionMode,
    InstrumentSnapshot,
    RiskCheck,
    RiskReport,
)
from .store import StateStore


def round_to_tick(price: float, tick: float, *, up: bool) -> float:
    """Snap to the exchange tick grid in decimal, so 0.05 steps carry no binary drift."""
    step = Decimal(str(tick))
    units = (Decimal(str(price)) / step).to_integral_value(ROUND_CEILING if up else ROUND_FLOOR)
    return float(units * step)


def compute_bounds(
    decision: Decision, snapshot: InstrumentSnapshot, volatility: float, settings: Settings
) -> ExecutionBounds:
    """Entry zone, stop, target and size from volatility. Losses are sized on the worst fill."""
    price, tick = snapshot.last_price, snapshot.tick_size
    if decision == "HOLD":
        return ExecutionBounds(
            entry_zone=(price, price), stop_loss=price, target_price=price, quantity=0
        )
    direction = 1.0 if decision == "BUY" else -1.0
    # The zone leans towards a pullback: a quarter unit better, a tenth of a unit worse.
    edges = (price - direction * 0.25 * volatility, price + direction * 0.10 * volatility)
    low = round_to_tick(min(edges), tick, up=False)
    high = round_to_tick(max(edges), tick, up=True)
    best_fill, worst_fill = (low, high) if decision == "BUY" else (high, low)
    stop = round_to_tick(
        best_fill - direction * settings.stop_volatility_multiple * volatility,
        tick,
        up=decision == "SELL",
    )
    risk_per_share = abs(worst_fill - stop)
    target = round_to_tick(
        worst_fill + direction * settings.target_reward_risk * risk_per_share,
        tick,
        up=decision == "BUY",
    )
    risk_budget = settings.trading_capital_inr * settings.risk_per_trade_pct / 100.0
    quantity = math.floor(
        min(risk_budget / risk_per_share, settings.max_capital_per_trade_inr / high)
    )
    return ExecutionBounds(
        entry_zone=(low, high), stop_loss=stop, target_price=max(target, 0.0), quantity=quantity
    )


class KillSwitch:
    """Global halt on new proposals and entries. Persists until a human resets it.

    It deliberately does not block exits: refusing a stop-loss would add risk, not remove it.
    """

    def __init__(self, store: StateStore, audit: AuditTrail) -> None:
        self._store = store
        self._audit = audit

    @property
    def reason(self) -> str | None:
        row = self._store.one("SELECT reason FROM kill_switch WHERE id = 1")
        return row["reason"] if row else None

    @property
    def tripped(self) -> bool:
        return self.reason is not None

    def trip(self, reason: str) -> None:
        inserted = self._store.run(
            "INSERT OR IGNORE INTO kill_switch (id, reason, tripped_at) VALUES (1, ?, ?)",
            reason,
            now_ist().isoformat(),
        )
        if inserted:
            self._audit.append("KILL_SWITCH_TRIPPED", "GLOBAL", {"reason": reason})

    def reset(self, approver_id: str) -> None:
        """Callers must have authenticated ``approver_id`` first."""
        reason = self.reason
        if reason is not None:
            self._audit.append(
                "KILL_SWITCH_RESET", "GLOBAL", {"approver_id": approver_id, "was": reason}
            )
            self._store.run("DELETE FROM kill_switch")


class RiskEngine:
    def __init__(
        self, settings: Settings, calendar: MarketCalendar, kill_switch: KillSwitch
    ) -> None:
        self.settings = settings
        self.calendar = calendar
        self.kill_switch = kill_switch

    def check_drawdown(self, day_pnl: float) -> RiskCheck:
        """Trips the kill switch when today's loss reaches the limit."""
        loss_pct = max(0.0, -day_pnl) / self.settings.trading_capital_inr * 100.0
        limit = self.settings.max_daily_drawdown_pct
        breached = loss_pct >= limit
        detail = f"day P&L INR {day_pnl:,.2f} is a {loss_pct:.2f}% drawdown (limit {limit:.2f}%)"
        if breached:
            self.kill_switch.trip(f"MAX_DAILY_DRAWDOWN_PCT breached: {detail}")
        return RiskCheck(name="DAILY_DRAWDOWN", passed=not breached, detail=detail)

    def evaluate(
        self,
        *,
        mode: ExecutionMode,
        decision: Decision,
        bounds: ExecutionBounds,
        snapshot: InstrumentSnapshot,
        day_pnl: float,
        moment: datetime,
        exposure: Mapping[str, float],
    ) -> RiskReport:
        """``exposure`` is the capital in other open or approved trades, by ticker."""
        checks = [self.check_drawdown(day_pnl), self._check_session(mode, moment)]
        if decision != "HOLD":
            checks += [
                self._check_circuits(bounds, snapshot),
                self._check_capital(bounds),
                self._check_geometry(decision, bounds),
                self._check_group(bounds, snapshot.ticker, exposure, moment),
            ]
        reason = self.kill_switch.reason
        checks.insert(
            0,
            RiskCheck(name="KILL_SWITCH", passed=reason is None, detail=reason or "not tripped"),
        )
        return RiskReport(
            checks=tuple(checks),
            passed=all(check.passed for check in checks),
            kill_switch_tripped=reason is not None,
            evaluated_at=moment,
        )

    def _check_session(self, mode: ExecutionMode, moment: datetime) -> RiskCheck:
        try:
            is_open = self.calendar.is_open(moment)
            detail = "exchange session is open" if is_open else "outside the exchange session"
        except CalendarUnavailableError as exc:
            # Replayed bars prove the exchange traded that day; live modes must not assume so.
            in_hours = self.calendar.open_time <= moment.time() < self.calendar.close_time
            is_open = mode == "BACKTEST" and in_hours and moment.weekday() < 5
            detail = str(exc)
        if is_open and moment.time() >= self.settings.entry_cutoff:
            is_open, detail = False, f"after the {self.settings.entry_cutoff:%H:%M} entry cut-off"
        return RiskCheck(
            name="MARKET_HOURS", passed=is_open, detail=f"{moment:%Y-%m-%d %H:%M} IST: {detail}"
        )

    @staticmethod
    def _check_circuits(bounds: ExecutionBounds, snapshot: InstrumentSnapshot) -> RiskCheck:
        floor, ceiling = snapshot.lower_circuit, snapshot.upper_circuit
        levels = (*bounds.entry_zone, bounds.stop_loss, bounds.target_price)
        inside = all(floor < level < ceiling for level in levels)
        not_locked = floor < snapshot.last_price < ceiling
        return RiskCheck(
            name="CIRCUIT_LIMITS",
            passed=inside and not_locked,
            detail=f"levels {min(levels):.2f}-{max(levels):.2f}, band {floor:.2f}-{ceiling:.2f}",
        )

    def _check_capital(self, bounds: ExecutionBounds) -> RiskCheck:
        notional = bounds.quantity * bounds.entry_zone[1]
        limit = self.settings.max_capital_per_trade_inr
        return RiskCheck(
            name="MAX_CAPITAL_PER_TRADE",
            passed=0 < notional <= limit,
            detail=f"INR {notional:,.2f} of INR {limit:,.2f}",
        )

    def _check_group(
        self,
        bounds: ExecutionBounds,
        ticker: str,
        exposure: Mapping[str, float],
        moment: datetime,
    ) -> RiskCheck:
        """Caps the capital in one business group. Longs and shorts add up; they do not net."""

        def result(passed: bool, detail: str, *, warning: bool = False) -> RiskCheck:
            return RiskCheck(name="MAX_GROUP", passed=passed, detail=detail, warning=warning)

        try:
            table = load_memberships(self.settings.group_table)
        except GroupTableError as exc:
            return result(False, str(exc))
        if table is None:
            return result(True, "group unknown: no group table exported", warning=True)
        groups: dict[str, set[str]] = {}
        for row in table:
            if row.since <= moment.date():
                groups.setdefault(row.symbol, set()).add(row.group)

        def groups_of(name: str) -> set[str]:
            return groups.get(name.split(":", 1)[-1], set())

        own = groups_of(ticker)
        if not own:
            return result(True, "group unknown: not in the exported table", warning=True)
        limit = self.settings.max_group_exposure_pct
        parts, passed = [], True
        for group in sorted(own):
            held = sum(value for other, value in exposure.items() if group in groups_of(other))
            total = held + bounds.quantity * bounds.entry_zone[1]
            pct = total / self.settings.trading_capital_inr * 100.0
            passed = passed and pct <= limit + 1e-9
            parts.append(f"{group}: INR {total:,.2f} is {pct:.2f}% of capital (limit {limit:.2f}%)")
        unknown = sorted(t for t in exposure if not groups_of(t))
        if unknown:
            parts.append(f"group unknown for open {', '.join(unknown)}")
        return result(passed, "; ".join(parts), warning=bool(unknown))

    def _check_geometry(self, decision: Decision, bounds: ExecutionBounds) -> RiskCheck:
        low, high = bounds.entry_zone
        if decision == "BUY":
            ordered = bounds.stop_loss < low <= high < bounds.target_price
            risk, reward = high - bounds.stop_loss, bounds.target_price - high
        else:
            ordered = bounds.target_price < low <= high < bounds.stop_loss
            risk, reward = bounds.stop_loss - low, low - bounds.target_price
        ratio = reward / risk if risk > 0 else 0.0
        return RiskCheck(
            name="TRADE_GEOMETRY",
            passed=ordered and ratio >= self.settings.min_reward_risk - 1e-9,
            detail=f"reward:risk {ratio:.2f} (minimum {self.settings.min_reward_risk:.2f})",
        )

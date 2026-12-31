"""Made-up paper trades for mock mode. The same day always gives the same trades.

The mix is deliberately unflattering: most trades reach neither level in one day, stops are hit
more often than targets, and charges are taken from every exit.
"""

from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta

from finlab_quant.config import Settings
from finlab_quant.market_calendar import IST, CalendarUnavailableError, MarketCalendar

from .mock import STOCKS
from .models import ExitReason, PaperTrade, TrackedStock, TradeStatus
from .technicals import trade_levels
from .trades import Session, close_trade

SESSIONS = 36  # about seven weeks
_PER_DAY = (2, 3, 1, 2, 2, 1, 3, 2, 2)
_BASE_PRICES = {
    "INFY": 1_500.0,
    "TCS": 3_200.0,
    "WIPRO": 260.0,
    "HDFCBANK": 800.0,
    "BAJFINANCE": 900.0,
    "SUNPHARMA": 1_700.0,
    "TATASTEEL": 150.0,
    "MARUTI": 12_000.0,
    "HEROMOTOCO": 5_000.0,
}
# Today's trades follow the buy setups that the mock scan finds, as live ones follow a live scan.
TODAY_SETUPS = ("INFY", "MARUTI", "TATASTEEL")
_NEWS = (
    "Order win from a new client",
    "Credit rating upgrade",
    "Product approval from a regulator",
    "Capacity addition at a plant",
    "Quarterly profit up on higher sales",
    "Share buyback approved by the board",
)
_OUTCOMES: tuple[TradeStatus, ...] = ("Target hit", "Stop hit", "Closed at close", "Not entered")
_WEIGHTS = (13, 23, 56, 8)


def _past_sessions(today: date, calendar: MarketCalendar) -> list[date]:
    days: list[date] = []
    day = today
    for _ in range(SESSIONS * 3):
        day -= timedelta(days=1)
        try:
            if calendar.is_trading_day(day):
                days.append(day)
        except CalendarUnavailableError:
            break
        if len(days) == SESSIONS:
            break
    return days[::-1]


def _waiting(
    rng: random.Random, stock: TrackedStock, day: date, scanned_at: datetime, settings: Settings
) -> PaperTrade | None:
    anchor = round(_BASE_PRICES.get(stock.symbol, 1_000.0) * rng.uniform(0.92, 1.08), 1)
    levels = trade_levels(anchor, anchor * rng.uniform(0.012, 0.022), settings)
    if levels is None or levels.quantity == 0:
        return None
    return PaperTrade(
        id=f"{day.isoformat()}:{stock.symbol}",
        mode="mock",
        symbol=stock.symbol,
        name=stock.name,
        sector=stock.sector,
        kind=stock.kind,
        signal_summary=f"{rng.choice(_NEWS)} (sample)",
        scan_run_id=f"sample-{day.isoformat()}",
        scan_date=day,
        scanned_at=scanned_at,
        levels=levels,
        quantity=levels.quantity,
    )


def _entered(rng: random.Random, trade: PaperTrade, at: datetime) -> PaperTrade:
    price = round(rng.uniform(trade.levels.buy_low, trade.levels.buy_high), 2)
    return trade.model_copy(update={"status": "Open", "entry_price": price, "entry_time": at})


def _finished(
    rng: random.Random, trade: PaperTrade, session: Session, cost_bps: float
) -> PaperTrade:
    outcome = rng.choices(_OUTCOMES, _WEIGHTS)[0]
    if outcome == "Not entered":
        return trade.model_copy(update={"status": outcome})
    start = session.start(trade.scan_date)
    # Entries cluster in the morning.
    entry = start + timedelta(minutes=1 + int(rng.betavariate(1.1, 2.2) * 330))
    trade = _entered(rng, trade, entry)
    end = session.end(trade.scan_date)
    levels = trade.levels
    reason: ExitReason
    if outcome == "Closed at close":
        assert trade.entry_price is not None
        move = rng.gauss(0.0, 0.35) * (levels.target - levels.stop) / 3
        low, high = levels.stop + 0.05, levels.target - 0.05
        price = round(min(max(trade.entry_price + move, low), high), 2)
        reason, at = "close", end
    else:
        price, reason = (
            (levels.target, "target") if outcome == "Target hit" else (levels.stop, "stop")
        )
        left = int((end - entry).total_seconds() // 60)
        at = entry + timedelta(minutes=rng.randint(min(10, left - 1), left - 1))
    return close_trade(trade, outcome, reason, price, at, cost_bps)


def mock_trades(
    settings: Settings, now: datetime, calendar: MarketCalendar | None = None
) -> list[PaperTrade]:
    calendar = calendar or MarketCalendar()
    session = Session(settings.market_open, settings.market_close)
    now = now.astimezone(IST)
    today = now.date()
    trades: list[PaperTrade] = []
    for day in _past_sessions(today, calendar):
        rng = random.Random(day.toordinal())  # noqa: S311 - sample data
        scanned_at = datetime.combine(day, time(8, 55), IST)
        for stock in rng.sample(STOCKS, _PER_DAY[day.toordinal() % len(_PER_DAY)]):
            if trade := _waiting(rng, stock, day, scanned_at, settings):
                trades.append(_finished(rng, trade, session, settings.sim_cost_bps_per_side))
    try:
        trading_today = calendar.is_trading_day(today)
    except CalendarUnavailableError:
        trading_today = False
    if trading_today:
        rng = random.Random(today.toordinal())  # noqa: S311
        scanned_at = min(datetime.combine(today, time(8, 55), IST), now)
        entry = session.start(today) + timedelta(minutes=12)
        setups = [stock for stock in STOCKS if stock.symbol in TODAY_SETUPS]
        for number, stock in enumerate(setups):
            if trade := _waiting(rng, stock, today, scanned_at, settings):
                opened = number == 0 and now >= entry
                trades.append(_entered(rng, trade, entry) if opened else trade)
    return trades

"""Market data behind one interface: point-in-time history for backtests, Kite for the rest."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import AsyncGenerator, Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from .config import BarInterval
from .indicators import BAR_COLUMNS, InsufficientDataError
from .market_calendar import IST, now_ist
from .risk import round_to_tick
from .schemas import Heartbeat, InstrumentSnapshot, Side, Tick

log = logging.getLogger(__name__)
MarketEvent = Tick | Heartbeat

INTERVAL_LENGTH: Mapping[BarInterval, timedelta] = {
    "5minute": timedelta(minutes=5),
    "15minute": timedelta(minutes=15),
    "60minute": timedelta(minutes=60),
}


class MarketDataSource(Protocol):
    def now(self) -> datetime: ...

    async def history(self, ticker: str) -> pd.DataFrame:
        """Completed OHLCV bars only, indexed by IST bar-start time."""
        ...

    async def snapshot(self, ticker: str) -> InstrumentSnapshot: ...

    def ticks(self, ticker: str, side: Side) -> AsyncGenerator[MarketEvent, None]: ...


def completed_bars(frame: pd.DataFrame, interval: BarInterval, as_of: datetime) -> pd.DataFrame:
    """Drop bars still forming at ``as_of``.

    Bars are stamped with their start, so the 10:00 bar holds prices up to 10:15. Filtering on
    the stamp alone would leak up to one bar of the future.
    """
    ends = pd.DatetimeIndex(frame.index) + INTERVAL_LENGTH[interval]
    return frame.loc[ends <= pd.Timestamp(as_of)]


# --------------------------------------------------------------------------- historical


def nse_tick_size(price: float) -> float:
    """NSE cash-market tick by price band, for simulation. Live modes use Kite's own value."""
    bands = ((250, 0.01), (1_000, 0.05), (5_000, 0.10), (10_000, 0.50), (20_000, 1.0))
    return next((tick for ceiling, tick in bands if price < ceiling), 5.0)


class HistoricalDataSource:
    """Replays stored bars (or recorded ticks) without exposing anything after ``as_of``."""

    def __init__(
        self,
        frames: Mapping[str, pd.DataFrame],
        *,
        as_of: datetime,
        interval: BarInterval,
        ticks: Mapping[str, list[tuple[datetime, float]]] | None = None,
        price_band_pct: float = 10.0,
    ) -> None:
        if as_of.tzinfo is None:
            raise ValueError("as_of must be timezone-aware")
        self._frames = dict(frames)
        self._ticks = dict(ticks or {})
        self._as_of = as_of.astimezone(IST)
        self._interval = interval
        self._band = price_band_pct / 100.0

    @classmethod
    def from_directory(
        cls, directory: Path, tickers: list[str], *, as_of: datetime, interval: BarInterval
    ) -> HistoricalDataSource:
        """Reads ``NSE_INFY.csv`` (timestamp,open,high,low,close,volume) and, when present,
        ``NSE_INFY.ticks.csv`` (timestamp,last_price)."""
        frames, ticks = {}, {}
        for ticker in tickers:
            stem = ticker.replace(":", "_")
            bars_path, ticks_path = directory / f"{stem}.csv", directory / f"{stem}.ticks.csv"
            if bars_path.exists():
                frames[ticker] = _read_timed_csv(bars_path)
            if ticks_path.exists():
                recorded = _read_timed_csv(ticks_path)
                moments = pd.DatetimeIndex(recorded.index).to_pydatetime()
                ticks[ticker] = list(
                    zip(moments, recorded["last_price"].astype(float).tolist(), strict=True)
                )
        return cls(frames, as_of=as_of, interval=interval, ticks=ticks)

    def now(self) -> datetime:
        return self._as_of

    async def history(self, ticker: str) -> pd.DataFrame:
        return completed_bars(self._frame(ticker), self._interval, self._as_of)

    async def snapshot(self, ticker: str) -> InstrumentSnapshot:
        bars = await self.history(ticker)
        if bars.empty:
            raise InsufficientDataError(f"no completed bars for {ticker} at {self._as_of}")
        closes = bars["close"]
        days = pd.DatetimeIndex(bars.index).date
        earlier = closes[days < self._as_of.date()]
        previous = float(earlier.iloc[-1]) if len(earlier) else float(closes.iloc[0])
        tick = nse_tick_size(previous)
        return InstrumentSnapshot(
            ticker=ticker,
            last_price=float(closes.iloc[-1]),
            previous_close=previous,
            lower_circuit=round_to_tick(previous * (1 - self._band), tick, up=True),
            upper_circuit=round_to_tick(previous * (1 + self._band), tick, up=False),
            tick_size=tick,
            as_of=self._as_of,
        )

    async def ticks(self, ticker: str, side: Side) -> AsyncGenerator[MarketEvent, None]:
        """The rest of the ``as_of`` session, from recorded ticks when available."""
        recorded = self._ticks.get(ticker)
        path = recorded if recorded is not None else self._bar_path(ticker, side)
        for moment, price in path:
            local = moment.astimezone(IST)
            if local > self._as_of and local.date() == self._as_of.date():
                yield Tick(ticker=ticker, last_price=price, timestamp=local)

    def _bar_path(self, ticker: str, side: Side) -> list[tuple[datetime, float]]:
        """Four ticks per bar, adverse extreme first.

        When one bar spans both stop and target, its OHLC cannot say which came first. Assuming
        the stop did keeps the backtest from flattering itself.
        """
        frame = self._frame(ticker)
        first, second = ("low", "high") if side == "BUY" else ("high", "low")
        length = INTERVAL_LENGTH[self._interval]
        index = pd.DatetimeIndex(frame.index)
        later = index >= pd.Timestamp(self._as_of)
        return [
            (start.to_pydatetime() + length * fraction, float(row[column]))
            for start, row in zip(index[later], frame.loc[later].to_dict("records"), strict=True)
            for fraction, column in ((0.01, "open"), (0.33, first), (0.66, second), (0.99, "close"))
        ]

    def _frame(self, ticker: str) -> pd.DataFrame:
        try:
            return self._frames[ticker]
        except KeyError:
            raise InsufficientDataError(f"no stored bars for {ticker}") from None


def _read_timed_csv(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path)
    index = pd.DatetimeIndex(pd.to_datetime(frame.pop("timestamp"), format="ISO8601"))
    frame.index = index.tz_localize(IST) if index.tz is None else index.tz_convert(IST)
    return frame.sort_index()


# --------------------------------------------------------------------------- Kite


class Throttle:
    """Spaces calls to respect Kite's per-second limits."""

    def __init__(self, per_second: float) -> None:
        self._gap = 1.0 / per_second
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> None:
        async with self._lock:
            delay = self._next - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next = time.monotonic() + self._gap

    async def __aexit__(self, *_: object) -> None:
        return None


def _call_in_reactor(function: Callable[..., Any], *args: Any) -> None:
    from twisted.internet import reactor

    reactor.callFromThread(function, *args)


class KiteTickStream:
    """One shared ``KiteTicker`` connection, fanned out to per-instrument asyncio queues.

    Kite limits WebSocket connections per API key, so tickets share this one. KiteTicker runs
    in the Twisted reactor's thread; each callback only hands data to the event loop.
    """

    def __init__(
        self,
        factory: Callable[[], Any],
        *,
        call_in_ws_thread: Callable[..., None] = _call_in_reactor,
    ) -> None:
        self._factory = factory
        self._call = call_in_ws_thread
        self._socket: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queues: dict[int, set[asyncio.Queue[dict[str, Any] | None]]] = defaultdict(set)
        self.on_order_update: Callable[[dict[str, Any]], None] | None = None

    def subscribe(self, token: int) -> asyncio.Queue[dict[str, Any] | None]:
        """Queue of raw tick dicts; ``None`` means the connection is gone for good."""
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._queues[token].add(queue)
        if self._socket is None:
            self._connect()
        elif self._socket.is_connected():
            self._call(self._listen, self._socket, [token])
        return queue

    def unsubscribe(self, token: int, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        self._queues[token].discard(queue)
        if not self._queues[token]:
            del self._queues[token]
            if self._socket is not None and self._socket.is_connected():
                self._call(self._socket.unsubscribe, [token])

    def _connect(self) -> None:
        self._loop = asyncio.get_running_loop()
        socket = self._factory()
        socket.on_connect = lambda ws, _response: self._listen(ws, list(self._queues))
        socket.on_ticks = lambda _ws, ticks: self._post(self._dispatch, ticks)
        socket.on_order_update = lambda _ws, data: self._post(self._order_update, data)
        socket.on_noreconnect = lambda _ws: self._post(self._lost)
        self._socket = socket
        socket.connect(threaded=True)

    @staticmethod
    def _listen(ws: Any, tokens: list[int]) -> None:
        if tokens:
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)  # only full mode carries exchange timestamps

    def _post(self, function: Callable[..., None], *args: Any) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(function, *args)

    def _dispatch(self, ticks: list[dict[str, Any]]) -> None:
        for tick in ticks:
            for queue in self._queues.get(tick["instrument_token"], ()):
                queue.put_nowait(tick)

    def _order_update(self, data: dict[str, Any]) -> None:
        if self.on_order_update is not None:
            self.on_order_update(data)

    def _lost(self) -> None:
        log.error("KiteTicker gave up reconnecting; falling back to REST polling")
        self._socket = None
        for queues in self._queues.values():
            for queue in queues:
                queue.put_nowait(None)


class KiteDataSource:
    def __init__(
        self,
        kite: Any,
        stream: KiteTickStream,
        *,
        interval: BarInterval,
        lookback_days: int,
        clock: Callable[[], datetime] = now_ist,
    ) -> None:
        self._kite = kite
        self.stream = stream
        self._interval = interval
        self._lookback = timedelta(days=lookback_days)
        self._clock = clock
        self._instruments: dict[str, dict[str, dict[str, Any]]] = {}
        self._instruments_day: date | None = None
        self._instruments_lock = asyncio.Lock()
        self._quote_limit, self._history_limit = Throttle(1), Throttle(3)

    def now(self) -> datetime:
        return self._clock()

    async def history(self, ticker: str) -> pd.DataFrame:
        instrument, now = await self._instrument(ticker), self.now()
        async with self._history_limit:
            candles = await asyncio.to_thread(
                self._kite.historical_data,
                instrument["instrument_token"],
                now - self._lookback,
                now,
                self._interval,
            )
        if not candles:
            raise InsufficientDataError(f"Kite returned no candles for {ticker}")
        frame = pd.DataFrame(candles).set_index("date")[list(BAR_COLUMNS)]
        frame.index = pd.to_datetime(frame.index, utc=True).tz_convert(IST)
        return completed_bars(frame, self._interval, now)

    async def snapshot(self, ticker: str) -> InstrumentSnapshot:
        instrument = await self._instrument(ticker)
        async with self._quote_limit:
            quote = (await asyncio.to_thread(self._kite.quote, ticker))[ticker]
        return InstrumentSnapshot(
            ticker=ticker,
            last_price=float(quote["last_price"]),
            previous_close=float(quote["ohlc"]["close"]),
            lower_circuit=float(quote["lower_circuit_limit"]),
            upper_circuit=float(quote["upper_circuit_limit"]),
            tick_size=float(instrument["tick_size"]),
            as_of=self.now(),
        )

    async def ticks(self, ticker: str, side: Side) -> AsyncGenerator[MarketEvent, None]:
        token = int((await self._instrument(ticker))["instrument_token"])
        queue = self.stream.subscribe(token)
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(queue.get(), timeout=1.0)
                except TimeoutError:
                    yield Heartbeat(timestamp=self.now())
                    continue
                if raw is None:
                    break
                stamped = raw.get("exchange_timestamp")
                yield Tick(
                    ticker=ticker,
                    last_price=float(raw["last_price"]),
                    # KiteTicker returns naive datetimes in the host's local timezone.
                    timestamp=stamped.astimezone(IST) if stamped else self.now(),
                )
        finally:
            self.stream.unsubscribe(token, queue)
        while True:  # an open position must stay managed even with the socket gone
            yield await self._polled_event(ticker)

    async def _polled_event(self, ticker: str) -> MarketEvent:
        try:
            async with self._quote_limit:
                quote = await asyncio.to_thread(self._kite.ltp, ticker)
            price = float(quote[ticker]["last_price"])
        except Exception as exc:  # any failure here must not end position management
            log.warning("LTP poll for %s failed: %s", ticker, type(exc).__name__)
            await asyncio.sleep(1.0)
            return Heartbeat(timestamp=self.now())
        return Tick(ticker=ticker, last_price=price, timestamp=self.now())

    async def _instrument(self, ticker: str) -> dict[str, Any]:
        exchange, symbol = ticker.split(":", 1)
        async with self._instruments_lock:
            if self._instruments_day != self.now().date():
                self._instruments, self._instruments_day = {}, self.now().date()
            if exchange not in self._instruments:
                rows = await asyncio.to_thread(self._kite.instruments, exchange)
                self._instruments[exchange] = {row["tradingsymbol"]: row for row in rows}
        try:
            return self._instruments[exchange][symbol]
        except KeyError:
            raise InsufficientDataError(f"{ticker} is not in Kite's instrument list") from None

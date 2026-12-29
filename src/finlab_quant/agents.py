"""Analysis agents. They read, score and argue; none of them can reach a broker.

This module does not import ``adapters`` or ``hitl_gateway``, and a test keeps it that way.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

import pandas as pd

from .audit import AuditTrail
from .config import Settings
from .feeds import DocumentFeed, select_documents
from .indicators import InsufficientDataError, compute_profile
from .llm import Reasoner, ReasonerError, ScreeningContext, StrategyContext
from .market_data import MarketDataSource
from .risk import compute_bounds
from .schemas import (
    Company,
    CompanyScreening,
    Decision,
    ExecutionMode,
    InstrumentSnapshot,
    MarketContext,
    RawDocument,
    TechnicalReport,
    TradeThesis,
    to_plain,
)
from .security import AnonymizationError, Anonymizer, fence, sanitize, scan_for_injection

log = logging.getLogger(__name__)
# Without clean fundamental evidence a thesis rests on price action alone, so cap confidence.
EVIDENCE_GAP_CONFIDENCE_CAP = 0.6
MAX_BAR_AGE = timedelta(days=7)


class CompanyScreenerAgent:
    """Isolated sub-agent for one company: it sees only that company's documents."""

    def __init__(self, company: Company, reasoner: Reasoner, masker: Anonymizer | None) -> None:
        self._company = company
        self._reasoner = reasoner
        self._masker = masker

    async def run(self, documents: Sequence[RawDocument], as_of: datetime) -> CompanyScreening:
        ticker = self._company.ticker
        hashes = tuple(document.content_hash for document in documents)
        fenced, ages, flags = self._prepare(documents, as_of)
        if not fenced:
            return CompanyScreening(
                ticker=ticker,
                status="NO_DATA",
                summary=(
                    "Every recent document was quarantined."
                    if documents
                    else "No recent filings, results or news found."
                ),
                document_hashes=hashes,
                security_flags=flags,
            )
        output = await self._reasoner.screen(
            ScreeningContext(
                label=self._masker.label(ticker) if self._masker else self._company.company_name,
                sector=self._company.sector,
                fenced_documents=fenced,
                document_ages_hours=ages,
            )
        )
        score, summary = output.catalyst_score, output.summary
        # An injection that slipped past the input scan often shows up echoed in the output.
        if echoed := scan_for_injection("\n".join((summary, *output.key_points))):
            flags += (f"screener output discarded: {', '.join(echoed)}",)
            score, summary = 0.0, "Screener output was discarded because it echoed instructions."
        restore = self._masker.unmask if self._masker else str
        return CompanyScreening(
            ticker=ticker,
            status="OK",
            catalyst_score=score,
            summary=restore(sanitize(summary)),
            key_points=() if echoed else tuple(restore(sanitize(p)) for p in output.key_points[:5]),
            document_hashes=hashes,
            security_flags=flags,
        )

    def _prepare(
        self, documents: Sequence[RawDocument], as_of: datetime
    ) -> tuple[tuple[str, ...], tuple[float, ...], tuple[str, ...]]:
        """Quarantine, then mask, then fence. Returns (texts, ages in hours, flags)."""
        fenced: list[str] = []
        ages: list[float] = []
        flags: list[str] = []
        for document in documents:
            text, short_id = f"{document.title}\n{document.body}", document.content_hash[:12]
            if hits := scan_for_injection(text):
                flags.append(f"document {short_id} quarantined: {', '.join(hits)}")
                continue
            if self._masker is not None:
                try:
                    text = self._masker.mask(text)
                except AnonymizationError:
                    flags.append(f"document {short_id} quarantined: anonymization_leak")
                    continue
            fenced.append(fence(text))
            ages.append((as_of - document.published_at).total_seconds() / 3600.0)
        return tuple(fenced), tuple(ages), tuple(flags)


class FundamentalIntelligenceAgent:
    """Collects documents once, then runs one screener sub-agent per company concurrently."""

    def __init__(
        self, feed: DocumentFeed, reasoner: Reasoner, audit: AuditTrail, settings: Settings
    ) -> None:
        self._feed = feed
        self._reasoner = reasoner
        self._audit = audit
        self._lookback = timedelta(hours=settings.news_lookback_hours)
        self._slots = asyncio.Semaphore(settings.max_concurrent_agents)

    async def run(
        self, companies: Sequence[Company], as_of: datetime, masker: Anonymizer | None
    ) -> dict[str, CompanyScreening]:
        fetched = await self._feed.fetch()
        if fetched.errors:
            self._audit.append("FEED_ERRORS", "FUNDAMENTALS", {"errors": fetched.errors})

        async def spawn(company: Company) -> CompanyScreening:
            documents = select_documents(fetched.documents, company, as_of, self._lookback)
            async with self._slots:
                return await CompanyScreenerAgent(company, self._reasoner, masker).run(
                    documents, as_of
                )

        results = await asyncio.gather(*(spawn(c) for c in companies), return_exceptions=True)
        screenings = {}
        for company, result in zip(companies, results, strict=True):
            if isinstance(result, BaseException):
                log.error("screening %s failed: %s", company.ticker, result)
                result = CompanyScreening(
                    ticker=company.ticker,
                    status="FAILED",
                    summary=f"Fundamental screening failed ({type(result).__name__}).",
                )
            self._audit.append(
                "FUNDAMENTAL_SCREENING",
                company.ticker,
                {"reasoner": self._reasoner.name, "result": to_plain(result)},
            )
            screenings[company.ticker] = result
        return screenings


class TechnicalIndicatorAgent:
    """Routes a ticker to its sector's indicator profile. Deterministic code only."""

    def __init__(self, data: MarketDataSource, audit: AuditTrail) -> None:
        self._data = data
        self._audit = audit

    async def run(self, company: Company) -> tuple[TechnicalReport, InstrumentSnapshot]:
        bars, snapshot = await asyncio.gather(
            self._data.history(company.ticker), self._data.snapshot(company.ticker)
        )
        if bars.empty or pd.Timestamp(self._data.now()) - bars.index[-1] > MAX_BAR_AGE:
            raise InsufficientDataError(f"{company.ticker}: price history is missing or stale")
        report = compute_profile(company.ticker, company.sector, bars)
        self._audit.append("TECHNICALS", company.ticker, to_plain(report))
        return report, snapshot


class StrategySubAgent:
    """One per qualified ticker: turns catalyst plus signals into a bounded trade thesis."""

    def __init__(self, company: Company, reasoner: Reasoner, settings: Settings) -> None:
        self._company = company
        self._reasoner = reasoner
        self._settings = settings

    async def run(
        self,
        screening: CompanyScreening,
        technicals: TechnicalReport,
        snapshot: InstrumentSnapshot,
        masker: Anonymizer | None,
        market: MarketContext | None,
    ) -> TradeThesis:
        if screening.status == "FAILED":
            return self._thesis("HOLD", screening.summary, 0.0, technicals, snapshot)
        summary = " ".join((screening.summary, *screening.key_points))
        verdict = await self._reasoner.synthesise(
            StrategyContext(
                label=masker.label(self._company.ticker) if masker else self._company.company_name,
                sector=self._company.sector,
                algo_strategy=technicals.algo_strategy,
                signals=technicals.signals,
                composite_score=technicals.composite_score,
                catalyst_score=screening.catalyst_score,
                fenced_summary=fence(masker.mask(summary) if masker else summary),
                market=market.signals_for(self._company.sector) if market else {},
            )
        )
        rationale = sanitize(masker.unmask(verdict.rationale) if masker else verdict.rationale)
        confidence = verdict.confidence
        if screening.status == "NO_DATA" or screening.security_flags:
            confidence = min(confidence, EVIDENCE_GAP_CONFIDENCE_CAP)
        decision, override = self._gate(verdict.decision, confidence, screening, technicals)
        return self._thesis(decision, rationale + override, confidence, technicals, snapshot)

    def _gate(
        self,
        decision: Decision,
        confidence: float,
        screening: CompanyScreening,
        technicals: TechnicalReport,
    ) -> tuple[Decision, str]:
        """The model may decline a trade freely but may not argue against all the evidence."""
        if decision == "HOLD":
            return decision, ""
        if confidence < self._settings.min_confidence:
            return "HOLD", f" [Held: confidence {confidence:.2f} is below the minimum.]"
        direction = 1.0 if decision == "BUY" else -1.0
        support = 0.6 * technicals.composite_score + 0.4 * screening.catalyst_score
        if direction * support <= 0:
            return "HOLD", f" [Held: {decision} contradicts the computed evidence.]"
        return decision, ""

    def _thesis(
        self,
        decision: Decision,
        rationale: str,
        confidence: float,
        technicals: TechnicalReport,
        snapshot: InstrumentSnapshot,
    ) -> TradeThesis:
        return TradeThesis(
            ticker=self._company.ticker,
            decision=decision,
            algo_strategy=technicals.algo_strategy,
            rationale=rationale,
            confidence=confidence,
            bounds=compute_bounds(decision, snapshot, technicals.volatility, self._settings),
        )


class StrategyCoordinator:
    """Spawns the strategy sub-agents and contains their failures to one ticker each."""

    def __init__(self, reasoner: Reasoner, audit: AuditTrail, settings: Settings) -> None:
        self._reasoner = reasoner
        self._audit = audit
        self._settings = settings
        self._slots = asyncio.Semaphore(settings.max_concurrent_agents)

    async def run(
        self,
        companies: Mapping[str, Company],
        screenings: Mapping[str, CompanyScreening],
        technicals: Mapping[str, tuple[TechnicalReport, InstrumentSnapshot]],
        masker: Anonymizer | None,
        market: MarketContext | None = None,
    ) -> dict[str, TradeThesis]:
        async def spawn(ticker: str) -> TradeThesis:
            report, snapshot = technicals[ticker]
            async with self._slots:
                return await StrategySubAgent(
                    companies[ticker], self._reasoner, self._settings
                ).run(screenings[ticker], report, snapshot, masker, market)

        tickers = list(technicals)
        results = await asyncio.gather(*(spawn(t) for t in tickers), return_exceptions=True)
        theses = {}
        for ticker, result in zip(tickers, results, strict=True):
            if isinstance(result, BaseException):
                log.error("strategy for %s failed: %s", ticker, result)
                report, snapshot = technicals[ticker]
                detail = str(result) if isinstance(result, ReasonerError) else type(result).__name__
                result = TradeThesis(
                    ticker=ticker,
                    decision="HOLD",
                    algo_strategy=report.algo_strategy,
                    rationale=f"Held: strategy synthesis failed ({detail}).",
                    confidence=0.0,
                    bounds=compute_bounds("HOLD", snapshot, report.volatility, self._settings),
                )
            self._audit.append(
                "STRATEGY_THESIS",
                ticker,
                {"reasoner": self._reasoner.name, "result": to_plain(result)},
            )
            theses[ticker] = result
        return theses


def build_masker(mode: ExecutionMode, universe: Sequence[Company]) -> Anonymizer | None:
    """Masking is tied to the mode, so a backtest cannot forget to switch it on."""
    return Anonymizer(universe) if mode == "BACKTEST" else None

"""Agent 1: the last 24 hours of filings, official releases and news, reduced to catalysts.

Exchange, regulator and government items are official; newspaper and Tickertape items are news
reports, matched to a company only by its name or tag. All of their text is untrusted. It is
screened for injected instructions, fenced before a model sees it, and a reply that echoes
instructions is thrown away.
"""

from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal, Protocol
from xml.etree import ElementTree

import httpx

from finlab_quant.config import Settings
from finlab_quant.feeds import FeedResult, RssFeed, _mentions, tls_context
from finlab_quant.llm import ClaudeReasoner, ScreeningContext
from finlab_quant.market_calendar import IST
from finlab_quant.schemas import RawDocument, ScreenerOutput
from finlab_quant.security import FENCE_TAG, fence, sanitize, scan_for_injection

from .models import Catalyst, Emit, ScanError, SourceRef, TrackedStock
from .rules import (
    ALIASES,
    FINANCIALS,
    GENERIC_NAMES,
    OTHER_COMPANIES,
    ROUNDUP,
    score_filing,
    sector_news,
)
from .tickertape import SOURCE_PREFIX

log = logging.getLogger(__name__)

ANNOUNCEMENTS_URL = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
WINDOW = timedelta(hours=24)
KEEP = timedelta(days=3)
MIN_GAP = timedelta(minutes=20)
MATERIAL_SCORE = 0.25
SAMPLE_SOURCE = "sample"
SAMPLE_NEWS_SOURCE = "sample-news"
SAMPLE_PIB_SOURCE = "sample-pib"
MAX_SECTOR_STOCKS = 10  # per sector: one broad release must not flood Agent 2
MAX_SECTOR_SOURCES = 3
MAX_NEWS_CHARS = 600  # of a story's summary; further down it drifts to other matters
MAX_DOCUMENTS = 10  # per company for a model, official first
MAX_RULE_DOCUMENTS = 50  # keyword rules are cheap, so a busy day is not cut off
MAX_SOURCES = 10  # kept on a catalyst
MAX_HEADLINE_NAMES = 2  # a headline naming more companies is a round-up
MAX_ATTACHMENTS = 5  # per company
MAX_JUDGED = 500  # of Claude's answers kept for repeated scans
MAX_ATTACHMENT_BYTES = 5_000_000
MAX_ATTACHMENT_CHARS = 12_000
ATTACHMENT_TIMEOUT = 15.0
_VERIFIED_DOMAINS = ("nseindia.com", "nseindia.in", "sebi.gov.in", "rbi.org.in", "pib.gov.in")
_PAPERS = {
    "economictimes.indiatimes.com": "Economic Times",
    "livemint.com": "Mint",
    "thehindubusinessline.com": "BusinessLine",
}
_PIB_POSTED = re.compile(r"(\d{1,2} [A-Z]{3} \d{4}) +(\d{1,2}:\d{2}) ?([AP]M) by PIB")


# --------------------------------------------------------------------------- sources


@lru_cache(maxsize=8192)  # a scan asks about the same links several times
def _host(url: str | None) -> str:
    try:
        return httpx.URL(url or "").host.lower()
    except (httpx.InvalidURL, ValueError):
        return ""


def _on(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _verified_host(url: str | None) -> str | None:
    """The host, when ``url`` is on an exchange, regulator or government domain."""
    host = _host(url)
    return host if any(_on(host, d) for d in _VERIFIED_DOMAINS) else None


def _paper(url: str | None) -> str | None:
    """The newspaper's name, when ``url`` is on one of the accepted papers' domains."""
    host = _host(url)
    return next((name for domain, name in _PAPERS.items() if _on(host, domain)), None)


def _safe_url(url: str | None) -> str | None:
    """An official https link. Only these are downloaded."""
    text = (url or "").strip()
    return text if text.startswith("https://") and _verified_host(text) else None


def _link(url: str | None) -> str | None:
    """A link worth showing: official, or a paper's own."""
    text = (url or "").strip()
    return _safe_url(text) or (text if text.startswith("https://") and _paper(text) else None)


Match = Literal["exchange", "regulator", "government", "news", "tagged"]


@dataclass(frozen=True, slots=True)
class _Origin:
    publisher: str
    official: bool
    match: Match  # how a document of this kind is tied to a company


def _origin(document: RawDocument) -> _Origin | None:
    """Who published it, or None when the source is not one we accept."""
    source = document.source
    if source == SAMPLE_SOURCE:
        return _Origin("Sample data", True, "exchange")
    if source == SAMPLE_NEWS_SOURCE:
        return _Origin("Sample data", False, "news")
    if source == SAMPLE_PIB_SOURCE:
        return _Origin("Sample data", True, "government")
    if source.startswith(SOURCE_PREFIX):
        publisher = source.removeprefix(SOURCE_PREFIX).partition("/")[2]
        return _Origin(f"Tickertape · {publisher}", False, "tagged")
    if host := _verified_host(source):
        if _on(host, "sebi.gov.in"):
            return _Origin("SEBI", True, "regulator")
        if _on(host, "rbi.org.in"):
            return _Origin("RBI", True, "regulator")
        if _on(host, "pib.gov.in"):
            return _Origin("PIB", True, "government")
        return _Origin("NSE filing", True, "exchange")
    paper = _paper(source)
    return _Origin(paper, False, "news") if paper else None


def _plain(text: str) -> str:
    """Feed text without its HTML."""
    return " ".join(re.sub(r"<[^<>]*>", " ", sanitize(text)).split())


def _subject(body: str) -> str:
    _, marker, subject = body.rpartition("|SUBJECT:")
    return subject.strip() if marker else ""


def _in_window(published: datetime, as_of: datetime) -> bool:
    return as_of - WINDOW <= published <= as_of


# --------------------------------------------------------------------------- archive


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_text(path: Path) -> str:
    try:
        return path.read_text("utf-8", errors="replace")
    except OSError:
        return ""


class FilingArchive:
    """Saved filings. The announcements feed restarts at midnight, so one fetch is not 24h."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fetches_path = path.with_name(f"{path.stem}.fetches.json")

    def add(self, documents: Sequence[RawDocument], fetched_at: datetime) -> None:
        cutoff = fetched_at - KEEP
        kept: dict[tuple[str, datetime], RawDocument] = {}
        for document in (*self.load(), *documents):
            nav = "declaration of nav" in _subject(document.body).casefold()
            if document.published_at >= cutoff and not nav:
                kept.setdefault((document.content_hash, document.published_at), document)
        lines = (d.model_dump_json() for d in sorted(kept.values(), key=lambda d: d.published_at))
        _write_atomic(self._path, "".join(f"{line}\n" for line in lines))

        # Coverage counts NAV notices too: they show how far back this fetch reached.
        oldest = min(
            (d.published_at for d in documents if d.source == ANNOUNCEMENTS_URL), default=None
        )
        fetches = [(start, end) for start, end in self._fetches() if end >= cutoff]
        if oldest is not None:
            fetches.append((oldest, fetched_at))
        records = [{"oldest": s.isoformat(), "fetched_at": e.isoformat()} for s, e in fetches]
        _write_atomic(self._fetches_path, json.dumps(records))

    def load(self) -> list[RawDocument]:
        documents = []
        for line in _read_text(self._path).split("\n"):
            if not line.strip():
                continue
            try:
                documents.append(RawDocument.model_validate_json(line))
            except ValueError:
                log.warning("skipped a damaged line in %s", self._path.name)
        return documents

    def _fetches(self) -> list[tuple[datetime, datetime]]:
        try:
            records = json.loads(_read_text(self._fetches_path) or "[]")
            spans = [
                (
                    datetime.fromisoformat(r["oldest"]),
                    datetime.fromisoformat(r["fetched_at"]),
                )
                for r in records
            ]
        except (ValueError, KeyError, TypeError):
            return []
        return [(s, e) for s, e in spans if s.tzinfo and e.tzinfo]

    def gap(self, as_of: datetime) -> str | None:
        """Which parts of the 24h before ``as_of`` no saved fetch covers, in plain words."""
        cursor = as_of - WINDOW
        holes = []
        for start, end in sorted(self._fetches()):
            if start >= as_of:
                break
            if start - cursor >= MIN_GAP:
                holes.append((cursor, start))
            cursor = max(cursor, end)
        if as_of - cursor >= MIN_GAP:
            holes.append((cursor, as_of))
        if not holes:
            return None

        def when(moment: datetime) -> str:
            return moment.astimezone(IST).strftime("%d %b %H:%M")

        spans = ", ".join(f"{when(a)} to {when(b)}" for a, b in holes)
        return f"NSE announcements were not collected for {spans} IST, so filings may be missing."


async def _pib_feed(url: str, known: dict[str, datetime]) -> FeedResult:
    """PIB's feed has only titles and links, so each new release's page is read for its time."""
    result = FeedResult()
    headers = {"User-Agent": "Mozilla/5.0 (rss-reader)"}
    async with httpx.AsyncClient(
        verify=tls_context(), headers=headers, timeout=ATTACHMENT_TIMEOUT
    ) as client:
        try:
            payload = await _download(url, client)
            if b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
                raise ValueError("feed declares a DTD")
            items = list(ElementTree.fromstring(payload).iter("item"))  # noqa: S314
        except Exception as exc:
            result.errors.append(f"{url}: {type(exc).__name__}")
            return result
        for item in items:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            published = known.get(link)
            if published is None:
                try:
                    page = (await _download(link, client)).decode("utf-8", errors="replace")
                except Exception as exc:  # one unreadable release must not lose the rest
                    log.warning("a PIB release could not be read: %s", type(exc).__name__)
                    continue
                published = _posted(page)
            if published is not None:
                result.documents.append(
                    RawDocument(source=url, title=title, body="", published_at=published, url=link)
                )
    return result


def _posted(page: str) -> datetime | None:
    """ "30 DEC 2026 4:47PM by PIB Delhi" on a release page, in IST."""
    if (found := _PIB_POSTED.search(page)) is None:
        return None
    try:
        moment = datetime.strptime(" ".join(found.groups()), "%d %b %Y %I:%M %p")  # noqa: DTZ007
    except ValueError:
        return None
    return moment.replace(tzinfo=IST)


async def collect(
    settings: Settings, archive: FilingArchive, now: datetime, emit: Emit
) -> list[RawDocument]:
    """Fetch every feed, save what arrived and return everything the archive holds."""
    official = (ANNOUNCEMENTS_URL, *settings.feed_urls, *settings.scan_official_feeds)
    wanted = [(url, _verified_host(url) is not None) for url in official]
    wanted += [(url, _paper(url) is not None) for url in settings.scan_news_feeds]
    urls = []
    for url, allowed in dict(wanted).items():
        if allowed:
            urls.append(url)
        else:
            emit("feed", "Skipped a feed that is not on an accepted domain", level="warning")
    known = {d.url: d.published_at for d in archive.load() if d.url}

    async def fetch(url: str) -> FeedResult:
        if _on(_host(url), "pib.gov.in"):
            return await _pib_feed(url, known)
        return await RssFeed([url]).fetch()

    results = await asyncio.gather(*(fetch(url) for url in urls))
    documents: list[RawDocument] = []
    failed = 0
    for url, result in zip(urls, results, strict=True):
        name = url.partition("?")[0].rsplit("/", 1)[-1]
        if paper := _paper(url):
            name = f"{paper} ({name})"
        if result.errors:
            failed += 1
            reason = result.errors[0].rsplit(": ", 1)[-1]
            emit("feed", f"Feed {name} failed ({reason})", {"source": url}, level="warning")
        else:
            count = len(result.documents)
            emit("feed", f"Feed {name}: {count} items", {"source": url, "count": count})
        documents += result.documents
    archive.add(documents, now)
    saved = archive.load()
    if failed == len(urls) and not any(_in_window(d.published_at, now) for d in saved):
        raise ScanError(
            "every feed failed and there are no saved filings from the last 24 hours; "
            "check the internet connection"
        )
    return saved


# --------------------------------------------------------------------------- screening


class Screener(Protocol):
    name: str
    reads_attachments: bool

    async def screen(self, context: ScreeningContext) -> ScreenerOutput: ...


def _filing_parts(text: str) -> tuple[str, str]:
    """(subject, description) of one screened text. The first line is the company's name."""
    title_and_body, marker, subject = text.strip().rpartition("|SUBJECT:")
    if not marker:
        title_and_body, subject = subject, ""
    return subject.strip(), title_and_body.partition("\n")[2]


class SubjectRules:
    """Offline scoring from each filing's SUBJECT and a few phrases. Unknown scores zero."""

    name = "keyword rules"
    reads_attachments = False

    async def screen(self, context: ScreeningContext) -> ScreenerOutput:
        hits: dict[str, float] = {}
        subjects: list[str] = []
        for fenced in context.fenced_documents:
            text = html.unescape(
                fenced.replace(f"<{FENCE_TAG}>", "").replace(f"</{FENCE_TAG}>", "")
            )
            subject, description = _filing_parts(text)
            if subject.casefold() == "news verification":
                continue  # the exchange asking about a rumour is not yet a fact
            if subject and subject not in subjects:
                subjects.append(subject)
            hits.update(score_filing(subject, description))
        # The strongest good and bad points only, so repeat filings do not add up.
        score = max((v for v in hits.values() if v > 0), default=0.0)
        score += min((v for v in hits.values() if v < 0), default=0.0)
        summary = " ".join(sorted(hits, key=lambda k: -abs(hits[k])))
        return ScreenerOutput(
            catalyst_score=max(-1.0, min(1.0, score)),
            summary=summary or "No keyword rule matched these filings.",
            key_points=subjects[:5],
        )


class _ClaudeScreener:
    """Claude, asked once about the same texts: repeated scans must not repeat the cost."""

    reads_attachments = True

    def __init__(self, reasoner: ClaudeReasoner) -> None:
        self.name = reasoner.name
        self._reasoner = reasoner
        self._judged: dict[tuple[str, str, tuple[str, ...]], ScreenerOutput] = {}

    async def screen(self, context: ScreeningContext) -> ScreenerOutput:
        key = (context.label, context.sector, context.fenced_documents)
        if (known := self._judged.get(key)) is not None:
            return known
        output = await self._reasoner.screen(context)
        if len(self._judged) >= MAX_JUDGED:
            del self._judged[next(iter(self._judged))]  # the oldest
        self._judged[key] = output
        return output


def build_screener(settings: Settings) -> tuple[Screener, str | None]:
    """Claude when a model and a key are set, otherwise keyword rules and a warning saying why."""
    if settings.llm_provider == "rules":
        reason = "LLM_PROVIDER is rules"
    elif not settings.llm_model:
        reason = "LLM_MODEL isn't set"
    elif (reasoner := ClaudeReasoner(settings)).has_credentials:
        return _ClaudeScreener(reasoner), None
    else:  # every call would fail, and a scan without catalysts looks like a day without news
        reason = "ANTHROPIC_API_KEY isn't set"
    return SubjectRules(), f"Catalysts are judged by keyword rules because {reason}."


# --------------------------------------------------------------------------- attachments


async def attachment_text(url: str, client: httpx.AsyncClient) -> str | None:
    """Text of a filing's PDF or XBRL attachment, or None if it cannot be read safely."""
    try:
        async with asyncio.timeout(ATTACHMENT_TIMEOUT):
            data = await _download(url, client)
        if data.startswith(b"%PDF"):
            text = await asyncio.to_thread(_pdf_text, data)
        else:
            text = _xbrl_text(data)
    except Exception as exc:  # a hostile or broken file must not stop the scan
        log.warning("attachment unreadable: %s", type(exc).__name__)
        return None
    return text[:MAX_ATTACHMENT_CHARS] or None


async def _download(url: str, client: httpx.AsyncClient) -> bytes:
    for _ in range(4):  # the first request and up to three redirects, each one checked
        if _safe_url(url) is None:
            raise ValueError("attachment is not on a verified https host")
        async with client.stream(
            "GET",
            url,
            follow_redirects=False,
            timeout=ATTACHMENT_TIMEOUT,
            headers={"User-Agent": "Mozilla/5.0 (rss-reader)"},
        ) as response:
            if response.is_redirect:
                url = str(response.url.join(response.headers["location"]))
                continue
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > MAX_ATTACHMENT_BYTES:
                    raise ValueError("attachment is too large")
            return bytes(data)
    raise ValueError("too many redirects")


def _pdf_text(data: bytes) -> str:
    import pdfplumber  # optional, installed with the graph extra

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages[:8]).strip()


def _xbrl_text(data: bytes) -> str:
    # NUL bytes mean UTF-16 or UTF-32, which would slip a DTD past the byte check.
    if b"\x00" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("XML declares a DTD or uses an unexpected encoding")
    lines = []
    for element in ElementTree.fromstring(data).iter():  # noqa: S314 - DTDs refused above
        if text := (element.text or "").strip():
            lines.append(f"{element.tag.rsplit('}', 1)[-1]}: {text}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- matching


# Administrative notices. Matched against a filing's SUBJECT only.
_ROUTINE = re.compile(
    r"trading window|trading plan|declaration of nav|newspaper publication|record date|"
    r"book closure|"
    r"\besop|\besos\b|\besps\b|options to purchase securities|allotment of securities|"
    r"confirmation of redemption|redemption/payment of interest|"
    r"(analysts?|institutional)\b.*\bmeet|board meeting intimation|shareholders?.? meeting|"
    r"duplicate|loss of (share )?certificate|annual (report|disclosure|impact report|secretarial)|"
    r"compliance certificate|certificate under|investor (complaints|grievance)|spurt in volume",
    re.IGNORECASE,
)
_EX_DATE = re.compile(r"\s*-\s*Ex-Date:\s*(\d{2}-[A-Za-z]{3}-\d{4})?\s*$")


def _routine(document: RawDocument) -> bool:
    origin = _origin(document)
    if origin is not None and not origin.official:  # news: only the trading-window notices
        return "trading window" in document.title.casefold()
    return _ROUTINE.search(_subject(document.body)) is not None


def _past_ex_date(document: RawDocument) -> bool:
    """A corporate action whose ex-date has arrived is already in the price: not news."""
    found = _EX_DATE.search(document.title.strip())
    if found is None or found[1] is None:
        return False
    try:
        ex_date = datetime.strptime(found[1], "%d-%b-%Y").date()  # noqa: DTZ007 - a date
    except ValueError:
        return False
    return ex_date <= document.published_at.astimezone(IST).date()


@lru_cache(maxsize=8192)  # the same titles come back in every scan of the day
def _key(text: str) -> str:
    """A company name or title reduced to its words, with "Ltd" spelled out."""
    text = re.sub(r"[.'\u2019]", "", sanitize(text).casefold().replace("&", " and "))
    words = re.sub(r"[^a-z0-9]+", " ", text).split()
    if words[:1] == ["the"]:  # the feed and the graph disagree on the leading "The"
        del words[0]
    return " ".join("limited" if w == "ltd" else w for w in words)


def _bare(key: str) -> str:
    return " ".join(w for w in key.split() if w != "limited")


def _named_in(title_key: str, name_key: str) -> bool:
    """Whether a free-text regulator title names the company in full."""
    name = _bare(name_key)
    if " " not in name:  # "BSE" or "REC" alone is not a company mention
        return _mentions(title_key, f"{name} limited")
    if name.startswith("bank of "):  # "Reserve Bank of India" is not "Bank of India"
        title_key = re.sub(rf"\b(reserve|state|central|union) {name}\b", " ", title_key)
    return _mentions(title_key, name)


def _in_headline(headline: str, names: dict[str, str]) -> list[str]:
    """Tracked companies a news headline names, in full or by an accepted short name."""
    if ROUNDUP.search(headline):
        return []
    text = OTHER_COMPANIES.sub(" ", _plain(headline))
    key = _key(text)
    symbols = []
    for symbol, name in names.items():
        if _bare(name) in GENERIC_NAMES:  # "Indian bank" is any bank; "Indian Bank Limited" is one
            named = _mentions(key, f"{_bare(name)} limited")
        else:
            named = _named_in(key, name)
        short = "|".join(re.escape(alias) for alias in ALIASES.get(symbol, ()))
        if named or (short and re.search(rf"(?<![\w&])({short})(?![\w&])", text)):
            symbols.append(symbol)
    return symbols if len(symbols) <= MAX_HEADLINE_NAMES else []


def _recent(documents: Sequence[RawDocument], as_of: datetime) -> list[tuple[RawDocument, _Origin]]:
    """Accepted documents from the last 24 hours, newest first, without repeats."""
    seen: set[tuple[str, datetime]] = set()
    found = []
    for document in sorted(documents, key=lambda d: d.published_at, reverse=True):
        identity = (document.content_hash, document.published_at)
        origin = _origin(document)
        if origin is None or identity in seen or not _in_window(document.published_at, as_of):
            continue
        seen.add(identity)
        found.append((document, origin))
    return found


def _match(
    stocks: Sequence[TrackedStock], documents: Sequence[RawDocument], as_of: datetime
) -> dict[str, list[RawDocument]]:
    """Each tracked company's documents from the last 24 hours: official first, newest first."""
    names = {stock.symbol: _key(stock.name) for stock in stocks}
    exact = {_bare(key): symbol for symbol, key in names.items()}
    matched: dict[str, list[RawDocument]] = {}
    recent = _recent(documents, as_of)
    for document, origin in sorted(recent, key=lambda pair: not pair[1].official):
        if origin.match == "exchange":
            if _past_ex_date(document):
                continue
            title = _bare(_key(_EX_DATE.sub("", document.title.strip())))
            symbols = [exact[title]] if title in exact else []
        elif origin.match == "tagged":
            symbol = document.source.removeprefix(SOURCE_PREFIX).partition("/")[0]
            symbols = [symbol] if symbol in names else []
            if ROUNDUP.search(document.title):
                symbols = []
        elif origin.match == "news":
            symbols = _in_headline(document.title, names)
        else:
            title = _key(document.title)
            symbols = [s for s, name in names.items() if _named_in(title, name)]
        for symbol in symbols:
            matched.setdefault(symbol, []).append(document)
    return matched


# --------------------------------------------------------------------------- the agent


@dataclass
class Agent1Result:
    catalysts: list[Catalyst] = field(default_factory=list)
    filings_in_window: int = 0
    routine_dropped: int = 0
    warnings: list[str] = field(default_factory=list)


async def run_agent1(
    stocks: Sequence[TrackedStock],
    documents: Sequence[RawDocument],
    screener: Screener,
    as_of: datetime,
    emit: Emit,
    *,
    max_concurrent: int = 8,
) -> Agent1Result:
    """Judge each company's recent filings and keep only material catalysts."""
    result = Agent1Result()
    matched = _match(stocks, documents, as_of)
    relevant: dict[str, list[RawDocument]] = {}
    for symbol, filings in matched.items():
        result.filings_in_window += len(filings)
        kept = [d for d in filings if not _routine(d)]
        result.routine_dropped += len(filings) - len(kept)
        if kept:
            relevant[symbol] = kept
    emit(
        "agent1",
        f"{result.filings_in_window} filings and news items from the last 24 hours match "
        "tracked stocks; "
        f"{result.routine_dropped} routine notices dropped",
        {"filings": result.filings_in_window, "routine_dropped": result.routine_dropped},
    )

    def warn(symbol: str, message: str) -> None:
        result.warnings.append(f"{symbol}: {message}")
        emit("agent1", f"{symbol}: {message}", {"symbol": symbol}, level="warning")

    slots = asyncio.Semaphore(max_concurrent)

    async with httpx.AsyncClient(verify=tls_context()) as client:

        async def judge(stock: TrackedStock, filings: list[RawDocument]) -> None:
            async with slots:
                try:
                    catalyst = await _judge(stock, filings, screener, as_of, client, emit, warn)
                except Exception as exc:  # one company's failure must not stop the scan
                    log.warning("screening %s failed: %s", stock.symbol, type(exc).__name__)
                    warn(stock.symbol, f"screening failed ({type(exc).__name__})")
                    return
            if catalyst is not None:
                result.catalysts.append(catalyst)

        await asyncio.gather(
            *(judge(s, relevant[s.symbol]) for s in stocks if s.symbol in relevant)
        )
    _add_sector_news(stocks, documents, as_of, result, emit, warn)
    result.catalysts.sort(key=lambda c: (-abs(c.score), c.symbol))
    return result


def _source(document: RawDocument, origin: _Origin) -> SourceRef:
    return SourceRef(
        publisher=origin.publisher,
        official=origin.official,
        title=sanitize(document.title).strip(),
        subject=sanitize(_subject(document.body)),
        url=None if document.source.startswith(SAMPLE_SOURCE) else _link(document.url),
        published_at=document.published_at,
    )


def _add_sector_news(
    stocks: Sequence[TrackedStock],
    documents: Sequence[RawDocument],
    as_of: datetime,
    result: Agent1Result,
    emit: Emit,
    warn: _Warn,
) -> None:
    """Attach sector-wide official releases to stocks that have no material news of their own."""
    hits: dict[str, list[tuple[float, str, SourceRef]]] = {}
    for document, origin in _recent(documents, as_of):
        if origin.match not in ("government", "regulator") or origin.publisher == "SEBI":
            continue
        # The sample stands for a PIB release.
        publisher = "PIB" if document.source == SAMPLE_PIB_SOURCE else origin.publisher
        title, body = _plain(document.title), _plain(document.body)
        found = sector_news(publisher, title, body)
        if not found:
            continue
        if flags := scan_for_injection(f"{document.title}\n{document.body}"):
            warn(publisher, f"a release was quarantined ({', '.join(flags)})")
            continue
        for sector, score, says in found:
            hits.setdefault(sector, []).append((score, says, _source(document, origin)))

    covered = {c.symbol for c in result.catalysts}
    for sector, found_in_sector in sorted(hits.items()):
        members = sorted(
            s.symbol
            for s in stocks
            if s.sector == sector
            and s.symbol not in covered
            and (sector != FINANCIALS or s.kind in ("BANK", "NBFC"))
        )
        if len(members) > MAX_SECTOR_STOCKS:
            warn(
                sector,
                f"sector news reaches {len(members)} stocks; only the first "
                f"{MAX_SECTOR_STOCKS} by symbol are checked",
            )
        # The strongest good and bad points only, as for company news.
        score = max((s for s, _, _ in found_in_sector if s > 0), default=0.0)
        score += min((s for s, _, _ in found_in_sector if s < 0), default=0.0)
        if abs(score) < MATERIAL_SCORE:
            continue
        for symbol in members[:MAX_SECTOR_STOCKS]:
            covered.add(symbol)
            result.catalysts.append(
                Catalyst(
                    symbol=symbol,
                    signal="Positive" if score > 0 else "Negative",
                    score=score,
                    summary=" ".join(dict.fromkeys(says for _, says, _ in found_in_sector)),
                    key_points=tuple(source.title for _, _, source in found_in_sector)[:5],
                    sources=tuple(source for _, _, source in found_in_sector[:MAX_SECTOR_SOURCES]),
                )
            )
            emit(
                "agent1",
                f"{symbol}: sector news for {sector} ({score:+.2f})",
                {"symbol": symbol, "sector": sector, "score": score},
            )


class _Warn(Protocol):
    def __call__(self, symbol: str, message: str) -> None: ...


async def _judge(
    stock: TrackedStock,
    filings: Sequence[RawDocument],
    screener: Screener,
    as_of: datetime,
    client: httpx.AsyncClient,
    emit: Emit,
    warn: _Warn,
) -> Catalyst | None:
    used: list[RawDocument] = []
    texts: list[str] = []
    said: list[float] = []  # each document's own keyword score, to order the sources
    attachments = 0
    limit = MAX_DOCUMENTS if screener.reads_attachments else MAX_RULE_DOCUMENTS
    for document in filings:
        if len(used) == limit:
            break
        origin = _origin(document)
        raw = f"{document.title}\n{document.body}"
        if origin is None or origin.match == "exchange":
            text = raw
        else:  # the headline says what happened, so the rules must read it too
            body = _plain(document.body)[:MAX_NEWS_CHARS]
            text = f"{stock.name}\n{_plain(document.title)}. {body}"
        url = _safe_url(document.url)
        wanted = screener.reads_attachments and attachments < MAX_ATTACHMENTS
        if wanted and url and url.lower().endswith((".pdf", ".xml")):
            attachments += 1
            attached = await attachment_text(url, client)
            if attached is None:
                warn(stock.symbol, "an attachment could not be read; its summary is used")
            else:
                text = f"{text}\nAttachment:\n{attached}"
        if hits := scan_for_injection(f"{raw}\n{text}"):
            warn(stock.symbol, f"a filing was quarantined ({', '.join(hits)})")
            continue
        used.append(document)
        texts.append(fence(text))
        said.append(sum(score_filing(*_filing_parts(text)).values()))
    if not used:
        return None

    output = await screener.screen(
        ScreeningContext(
            label=stock.name,
            sector=stock.sector or "Unknown",
            fenced_documents=tuple(texts),
            document_ages_hours=tuple(
                (as_of - d.published_at).total_seconds() / 3600.0 for d in used
            ),
        )
    )
    # An injection that slipped past the input scan often shows up echoed in the output.
    if echoed := scan_for_injection("\n".join((output.summary, *output.key_points))):
        warn(stock.symbol, f"screener output discarded ({', '.join(echoed)})")
        return None

    score = output.catalyst_score
    # What the signal rests on comes first: the first source is the one the report shows.
    order = sorted(range(len(used)), key=lambda n: said[n] * score <= 0)
    used = [used[n] for n in order]
    data = {
        "symbol": stock.symbol,
        "subject": _subject(used[0].body) or sanitize(used[0].title),
        "age_hours": round((as_of - used[0].published_at).total_seconds() / 3600.0, 1),
        "score": round(score, 2),
    }
    if abs(score) < MATERIAL_SCORE:
        emit("agent1", f"{stock.symbol}: nothing material ({score:+.2f})", data)
        return None
    signal = "Positive" if score > 0 else "Negative"
    emit("agent1", f"{stock.symbol}: {signal} catalyst ({score:+.2f})", data)
    return Catalyst(
        symbol=stock.symbol,
        signal="Positive" if score > 0 else "Negative",
        score=score,
        summary=sanitize(output.summary),
        key_points=tuple(sanitize(p) for p in output.key_points[:5]),
        sources=tuple(_source(d, o) for d in used[:MAX_SOURCES] if (o := _origin(d))),
    )

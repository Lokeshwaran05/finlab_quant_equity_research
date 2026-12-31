"""Ingestion of corporate filings, results, regulatory notices and news."""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from typing import Protocol
from xml.etree import ElementTree

import httpx

from .market_calendar import IST
from .schemas import Company, RawDocument
from .security import sanitize

log = logging.getLogger(__name__)
MAX_FEED_BYTES = 5_000_000


@lru_cache(maxsize=1)
def tls_context() -> ssl.SSLContext:
    """httpx's own certificate checks, set up once. Reading the root certificates takes a third of
    a second and blocks the event loop, so a client for each feed must not repeat it."""
    return httpx.create_ssl_context()


@dataclass(slots=True)
class FeedResult:
    documents: list[RawDocument] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class DocumentFeed(Protocol):
    async def fetch(self) -> FeedResult: ...


class RssFeed:
    """Official RSS feeds such as NSE Financial Results. One dead feed does not stop the rest."""

    def __init__(self, urls: Sequence[str], client: httpx.AsyncClient | None = None) -> None:
        self._urls = urls
        self._client = client

    async def fetch(self) -> FeedResult:
        client = self._client or httpx.AsyncClient(
            verify=tls_context(),
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (rss-reader)"},
        )
        result = FeedResult()
        try:
            for url, outcome in zip(
                self._urls,
                await asyncio.gather(
                    *(self._fetch_one(client, url) for url in self._urls), return_exceptions=True
                ),
                strict=True,
            ):
                if isinstance(outcome, BaseException):
                    log.warning("feed %s failed: %s", url, outcome)
                    result.errors.append(f"{url}: {type(outcome).__name__}")
                else:
                    result.documents += outcome
        finally:
            if self._client is None:
                await client.aclose()
        return result

    @staticmethod
    async def _fetch_one(client: httpx.AsyncClient, url: str) -> list[RawDocument]:
        response = await client.get(url)
        response.raise_for_status()
        return parse_rss(response.content, source=url)


def parse_rss(payload: bytes, source: str) -> list[RawDocument]:
    if len(payload) > MAX_FEED_BYTES:
        raise ValueError("feed is implausibly large")
    # RSS needs no DTD, and refusing one rules out entity-expansion attacks.
    if b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
        raise ValueError("feed declares a DTD")
    documents = []
    for item in ElementTree.fromstring(payload).iter("item"):  # noqa: S314 - DTDs refused above
        published = _parse_date(item.findtext("pubDate") or "")
        if published is None:
            continue  # undated text cannot be placed in time, so it is unusable
        documents.append(
            RawDocument(
                source=source,
                title=(item.findtext("title") or "").strip(),
                body=(item.findtext("description") or "").strip(),
                published_at=published,
                url=item.findtext("link"),
            )
        )
    return documents


def _parse_date(text: str) -> datetime | None:
    text = text.strip()
    parsed: datetime | None = None
    try:
        parsed = parsedate_to_datetime(text)
    except ValueError:
        for pattern in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d %b, %Y %z", "%d %b %Y"):
            try:
                parsed = datetime.strptime(text, pattern)  # noqa: DTZ007 - localised below
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    return parsed.replace(tzinfo=IST) if parsed.tzinfo is None else parsed.astimezone(IST)


class JsonlFeed:
    """One ``RawDocument`` per line: archived filings, parsed results, or newsletters."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def fetch(self) -> FeedResult:
        if not self._path.exists():
            return FeedResult()
        lines = (await asyncio.to_thread(self._path.read_text, "utf-8")).splitlines()
        return FeedResult([RawDocument.model_validate_json(line) for line in lines if line.strip()])


class StaticFeed:
    def __init__(self, documents: Sequence[RawDocument]) -> None:
        self._documents = list(documents)

    async def fetch(self) -> FeedResult:
        return FeedResult(list(self._documents))


class CompositeFeed:
    def __init__(self, feeds: Sequence[DocumentFeed]) -> None:
        self._feeds = feeds

    async def fetch(self) -> FeedResult:
        merged = FeedResult()
        for result in await asyncio.gather(*(feed.fetch() for feed in self._feeds)):
            merged.documents += result.documents
            merged.errors += result.errors
        return merged


def select_documents(
    documents: Sequence[RawDocument], company: Company, as_of: datetime, lookback: timedelta
) -> list[RawDocument]:
    """Documents about ``company`` that had already been published at ``as_of``, newest first.

    The upper bound is the first look-ahead guard: a filing from tomorrow must not exist yet.
    """
    names = [n.casefold() for n in (company.symbol, company.company_name, *company.aliases)]
    seen: set[str] = set()
    selected = []
    for document in sorted(documents, key=lambda d: d.published_at, reverse=True):
        if not as_of - lookback <= document.published_at <= as_of:
            continue
        text = sanitize(f"{document.title}\n{document.body}").casefold()
        if document.content_hash not in seen and any(_mentions(text, name) for name in names):
            seen.add(document.content_hash)
            selected.append(document)
    return selected


def _mentions(text: str, name: str) -> bool:
    start = text.find(name)
    while start != -1:
        before = text[start - 1] if start else " "
        after = text[start + len(name)] if start + len(name) < len(text) else " "
        if not before.isalnum() and not after.isalnum():
            return True
        start = text.find(name, start + 1)
    return False

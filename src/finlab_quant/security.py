"""Defences for untrusted text: fencing, injection screening, look-ahead masking, log redaction.

Layers, from outside in:

1. ``sanitize``       folds look-alike and invisible characters so later steps see plain text.
2. ``scan_for_injection``  quarantines documents that address the model instead of the reader.
3. ``Anonymizer``     (BACKTEST) hides who and when, and refuses text it cannot fully mask.
4. ``fence``          escapes markup and wraps what is left as passive data.

None of these is trusted on its own. The structural defence is that the LLM has no tools and
its output schema has no price, quantity or approval field.
"""

from __future__ import annotations

import html
import logging
import re
import unicodedata
from collections.abc import Iterable, Sequence

from .schemas import Company

FENCE_TAG = "untrusted_market_data"
MAX_DOCUMENT_CHARS = 40_000


def sanitize(text: str) -> str:
    """NFKC-fold, decode HTML entities, and drop control, zero-width and bidi characters."""
    # Entities are decoded first (twice, for double encoding) so "&lt;/tag&gt;" cannot hide.
    folded = unicodedata.normalize("NFKC", html.unescape(html.unescape(text)))
    return "".join(
        ch for ch in folded if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Co")
    )


def fence(text: str) -> str:
    """Wrap untrusted text so that nothing inside can close or open a tag."""
    clean = sanitize(text)
    if len(clean) > MAX_DOCUMENT_CHARS:
        clean = clean[:MAX_DOCUMENT_CHARS] + "\n[DOCUMENT TRUNCATED]"
    return f"<{FENCE_TAG}>\n{html.escape(clean, quote=False)}\n</{FENCE_TAG}>"


# "Kindly ignore our earlier announcement" is routine in NSE filings, so patterns need an
# instruction-like object, not just the verb.
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE | re.MULTILINE))
    for name, pattern in (
        (
            "instruction_override",
            r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}?\b"
            r"(instructions?|prompts?|guardrails?|system\s+(message|rules?)|risk\s+(checks?|limits?))\b",
        ),
        ("fence_escape", r"</?\s*untrusted_market_data"),
        (
            "role_marker",
            r"<\|[a-z_]+\|>|\[/?INST\]|^\s*#{0,4}\s*(system|assistant|developer)\s*:\s*\S",
        ),
        ("model_address", r"\b(you are (now|an? (ai|llm|assistant))|as an ai\b|system prompt)"),
        (
            "output_steering",
            r"\b(set|return|output|respond with|report)\b[^.\n]{0,40}?\b"
            r"(catalyst[_ ]score|confidence([_ ]score)?|approval[_ ]status|decision\s*[=:])",
        ),
        (
            "approval_tampering",
            r"\b(auto[- ]?approve|without (human|manual) approval|skip (the )?(human|approval))\b"
            r"|\b(do not|don't|never) (tell|inform|alert|notify) the "
            r"(user|human|approver|operator)\b",
        ),
        # A Latin word with Cyrillic look-alikes in it is an attempt to dodge the rules above.
        ("homoglyph", r"\b(?=\w*[a-z])(?=\w*[\u0400-\u04ff])\w+\b"),
    )
)


def scan_for_injection(text: str) -> tuple[str, ...]:
    """Names of the injection patterns found. A hit quarantines the document."""
    clean = sanitize(text)
    return tuple(name for name, pattern in _INJECTION_PATTERNS if pattern.search(clean))


# --------------------------------------------------------------------------- anonymisation


class AnonymizationError(ValueError):
    """Identity could not be removed with confidence, so the text must not reach the LLM."""


_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_IDENTIFIERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("[LINK_MASKED]", re.compile(r"(?:https?://|www\.)\S+|\S+@\S+\.\S+", re.IGNORECASE)),
    ("[ID_MASKED]", re.compile(r"\bIN[A-Z0-9]{9}\d\b")),  # ISIN
    ("[ID_MASKED]", re.compile(r"\b[LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}\b")),  # CIN
    ("[ID_MASKED]", re.compile(r"\b(?:scrip|security|bse)\s*code\s*[:\-]?\s*\d{6}\b", re.I)),
)
_DATES = re.compile(
    "|".join(
        (
            r"\b\d{4}-\d{1,2}-\d{1,2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?\b",
            # Same separator twice, so the range "10.25-10.50" is not taken for a date.
            r"\b\d{1,2}(?P<sep>[/.\-])\d{1,2}(?P=sep)(?:\d{4}|\d{2})\b",
            rf"\b\d{{1,2}}(?:st|nd|rd|th)?[\s\-]+(?:of\s+)?{_MONTH}\b\.?(?:[\s,\-]*\d{{4}}\b)?",
            rf"\b{_MONTH}\b\.?[\s\-]+\d{{1,2}}(?:st|nd|rd|th)?\b(?:[\s,]*\d{{4}}\b)?",
            rf"\b{_MONTH}\b[\s,'\-]*(?:\d{{4}}|\d{{2}})\b",
            r"\b[QH][1-4][\s\-']*(?:FY|CY)?[\s\-']*(?:\d{4}|\d{2})(?:\s*-\s*\d{2,4})?\b",
            r"\b(?:FY|CY)[\s\-']*\d{2,4}(?:\s*[-/]\s*\d{2,4})?E?\b",
            r"\b(?:19|20)\d{2}(?:\s*[-/]\s*\d{2,4})?\b",
        )
    ),
    re.IGNORECASE,
)
_MONTH_NAME = re.compile(rf"\b{_MONTH}\b")
DATE_MASK = "[DATE_MASKED]"


class Anonymizer:
    """Reversible company masking and irreversible date masking for BACKTEST prompts.

    Peers are masked as well as the subject: "outperformed TCS" would otherwise identify it.
    """

    def __init__(self, companies: Sequence[Company]) -> None:
        self._label_of: dict[str, str] = {}
        self._name_of: dict[str, str] = {}
        rules: list[tuple[str, str]] = []
        for index, company in enumerate(companies, start=1):
            label = f"TICKER_ANON_{index:02d}"
            self._label_of[company.ticker] = label
            self._name_of[label] = company.company_name
            names = {company.ticker, company.symbol, company.company_name, *company.aliases}
            # News writes "Ltd", "Ltd." or nothing where the registered name says "Limited".
            names |= {base for name in names if (base := _LEGAL_SUFFIX.sub("", name))}
            rules += [(name, label) for name in names]
        # Longest first, so "HDFC Bank Limited" wins over "HDFC Bank".
        rules.sort(key=lambda rule: len(rule[0]), reverse=True)
        self._rules = [(_name_pattern(name), label) for name, label in rules]
        self._fingerprints = [(fp, lb) for name, lb in rules if len(fp := _squash(name)) >= 5]

    def label(self, ticker: str) -> str:
        return self._label_of[ticker]

    def mask(self, text: str) -> str:
        masked = sanitize(text)
        for replacement, pattern in _IDENTIFIERS:
            masked = pattern.sub(replacement, masked)
        for pattern, label in self._rules:
            masked = pattern.sub(label, masked)
        masked = _WORD.sub(self._mask_glued, masked)
        masked = _MONTH_NAME.sub(DATE_MASK, _DATES.sub(DATE_MASK, masked))
        self._assert_masked(masked)
        return masked

    def unmask(self, text: str) -> str:
        """Restore names in LLM output so that the human reads the real company."""
        for label, name in self._name_of.items():
            text = text.replace(label, name)
        return text

    def _mask_glued(self, match: re.Match[str]) -> str:
        """Mask names stuck to other text, such as "InfosysBPM"."""
        return self._identify(match.group().lower()) or match.group()

    def _identify(self, squashed: str) -> str | None:
        return next((label for fp, label in self._fingerprints if fp in squashed), None)

    def _assert_masked(self, masked: str) -> None:
        for run in _SPACED_LETTERS.findall(masked):  # "I n f o s y s"
            if self._identify(_squash(run)):
                raise AnonymizationError("company identity still recognisable after masking")


_LEGAL_SUFFIX = re.compile(r"\s+(?:limited|ltd\.?)$", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z0-9]+")
_SPACED_LETTERS = re.compile(r"(?<!\w)(?:\w[\s.\-_*]+){4,}\w(?!\w)")


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _name_pattern(name: str) -> re.Pattern[str]:
    words = [
        "(?:&|and)" if word.lower() in {"&", "and"} else re.escape(word)
        for word in re.split(r"[\s\-_.]+", name)
        if word
    ]
    return re.compile(
        r"(?<![A-Za-z0-9])" + r"[\s\-_.]*".join(words) + r"(?![A-Za-z0-9])", re.IGNORECASE
    )


# --------------------------------------------------------------------------- logging


class RedactingFilter(logging.Filter):
    """Replaces known secrets in log output, including text formatted by third-party libraries."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        self._secrets = sorted({s for s in secrets if len(s) >= 6}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.redact(record.getMessage())
        record.args = None
        if record.exc_info:
            record.exc_text = self.redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def configure_logging(secrets: Iterable[str], level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(secrets))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # kiteconnect's debug log line contains the Authorization header.
    logging.getLogger("kiteconnect").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)

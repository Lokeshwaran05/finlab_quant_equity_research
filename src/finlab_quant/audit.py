"""Append-only, tamper-evident JSONL audit trail.

Each line carries the previous line's hash, keyed with ``AUDIT_HMAC_KEY``. Editing, removing
or reordering a line breaks the chain, and without the key the chain cannot be rebuilt.
Removing lines from the *end* leaves a valid shorter chain; detect that by comparing
``AuditTrail.head`` with a copy kept elsewhere (``verify_audit_log(expected_head=...)``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from .file_lock import locked
from .market_calendar import now_ist
from .schemas import AuditRecord, canonical_json

GENESIS_HASH = "0" * 64


class AuditIntegrityError(RuntimeError):
    """The audit file does not match its own hash chain."""


class AuditTrail:
    def __init__(self, path: Path, key: SecretStr) -> None:
        self.path = path
        self._key = key.get_secret_value().encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            verify_audit_log(path, key)

    def append(self, event: str, subject: str, payload: dict[str, Any]) -> AuditRecord:
        """Durably add one record. The lock lets the CLI and webhook processes share a file."""
        # Without O_BINARY, Windows would write CRLF line endings.
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        descriptor = os.open(self.path, flags, 0o600)
        with os.fdopen(descriptor, "r+b") as handle, locked(descriptor):
            last = _last_record(handle)
            unsigned = {
                "sequence": last.sequence + 1 if last else 0,
                "timestamp": now_ist().isoformat(),
                "event": event,
                "subject": subject,
                "payload": payload,
                "previous_hash": last.record_hash if last else GENESIS_HASH,
            }
            line = canonical_json({**unsigned, "record_hash": _digest(unsigned, self._key)})
            handle.write(line.encode() + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        return AuditRecord.model_validate_json(line)

    @property
    def head(self) -> str:
        if not self.path.exists():
            return GENESIS_HASH
        with self.path.open("rb") as handle:
            last = _last_record(handle)
        return last.record_hash if last else GENESIS_HASH


def verify_audit_log(path: Path, key: SecretStr, expected_head: str | None = None) -> int:
    """Check the whole chain and return the number of records."""
    raw_key = key.get_secret_value().encode()
    previous, count = GENESIS_HASH, 0
    with path.open("rb") as handle:
        for count, line in enumerate(handle, start=1):
            try:
                record = AuditRecord.model_validate_json(line)
            except ValueError as exc:
                raise AuditIntegrityError(f"line {count} is not a valid audit record") from exc
            # Hash the bytes as stored, not a re-serialised model, so any edit is visible.
            stored = _loads(line)
            claimed = stored.pop("record_hash")
            if record.sequence != count - 1 or record.previous_hash != previous:
                raise AuditIntegrityError(f"chain broken at line {count}")
            if not hmac.compare_digest(claimed, _digest(stored, raw_key)):
                raise AuditIntegrityError(f"line {count} has been altered")
            previous = record.record_hash
    if expected_head is not None and previous != expected_head:
        raise AuditIntegrityError("log head differs from the expected head; records are missing")
    return count


def _digest(unsigned: dict[str, Any], key: bytes) -> str:
    return hmac.new(key, canonical_json(unsigned).encode(), hashlib.sha256).hexdigest()


def _loads(line: bytes) -> dict[str, Any]:
    data = json.loads(line)
    if not isinstance(data, dict):
        raise AuditIntegrityError("audit line is not an object")
    return data


def _last_record(handle: Any) -> AuditRecord | None:
    """Read the final line without scanning the whole file."""
    size = handle.seek(0, os.SEEK_END)
    if size == 0:
        return None
    block, tail = 4096, b""
    position = size
    while position > 0 and tail.rstrip(b"\n").count(b"\n") == 0:
        step = min(block, position)
        position -= step
        handle.seek(position)
        tail = handle.read(step) + tail
    return AuditRecord.model_validate_json(tail.rstrip(b"\n").rsplit(b"\n", 1)[-1])

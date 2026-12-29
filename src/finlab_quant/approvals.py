"""Signing and verification of human decisions.

Each approver holds their own key and signs the exact content they reviewed. The gateway
checks the signature on receipt and the broker adapter checks it again on every order.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal

from pydantic import SecretStr

from .schemas import ApprovalDecision, ApprovalRequest

CLOCK_SKEW = timedelta(seconds=30)


class ApprovalError(PermissionError):
    """The decision is not a valid human approval of this exact proposal."""


def _hmac_hex(key: SecretStr, message: str) -> str:
    return hmac.new(key.get_secret_value().encode(), message.encode(), hashlib.sha256).hexdigest()


def sign_decision(
    request: ApprovalRequest,
    action: Literal["APPROVE", "REJECT"],
    *,
    approver_id: str,
    key: SecretStr,
    decided_at: datetime,
    reason: str = "",
) -> ApprovalDecision:
    unsigned = ApprovalDecision(
        proposal_id=request.proposal.proposal_id,
        content_digest=request.content_digest,
        action=action,
        approver_id=approver_id,
        decided_at=decided_at,
        reason=reason,
        signature="0" * 64,
    )
    signature = _hmac_hex(key, unsigned.signing_payload())
    return ApprovalDecision.model_validate({**unsigned.model_dump(), "signature": signature})


def sign_http_get(path: str, timestamp: str, key: SecretStr) -> str:
    """Signature for the webhook's read endpoints (header ``X-Signature``)."""
    return _hmac_hex(key, f"GET\n{path}\n{timestamp}")


class ApproverRegistry:
    def __init__(self, keys: Mapping[str, SecretStr]) -> None:
        if not keys:
            raise ApprovalError("no approvers configured; set HITL_APPROVER_KEYS")
        self._keys = dict(keys)

    def _key(self, approver_id: str) -> SecretStr:
        try:
            return self._keys[approver_id]
        except KeyError:
            raise ApprovalError("unknown approver or bad signature") from None

    def authenticate(self, approver_id: str, key: SecretStr) -> None:
        """For local administrative actions, where the human types their key."""
        known = self._key(approver_id).get_secret_value().encode()
        if not hmac.compare_digest(known, key.get_secret_value().encode()):
            raise ApprovalError("unknown approver or bad signature")

    def verify_http_get(
        self, approver_id: str, path: str, timestamp: str, signature: str, now: datetime
    ) -> None:
        expected = sign_http_get(path, timestamp, self._key(approver_id))
        if not hmac.compare_digest(expected.encode(), signature.encode()):
            raise ApprovalError("unknown approver or bad signature")
        try:
            age = abs(now - datetime.fromisoformat(timestamp))
        except (ValueError, TypeError) as exc:
            raise ApprovalError("X-Timestamp must be ISO 8601 with an offset") from exc
        if age > CLOCK_SKEW:
            raise ApprovalError("request timestamp is not current")

    def verify(self, request: ApprovalRequest, decision: ApprovalDecision) -> None:
        """Raise unless ``decision`` is an authentic, timely answer to exactly ``request``."""
        expected = _hmac_hex(self._key(decision.approver_id), decision.signing_payload())
        if not hmac.compare_digest(expected, decision.signature):
            raise ApprovalError("unknown approver or bad signature")
        if decision.proposal_id != request.proposal.proposal_id:
            raise ApprovalError("decision is for a different proposal")
        if decision.content_digest != request.content_digest:
            raise ApprovalError("proposal content differs from what the approver signed")
        if not request.created_at - CLOCK_SKEW <= decision.decided_at <= request.expires_at:
            raise ApprovalError("decision was made outside the approval window")
        if (
            decision.action == "APPROVE"
            and request.proposal.approval_status != "PENDING_HUMAN_APPROVAL"
        ):
            raise ApprovalError("proposal was never eligible for approval")

"""Pydantic v2 contracts for agent state, approvals, orders and audit records.

Every model is strict (no silent coercion), frozen, and rejects unknown fields. Data that
crosses a process boundary is parsed with ``model_validate_json``: strict JSON mode still
accepts ISO timestamps and arrays-as-tuples, which strict Python mode does not.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date
from typing import Annotated, Any, Literal, Self, TypeVar

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

ExecutionMode = Literal["BACKTEST", "PAPER", "LIVE_HITL"]
Decision = Literal["BUY", "SELL", "HOLD"]
ApprovalStatus = Literal[
    "PENDING_HUMAN_APPROVAL", "APPROVED", "REJECTED", "HALTED_BY_CIRCUIT_BREAKER"
]
Sector = Literal[
    "NIFTY_IT", "NIFTY_BANK", "NIFTY_PHARMA", "NIFTY_ENERGY", "NIFTY_FMCG", "NIFTY_AUTO"
]
OrderLeg = Literal["ENTRY", "PROTECTIVE_STOP", "EMERGENCY_EXIT"]
Side = Literal["BUY", "SELL"]


def _check_uuid(value: str) -> str:
    if str(uuid.UUID(value)) != value:
        raise ValueError("must be a canonical UUID string")
    return value


Ticker = Annotated[str, Field(pattern=r"^(NSE|BSE):[A-Z0-9][A-Z0-9&\-]{0,29}$")]
UuidStr = Annotated[str, AfterValidator(_check_uuid)]
Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Price = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Finite = Annotated[float, Field(allow_inf_nan=False)]
Unit = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
SignedUnit = Annotated[float, Field(ge=-1, le=1, allow_inf_nan=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class SignalStrength(StrictModel):
    """How far the indicators lean one way. A summary of the signals, not a probability."""

    direction: Literal["Bullish", "Bearish", "Neutral"]
    label: Literal["Strong", "Weak", "Neutral"]
    percent: int = Field(ge=0, le=100)
    agreeing: int = Field(ge=0)  # indicators that lean the same way as the average
    total: int = Field(ge=1)
    text: str


M = TypeVar("M", bound=BaseModel)


def to_plain(model: BaseModel) -> dict[str, Any]:
    """Model -> plain JSON types. Checkpoints hold only these, never Python objects."""
    return model.model_dump(mode="json")


def from_plain(cls: type[M], data: Any) -> M:
    """Inverse of :func:`to_plain`, re-running full validation."""
    return cls.model_validate_json(json.dumps(data))


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- inputs


class Company(StrictModel):
    ticker: Ticker
    company_name: str = Field(min_length=1)
    sector: Sector
    aliases: tuple[str, ...] = ()

    @property
    def symbol(self) -> str:
        return self.ticker.split(":", 1)[1]


class RawDocument(StrictModel):
    """A piece of external text. Untrusted by definition."""

    source: str
    title: str
    body: str
    published_at: AwareDatetime
    url: str | None = None

    @property
    def content_hash(self) -> str:
        return sha256_hex(f"{self.source}\n{self.title}\n{self.body}")


class InstrumentSnapshot(StrictModel):
    ticker: Ticker
    last_price: float = Field(gt=0, allow_inf_nan=False)
    previous_close: float = Field(gt=0, allow_inf_nan=False)
    lower_circuit: float = Field(gt=0, allow_inf_nan=False)
    upper_circuit: float = Field(gt=0, allow_inf_nan=False)
    tick_size: float = Field(gt=0, allow_inf_nan=False)
    as_of: AwareDatetime


class Tick(StrictModel):
    ticker: Ticker
    last_price: Finite
    timestamp: AwareDatetime


class Heartbeat(StrictModel):
    """Emitted when no tick arrived, so time-based rules still run on illiquid stocks."""

    timestamp: AwareDatetime


# --------------------------------------------------------------------------- LLM outputs


class ScreenerOutput(StrictModel):
    """What the screening LLM may return. It carries no prices, sizes or approvals."""

    catalyst_score: SignedUnit = Field(
        description="-1 strongly negative, 0 neutral or no evidence, +1 strongly positive"
    )
    summary: str = Field(description="Two or three sentences on the fundamental catalyst")
    key_points: list[str] = Field(description="Up to five short factual points")


class StrategyVerdict(StrictModel):
    """What the strategy LLM may return. Bounds and quantity are computed in code."""

    decision: Decision
    rationale: str = Field(description="Three or four sentences linking catalyst and signals")
    confidence: Unit


# --------------------------------------------------------------------------- agent state


class CompanyScreening(StrictModel):
    ticker: Ticker
    status: Literal["OK", "NO_DATA", "FAILED"]
    catalyst_score: SignedUnit = 0.0
    summary: str
    key_points: tuple[str, ...] = ()
    document_hashes: tuple[Sha256Hex, ...] = ()
    security_flags: tuple[str, ...] = ()


class TechnicalReport(StrictModel):
    ticker: Ticker
    sector: Sector
    algo_strategy: str
    bar_count: int = Field(ge=0)
    last_close: Price
    values: dict[str, Finite]
    signals: dict[str, SignedUnit]
    composite_score: SignedUnit
    volatility: float = Field(gt=0, allow_inf_nan=False)
    bars_hash: Sha256Hex


class MarketContext(StrictModel):
    """Whole-market backdrop from the session before the decision date. Advisory only."""

    session: date
    advances: int = Field(ge=0)
    declines: int = Field(ge=0)
    breadth: SignedUnit
    benchmark_trend: SignedUnit
    sector_trends: dict[Sector, SignedUnit]

    def signals_for(self, sector: Sector) -> dict[str, float]:
        """Scale-free and undated, so a backtest prompt does not reveal the period."""
        return {
            "market_breadth": self.breadth,
            "nifty50_trend": self.benchmark_trend,
            "sector_index_trend": self.sector_trends[sector],
        }


class ExecutionBounds(StrictModel):
    """Limits the human approves. The tick watcher may act only inside them."""

    entry_zone: tuple[Price, Price]
    stop_loss: Price
    target_price: Price
    quantity: int = Field(ge=0)
    # LIMIT only: a MARKET entry could fill outside the range the human approved.
    order_type: Literal["LIMIT"] = "LIMIT"
    # Intraday only: the watcher is flat by SQUARE_OFF and cash shorts cannot be carried.
    product: Literal["MIS"] = "MIS"


class TradeThesis(StrictModel):
    ticker: Ticker
    decision: Decision
    algo_strategy: str
    rationale: str
    confidence: Unit
    bounds: ExecutionBounds


class RiskCheck(StrictModel):
    name: str
    passed: bool
    detail: str
    warning: bool = False  # does not block, but the approver must see it


class RiskReport(StrictModel):
    checks: tuple[RiskCheck, ...]
    passed: bool
    kill_switch_tripped: bool
    evaluated_at: AwareDatetime


# --------------------------------------------------------------------------- final output


class TradeProposal(StrictModel):
    """The required output schema of every analysis cycle."""

    proposal_id: UuidStr
    company_name: str
    ticker: Ticker
    sector: str
    fundamental_summary: str
    indicators_applied: list[str]
    indicator_values: dict[str, Finite]
    algo_strategy: str
    decision: Decision
    entry_price_range: tuple[Price, Price]
    stop_loss: Price
    target_price: Price
    suggested_qty: int = Field(ge=0)
    confidence_score: Unit
    risk_checks_passed: bool
    approval_status: ApprovalStatus
    execution_mode: ExecutionMode

    @model_validator(mode="after")
    def _is_coherent(self) -> Self:
        low, high = self.entry_price_range
        if low > high:
            raise ValueError("entry_price_range must be (low, high)")
        if self.decision == "HOLD" and self.suggested_qty != 0:
            raise ValueError("HOLD must have suggested_qty == 0")
        if self.approval_status in ("PENDING_HUMAN_APPROVAL", "APPROVED"):
            if self.decision == "HOLD":
                raise ValueError("HOLD is not actionable and cannot await or receive approval")
            if not self.risk_checks_passed:
                raise ValueError("a proposal that failed risk checks cannot be approvable")
        if self.risk_checks_passed and self.decision != "HOLD":
            ordered = (
                self.stop_loss < low and high < self.target_price
                if self.decision == "BUY"
                else self.target_price < low and high < self.stop_loss
            )
            if not ordered or self.suggested_qty < 1:
                raise ValueError("risk-passed trade has inconsistent stop, target or quantity")
        return self

    def with_status(self, status: ApprovalStatus) -> TradeProposal:
        """Copy with a new status, fully re-validated (``model_copy`` would skip that)."""
        return TradeProposal.model_validate({**self.model_dump(), "approval_status": status})


# --------------------------------------------------------------------------- HITL


class ApprovalRequest(StrictModel):
    """Everything the human sees before deciding, bound together by ``content_digest``."""

    proposal: TradeProposal
    rationale: str
    bounds: ExecutionBounds
    risk_report: RiskReport
    signals: dict[str, SignedUnit]
    market_signals: dict[str, SignedUnit] = Field(default_factory=dict)
    security_flags: tuple[str, ...]
    market_time: AwareDatetime
    created_at: AwareDatetime
    expires_at: AwareDatetime

    @property
    def content_digest(self) -> str:
        """Hash of the full content. An approval signs this, so an edit voids the approval."""
        return sha256_hex(canonical_json(to_plain(self)))

    @property
    def trade_date(self) -> date:
        return self.market_time.date()

    @property
    def idempotency_key(self) -> str:
        """sha256(ticker + date + strategy + decision), '|'-joined so fields cannot run together."""
        p = self.proposal
        parts = (p.ticker, self.trade_date.isoformat(), p.algo_strategy, p.decision)
        return sha256_hex("|".join(parts))


class ApprovalDecision(StrictModel):
    """A human's signed answer. ``signature`` is an HMAC with that approver's own key."""

    proposal_id: UuidStr
    content_digest: Sha256Hex
    action: Literal["APPROVE", "REJECT"]
    approver_id: str = Field(min_length=1, max_length=64)
    decided_at: AwareDatetime
    reason: str = Field(default="", max_length=500)
    signature: Sha256Hex

    def signing_payload(self) -> str:
        return canonical_json(self.model_dump(mode="json", exclude={"signature"}))


class ApprovedTicket(StrictModel):
    """Proof of approval. ``BrokerAdapter`` re-verifies it on every order call."""

    request: ApprovalRequest
    decision: ApprovalDecision

    @property
    def ticker(self) -> str:
        return self.request.proposal.ticker

    @property
    def side(self) -> Side:
        decision = self.request.proposal.decision
        if decision == "HOLD":
            raise ValueError("HOLD has no side")
        return decision

    @property
    def exit_side(self) -> Side:
        return "SELL" if self.side == "BUY" else "BUY"


# --------------------------------------------------------------------------- orders


class KiteOrderRequest(StrictModel):
    """Maps one-to-one onto ``KiteConnect.place_order`` keyword arguments."""

    variety: Literal["regular"] = "regular"
    exchange: Literal["NSE", "BSE"]
    tradingsymbol: str
    transaction_type: Side
    quantity: int = Field(gt=0)
    product: Literal["MIS"] = "MIS"
    order_type: Literal["LIMIT", "MARKET", "SL-M"]
    validity: Literal["DAY", "IOC"] = "DAY"
    price: float | None = Field(default=None, gt=0)
    trigger_price: float | None = Field(default=None, gt=0)
    # Exchanges reject API MARKET / SL-M orders without protection. -1 = broker default band.
    market_protection: int | None = Field(default=None, ge=-1, le=100)
    tag: str = Field(pattern=r"^[A-Za-z0-9]{1,20}$")

    @model_validator(mode="after")
    def _fields_match_order_type(self) -> Self:
        if (self.order_type == "LIMIT") != (self.price is not None):
            raise ValueError("price is required for LIMIT and invalid otherwise")
        if (self.order_type == "SL-M") != (self.trigger_price is not None):
            raise ValueError("trigger_price is required for SL-M and invalid otherwise")
        needs_protection = self.order_type in ("MARKET", "SL-M")
        if needs_protection != bool(self.market_protection):
            raise ValueError("market_protection must be non-zero for MARKET/SL-M, absent for LIMIT")
        return self

    def to_kite_params(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class OrderState(StrictModel):
    order_id: str
    status: str
    filled_quantity: int = Field(default=0, ge=0)
    average_price: Price = 0.0
    message: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.status in ("COMPLETE", "REJECTED", "CANCELLED")


ExecutionOutcome = Literal[
    "TARGET_HIT",
    "STOP_LOSS_HIT",
    "SQUARED_OFF",
    "EMERGENCY_EXITED",
    "NOT_FILLED",
    "INVALIDATED_STOP_BREACHED",
    "INVALIDATED_FLASH_MOVE",
    "DISARMED_BY_KILL_SWITCH",
    "EXPIRED_NO_ENTRY",
    "ENTRY_REJECTED",
    "ENTRY_STATE_UNKNOWN",
    "PRE_TRADE_CHECK_FAILED",
    "UNPROTECTED_POSITION",
]


class ExecutionReport(StrictModel):
    proposal_id: UuidStr
    ticker: Ticker
    outcome: ExecutionOutcome
    detail: str = ""
    quantity: int = Field(default=0, ge=0)
    entry_price: Price | None = None
    exit_price: Price | None = None
    gross_pnl: Finite | None = None


# --------------------------------------------------------------------------- audit


class AuditRecord(StrictModel):
    sequence: int = Field(ge=0)
    timestamp: AwareDatetime
    event: str
    subject: str
    payload: dict[str, Any]
    previous_hash: str
    record_hash: str

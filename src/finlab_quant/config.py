"""Engine-level safety lock and environment-driven settings.

Credentials come only from the environment (or an untracked ``.env``) and are held as
``SecretStr`` so that printing or logging a ``Settings`` object never reveals them.
"""

from __future__ import annotations

from datetime import time
from pathlib import Path
from typing import Final, Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REQUIRE_HUMAN_APPROVAL: Final[bool] = True
"""Engine lock. This is not a feature flag: no code path skips approval when it is false.
Flipping it only makes ``assert_human_approval_lock`` raise, so the engine stops."""

BarInterval = Literal["5minute", "15minute", "60minute"]


class EngineLockError(RuntimeError):
    """The human-approval lock has been tampered with; nothing may trade."""


def assert_human_approval_lock() -> None:
    if REQUIRE_HUMAN_APPROVAL is not True:
        raise EngineLockError("REQUIRE_HUMAN_APPROVAL must be True; refusing to operate")


class Settings(BaseSettings):
    """All tunables. Every field maps to an environment variable of the same name."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
    )

    # --- Safety lock (declared so that an operator who tries to disable it gets an error) ---
    require_human_approval: bool = True

    # --- Zerodha Kite Connect ---
    kite_api_key: SecretStr | None = None
    kite_api_secret: SecretStr | None = None
    kite_access_token: SecretStr | None = None

    # --- LLM ---
    llm_provider: Literal["anthropic", "rules"] = "anthropic"
    llm_model: str | None = None
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_max_tokens: int = Field(default=16_000, ge=1_024)
    llm_timeout_seconds: float = Field(default=180.0, gt=0)
    anthropic_api_key: SecretStr | None = None
    max_concurrent_agents: int = Field(default=8, ge=1, le=64)

    # --- Human approval ---
    hitl_approver_keys: dict[str, SecretStr] = Field(default_factory=dict)
    approval_ttl_seconds: int = Field(default=900, ge=30, le=14_400)
    hitl_notify_url: str | None = None
    slack_webhook_url: SecretStr | None = None  # anyone holding this URL can post

    # --- Audit and state ---
    audit_hmac_key: SecretStr | None = None
    state_dir: Path = Path("var")

    # --- Data ---
    data_dir: Path = Path("var/data")
    universe_file: Path | None = None
    bar_interval: BarInterval = "15minute"
    bar_lookback_days: int = Field(default=45, ge=5, le=180)
    feed_urls: list[str] = Field(
        default_factory=lambda: [
            "https://nsearchives.nseindia.com/content/RSS/Financial_Results.xml",
            "https://www.sebi.gov.in/sebirss.xml",
        ]
    )
    nse_mcp_url: SecretStr | None = None  # secret because some servers put a key in the URL
    nse_mcp_token: SecretStr | None = None
    # Daily scan only: live prices and fundamentals.
    nse_live_mcp_url: SecretStr | None = None
    nse_live_mcp_token: SecretStr | None = None
    tickertape_mcp_url: SecretStr | None = None
    tickertape_mcp_token: SecretStr | None = None
    # Read by the daily scan as well as FEED_URLS and NSE's announcements.
    scan_official_feeds: list[str] = Field(
        default_factory=lambda: [
            "https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml",
            "https://nsearchives.nseindia.com/content/RSS/Corporate_action.xml",
            "https://www.rbi.org.in/pressreleases_rss.xml",
            # "reg=3" keeps the English releases; without it PIB redirects to Hindi.
            "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3&reg=3",
        ]
    )
    # Newspapers: shown as news reports, not filings. Only these papers' domains are accepted.
    scan_news_feeds: list[str] = Field(
        default_factory=lambda: [
            "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
            "https://economictimes.indiatimes.com/news/company/rssfeeds/2143429.cms",
            "https://www.livemint.com/rss/companies",
            "https://www.thehindubusinessline.com/companies/feeder/default.rss",
        ]
    )
    scan_index: str = "Nifty 50"
    scan_poll_minutes: int = Field(default=15, ge=0, le=240)  # 0 switches collection off
    # While the page is in view: prices this often, and a new scan this often. 0 seconds: off.
    scan_watch_seconds: int = Field(default=60, ge=0, le=900)
    scan_refresh_minutes: int = Field(default=5, ge=1, le=240)
    # Live price checks for paper trades while the market is open. 0 switches tracking off.
    scan_track_seconds: int = Field(default=60, ge=0, le=900)
    # Each day has its own file; the page loads this many of the newest. Older ones are kept.
    scan_log_days: int = Field(default=10, ge=1, le=366)
    news_lookback_hours: int = Field(default=72, ge=1, le=24 * 120)

    # --- Risk ---
    trading_capital_inr: float = Field(default=1_000_000.0, gt=0)
    max_capital_per_trade_inr: float = Field(default=100_000.0, gt=0)
    risk_per_trade_pct: float = Field(default=0.5, gt=0, le=5)
    max_daily_drawdown_pct: float = Field(default=2.0, gt=0, le=20)
    min_reward_risk: float = Field(default=1.5, ge=1)
    target_reward_risk: float = Field(default=2.0, ge=1)
    stop_volatility_multiple: float = Field(default=1.5, gt=0)
    min_confidence: float = Field(default=0.5, ge=0, le=1)
    max_group_exposure_pct: float = Field(default=20.0, gt=0, le=100)
    group_table: Path = Path("Neo4J/equity/exports/company_groups.csv")

    # --- Company and mutual fund graphs. Used only by scripts in Neo4J/, never while trading. ---
    neo4j_uri: str = "neo4j://127.0.0.1:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr | None = None
    neo4j_database: str = "neo4j"
    neo4j_fund_database: str = "indiamutualfunds"
    backup_dir: Path | None = None

    # --- Session (IST). Square-off is well before 15:15 because exchange closing-auction
    # schedules and broker MIS auto-square-off times have both moved; see README. ---
    market_open: time = time(9, 15)
    market_close: time = time(15, 30)
    entry_cutoff: time = time(14, 45)
    square_off: time = time(15, 5)

    # --- Tick watcher ---
    flash_move_pct: float = Field(default=3.0, gt=0)
    flash_window_seconds: int = Field(default=60, ge=1)
    max_tick_age_seconds: float = Field(default=5.0, gt=0)
    drawdown_poll_seconds: float = Field(default=5.0, gt=0)
    stop_confirm_seconds: float = Field(default=3.0, gt=0)

    # --- Simulation (BACKTEST and PAPER) ---
    sim_slippage_bps: float = Field(default=2.0, ge=0)
    sim_cost_bps_per_side: float = Field(default=5.0, ge=0)

    @property
    def tickertape_store(self) -> Path:
        """Where ``finlab-quant tickertape-login`` keeps the sign-in."""
        return self.state_dir / "daily_scan" / "tickertape_oauth"

    @property
    def tickertape_tool(self) -> str | None:
        """The built-in fundamentals tool, once there is a token or a saved sign-in."""
        signed_in = self.tickertape_mcp_token or (self.tickertape_store / "oauth.sqlite3").is_file()
        return "in_screen_stocks_read" if signed_in else None

    @field_validator("require_human_approval")
    @classmethod
    def _approval_cannot_be_disabled(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("REQUIRE_HUMAN_APPROVAL cannot be disabled")
        return value

    @field_validator("hitl_approver_keys")
    @classmethod
    def _approver_keys_are_strong(cls, value: dict[str, SecretStr]) -> dict[str, SecretStr]:
        for approver, key in value.items():
            if len(key.get_secret_value()) < 24:
                raise ValueError(f"approver key for {approver!r} must be at least 24 characters")
        return value

    @field_validator("nse_mcp_url", "nse_live_mcp_url", "tickertape_mcp_url")
    @classmethod
    def _mcp_url_is_encrypted(
        cls, value: SecretStr | None, info: ValidationInfo
    ) -> SecretStr | None:
        if value is not None and not value.get_secret_value().startswith(
            ("https://", "http://127.0.0.1:", "http://localhost:")
        ):
            name = str(info.field_name).upper()
            raise ValueError(f"{name} must use https (http only on localhost)")
        return value

    @field_validator("slack_webhook_url")
    @classmethod
    def _slack_url_is_slack(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().startswith(
            ("https://hooks.slack.com/", "https://hooks.slack-gov.com/")
        ):
            raise ValueError("SLACK_WEBHOOK_URL must start with https://hooks.slack.com/")
        return value

    @field_validator("audit_hmac_key")
    @classmethod
    def _audit_key_is_strong(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 24:
            raise ValueError("AUDIT_HMAC_KEY must be at least 24 characters")
        return value

    @model_validator(mode="after")
    def _limits_are_coherent(self) -> Settings:
        if self.max_capital_per_trade_inr > self.trading_capital_inr:
            raise ValueError("MAX_CAPITAL_PER_TRADE_INR exceeds TRADING_CAPITAL_INR")
        if self.target_reward_risk < self.min_reward_risk:
            raise ValueError("TARGET_REWARD_RISK is below MIN_REWARD_RISK")
        if not self.market_open < self.entry_cutoff < self.square_off < self.market_close:
            raise ValueError("need MARKET_OPEN < ENTRY_CUTOFF < SQUARE_OFF < MARKET_CLOSE")
        return self

    def secret_values(self) -> list[str]:
        """Raw secret strings, for the log redaction filter only."""
        secrets = [
            self.kite_api_key,
            self.kite_api_secret,
            self.kite_access_token,
            self.anthropic_api_key,
            self.audit_hmac_key,
            self.slack_webhook_url,
            self.nse_mcp_url,
            self.nse_mcp_token,
            self.nse_live_mcp_url,
            self.nse_live_mcp_token,
            self.tickertape_mcp_url,
            self.tickertape_mcp_token,
            self.neo4j_password,
            *self.hitl_approver_keys.values(),
        ]
        return [s.get_secret_value() for s in secrets if s is not None and s.get_secret_value()]

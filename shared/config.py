"""Config loading: tomllib for config.toml, Pydantic for .env. Shared by ingest and api."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import field_validator
from pydantic_settings import BaseSettings


# ---------------------------------------------------------------------------
# .env — Pydantic validates; missing or empty key is a loud error
# ---------------------------------------------------------------------------

class Secrets(BaseSettings):
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

    tiingo_token: str
    marketaux_token: str
    anthropic_api_key: str
    sec_user_agent: str

    @field_validator("*", mode="before")
    @classmethod
    def _reject_empty(cls, v: Any, info: Any) -> Any:
        if isinstance(v, str) and v.strip() == "":
            raise ValueError(f"{info.field_name} must not be empty")
        return v


# ---------------------------------------------------------------------------
# config.toml — typed dataclasses, attribute access, no silent None
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class UniverseConfig:
    sector_name: str
    benchmark_symbol: str
    min_avg_volume: int
    volume_lookback_days: int
    movers_best_n: int
    movers_worst_n: int
    movers_other_n: int


@dataclass(frozen=True, slots=True)
class WindowsConfig:
    weekly_trading_days: int
    mom_anchor: str
    yoy_anchor: str
    news_proximity_days: int
    backfill_years: int


@dataclass(frozen=True, slots=True)
class ScheduleConfig:
    timezone: str
    run_at: str


@dataclass(frozen=True, slots=True)
class TiingoRateLimit:
    per_hour: int
    per_day: int
    max_calls_per_run: int
    backoff_base_secs: int
    max_retries: int


@dataclass(frozen=True, slots=True)
class MarketauxRateLimit:
    per_day: int
    max_calls_per_run: int
    symbols_per_call: int
    page_limit: int


@dataclass(frozen=True, slots=True)
class SectorNewsRateLimit:
    gdelt_enabled: bool
    min_interval_secs: int
    max_records: int
    max_calls_per_run: int


@dataclass(frozen=True, slots=True)
class SecRateLimit:
    requests_per_sec: int
    max_calls_per_run: int


@dataclass(frozen=True, slots=True)
class RateLimitsConfig:
    tiingo: TiingoRateLimit
    marketaux: MarketauxRateLimit
    sector_news: SectorNewsRateLimit
    sec: SecRateLimit


@dataclass(frozen=True, slots=True)
class NewsConfig:
    match_score_floor: float
    primary_requires_title: bool
    enforce_source_allowlist: bool
    store_mentions: bool
    dedupe_title_window_hours: int
    first_run_lookback_days: int


@dataclass(frozen=True, slots=True)
class SummariesConfig:
    enabled: bool
    model: str
    max_articles_per_run: int
    basis: str
    max_output_tokens: int


@dataclass(frozen=True, slots=True)
class FundamentalsConfig:
    statutory_tax_rate: float
    effective_tax_rate_max: float
    interest_expense_floor: int
    net_income_floor: int
    include_leases_in_net_debt: bool
    quarter_duration_days: tuple[int, int]
    annual_duration_days: tuple[int, int]
    half_year_duration_days: tuple[int, int]
    nine_month_duration_days: tuple[int, int]
    fiscal_calendar_tolerance_days: int
    lease_carry_forward_days: int
    history_years: int
    commercial_paper_tolerance: float


@dataclass(frozen=True, slots=True)
class ThresholdsConfig:
    receivables_vs_revenue_pp: float
    receivables_consecutive_qtrs: int
    inventory_vs_revenue_pp: float
    inventory_consecutive_qtrs: int
    ocf_to_ni_ratio: float
    ocf_to_ni_quarters_of_four: int
    sbc_to_revenue_pct: float
    goodwill_growth_pct: float
    goodwill_roic_decline_qtrs: int
    governance_8k_items: tuple[str, ...]
    governance_lookback_days: int


@dataclass(frozen=True, slots=True)
class RunConfig:
    degraded_failure_tolerance: float
    persist_raw_responses: bool


@dataclass(frozen=True, slots=True)
class PathsConfig:
    database: str
    raw_responses: str


@dataclass(frozen=True, slots=True)
class AppConfig:
    universe: UniverseConfig
    windows: WindowsConfig
    schedule: ScheduleConfig
    rate_limits: RateLimitsConfig
    news: NewsConfig
    summaries: SummariesConfig
    fundamentals: FundamentalsConfig
    thresholds: ThresholdsConfig
    run: RunConfig
    paths: PathsConfig


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

def _require(section: dict[str, Any], key: str, context: str) -> Any:
    if key not in section:
        raise KeyError(f"Missing required config key: {context}.{key}")
    return section[key]


def _build_config(raw: dict[str, Any]) -> AppConfig:
    def sec(name: str) -> dict[str, Any]:
        if name not in raw:
            raise KeyError(f"Missing required config section: [{name}]")
        return raw[name]

    rl = sec("rate_limits")

    return AppConfig(
        universe=UniverseConfig(**sec("universe")),
        windows=WindowsConfig(**sec("windows")),
        schedule=ScheduleConfig(**sec("schedule")),
        rate_limits=RateLimitsConfig(
            tiingo=TiingoRateLimit(**_require(rl, "tiingo", "rate_limits")),
            marketaux=MarketauxRateLimit(**_require(rl, "marketaux", "rate_limits")),
            sector_news=SectorNewsRateLimit(**_require(rl, "sector_news", "rate_limits")),
            sec=SecRateLimit(**_require(rl, "sec", "rate_limits")),
        ),
        news=NewsConfig(**sec("news")),
        summaries=SummariesConfig(**sec("summaries")),
        fundamentals=FundamentalsConfig(
            **{
                k: tuple(v) if isinstance(v, list) else v
                for k, v in sec("fundamentals").items()
            }
        ),
        thresholds=ThresholdsConfig(
            **{
                k: tuple(v) if isinstance(v, list) else v
                for k, v in sec("thresholds").items()
            }
        ),
        run=RunConfig(**sec("run")),
        paths=PathsConfig(**sec("paths")),
    )


def load_config(config_path: str | Path = "config.toml") -> AppConfig:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    return _build_config(raw)


def load_secrets() -> Secrets:
    return Secrets()  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Module-level singletons — imported by ingest and api
# ---------------------------------------------------------------------------

_config: AppConfig | None = None
_secrets: Secrets | None = None


def get_config() -> AppConfig:
    global _config
    if _config is None:
        _config = load_config()
    return _config


def get_secrets() -> Secrets:
    global _secrets
    if _secrets is None:
        _secrets = load_secrets()
    return _secrets

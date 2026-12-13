# Configuration Layer

Nearly every parameter in this project is a value to tune against real output, not a decision to encode in logic. This document defines where those values live and how they are loaded.

## 1. Principle

**If a number appears in a formula, a threshold, a rate limit, or a window, it belongs in config — not in code.**

The reason is practical: the `match_score` floor, the source allowlist, the red-flag thresholds, and the volume filter all need adjusting after seeing real output. Guessing them now and hardcoding them means editing logic every time.

Code reads config. Code never contains a magic number.

## 2. File layout

Split by edit frequency, not by topic.

| Path | Contents | In git |
|---|---|---|
| `config.toml` | All scalar tunables | Yes |
| `.env` | API keys and the SEC contact email | **No** |
| `.env.example` | Same keys with empty values, as documentation | Yes |
| `data/tickers.csv` | Universe: `symbol,name,cik,weight,added_manually` | Yes |
| `data/sector_queries.txt` | Sector news keyword queries, one per line | Yes |
| `data/sources_allow.csv` | `source,decision,notes` where decision is `keep` or `drop` | Yes |
| `data/xbrl_map.toml` | Metric → ordered tag fallback chains | Yes |

**Why these are separate files rather than config sections:** a 100-row ticker list inside `config.toml` makes it unreadable, and `sources_allow.csv` will be edited constantly as new sources appear. Scalar tunables change rarely; list data changes often.

**Format choice: TOML.** Python 3.11+ reads it with stdlib `tomllib` — no dependency — and it permits comments. YAML requires PyYAML; JSON has no comments.

## 3. `config.toml`

```toml
[universe]
sector_name      = "Technology"
benchmark_symbol = "IGM"          # not XLK — see SPEC.md §2
min_avg_volume   = 500_000        # movers filter; tune after first run
volume_lookback_days = 20
movers_best_n    = 5              # main page: best 5-day returns
movers_worst_n   = 5              # main page: worst 5-day returns
movers_other_n   = 5              # main page "other movers": next largest moves either way. All shown movers get a Marketaux call every night

[windows]
weekly_trading_days = 5           # rolling, not calendar Friday-to-Friday
mom_anchor          = "month_end"
yoy_anchor          = "month_end"
news_proximity_days = 2           # association window around a move
backfill_years      = 2

[schedule]
timezone = "America/New_York"
run_at   = "18:30"                # after prices settle

[rate_limits.tiingo]
per_hour          = 50
per_day           = 1000
max_calls_per_run = 150           # hard stop; a loop bug must not drain the budget
backoff_base_secs = 2
max_retries       = 4

[rate_limits.marketaux]
per_day           = 25             # newer free signups are capped at 25/day, not 100
max_calls_per_run = 25
symbols_per_call  = 1             # free tier returns 3 articles per request — see DATA_SOURCES.md §7.2
page_limit        = 3             # free-tier maximum

[rate_limits.sector_news]
gdelt_enabled     = false         # off 2026-12-11: every request returns 429, even one after an hour idle. Re-enable when a test call returns 200
min_interval_secs = 6             # GDELT asks for at most one request per 5 seconds
max_records       = 50            # per query, both Google News RSS and GDELT
max_calls_per_run = 60

[rate_limits.sec]
requests_per_sec  = 5             # stay well inside SEC fair-access guidance
max_calls_per_run = 250

[news]
match_score_floor     = 20.0      # main_text promotion threshold; START PERMISSIVE, then calibrate
primary_requires_title = true     # title hits are always primary
enforce_source_allowlist = true
store_mentions        = true      # kept, but hidden behind a UI toggle
dedupe_title_window_hours = 24
first_run_lookback_days = 7       # how far back to ask when a symbol or query has never been fetched

[summaries]
enabled      = true
model        = "claude-haiku-5-5" # small and inexpensive; chosen 2026-12-10
max_articles_per_run = 200        # cost ceiling
basis        = "headline_excerpt" # never "full_text" without a terms check
max_output_tokens = 2000          # room for the model's thinking plus a 1–2 sentence summary and tags

[fundamentals]
statutory_tax_rate        = 0.21  # fallback when effective rate is invalid
effective_tax_rate_max    = 0.50  # above this, use statutory
interest_expense_floor    = 1_000_000   # below this, coverage reports "n/a — minimal debt"
net_income_floor          = 1_000_000   # below this, FCF conversion is null
include_leases_in_net_debt = true
quarter_duration_days     = [80, 100]
annual_duration_days      = [350, 380]
half_year_duration_days   = [170, 195]  # year-to-date fact through Q2 (cash-flow items are YTD-only in 10-Qs)
nine_month_duration_days  = [260, 290]  # year-to-date fact through Q3
fiscal_calendar_tolerance_days = 10     # slack when matching period starts/ends to the fiscal calendar (52/53-week years)
lease_carry_forward_days  = 380         # lease liabilities are often tagged only in the annual note; carry at most this long
history_years             = 5           # fiscal years of fundamentals rows to store
commercial_paper_tolerance = 0.02       # fraction; commercial paper counts as already inside a broad current-debt tag within this (face vs carrying value)

[thresholds]
receivables_vs_revenue_pp     = 10.0
receivables_consecutive_qtrs  = 2
inventory_vs_revenue_pp       = 15.0
inventory_consecutive_qtrs    = 2
ocf_to_ni_ratio               = 0.8
ocf_to_ni_quarters_of_four    = 3
sbc_to_revenue_pct            = 10.0
goodwill_growth_pct           = 20.0
goodwill_roic_decline_qtrs    = 4
governance_8k_items           = ["4.01", "4.02"]   # auditor change, non-reliance/restatement. 5.02 dropped 2026-12-12: routine board news tripped 38 of 102
governance_lookback_days      = 365     # both items are rare and stay significant for a year

[run]
degraded_failure_tolerance = 0.10  # fraction of per-source failures tolerated before status = "degraded"
persist_raw_responses      = true  # see §6 — do not disable

[paths]
database       = "data/dashboard.db"
raw_responses  = "data/raw/"
```

## 4. `.env`

Never committed. `.env.example` documents the keys with empty values.

```
TIINGO_TOKEN=
MARKETAUX_TOKEN=
ANTHROPIC_API_KEY=
SEC_USER_AGENT=            # e.g. "sector-dashboard you@example.com" — required by SEC
```

`.gitignore` must contain `.env`, `data/dashboard.db`, and `data/raw/`.

**Keys are read by the ingest job and the FastAPI process only. No key ever reaches the browser** — that is the primary reason the API server exists at all (see `SPEC.md` and `API_CONTRACT.md`).

## 5. Loading

One module, read once at process start.

- Parse `config.toml` with `tomllib`
- Parse `.env` and validate with Pydantic — already a FastAPI dependency, so no new package
- **Fail loudly and immediately on a missing or empty key.** Never default a credential, never continue with a placeholder
- Expose typed objects, not raw dicts, so a typo in a key name is an error rather than a silent `None`
- Both the ingest job and the API import the same module

## 6. Run stamping — do not skip this

**Write the active config values, or a hash of them, into the `runs` row for every run.**

Without this, changing `match_score_floor` in February leaves you unable to explain why January's numbers do not reproduce. With it, every stored number is traceable to the configuration that produced it.

Minimum: store a hash of `config.toml` plus the explicit values of `match_score_floor`, `min_avg_volume`, `weekly_trading_days`, and every key in `[thresholds]`.

## 7. Related: raw response persistence

`persist_raw_responses` defaults to `true` and should stay that way.

Raw payloads let you recompute derived tables for free when a threshold, a formula, or a window changes. Without them, every tuning adjustment means re-spending an API budget that is already tight — and Tiingo's is two hours per full refresh.

This also makes database migrations trivial: derived tables can be dropped and rebuilt from raw at any time (see `TASKS.md`).

## 8. Values that are deliberately unset

These must be filled in before the relevant feature works, and the code should fail clearly rather than guess:

| Key | Blocked feature | How to resolve |
|---|---|---|
| `summaries.model` | AI summaries | Pick a small model; check pricing |
| `data/sources_allow.csv` | Source filtering | `just news sources` lists every source seen in saved payloads; classify into `source,keep,lane` |
| `data/xbrl_map.toml` | All fundamentals | Derive against five reference tickers — see `DATA_SOURCES.md` §3.3 |
| `data/tickers.csv` | Everything | Build from the IGM holdings file plus `AMZN` and `TSLA` |

## 9. Tuning sequence

Do not tune before data exists. The intended order:

1. Build the universe and fetch prices. Check that ~101 tickers return complete series
2. Set `min_avg_volume` after looking at the actual volume distribution
3. Run news once. Classify sources into the allowlist
4. Set `match_score_floor` after hand-labelling ~50 articles as primary or mention
5. Derive the XBRL map, then run fundamentals
6. Adjust `[thresholds]` after seeing how many names trip each check. If a check trips on 60% of the universe, the threshold is wrong, not the universe

# Build Tasks

Ordered. Each task has a done-criterion that can be checked without reading the code.

Read `SPEC.md` first, then the document named in each task. Do not skip ahead — later tasks depend on data produced by earlier ones.

## Ground rules

- **Stop and ask** rather than guessing when a decision is not covered by these documents.
- **No magic numbers.** Every threshold, window, and limit comes from `config.toml` (see `CONFIG_LAYER.md`).
- **Missing data is `null`, never `0`.** This is a correctness requirement, not a style preference.
- **Nothing in `SPEC.md` §7 ("Do not build") may be added**, including Docker, CI, auth, or a migration framework.
- Write `raw_responses` from the very first ingest task. Do not defer it.

---

## Phase 0 — Scaffold

### Task 0.1 — Repo structure and toolchain

Create:

```
/ingest        Python. The nightly job.
/api           Python. FastAPI read layer.
/web           React front end.
/data          Config data files, SQLite db, raw payloads (gitignored where noted)
/docs          SPEC, DATA_SOURCES, CONFIG_LAYER, API_CONTRACT, TASKS
CLAUDE.md      repo root — Claude Code loads this automatically
README.md      written by this task; see below
config.toml
.env.example
justfile       (or Makefile)
```

`/ingest` and `/api` share a package for config loading and database access — do not duplicate either.

**Toolchain:** confirm the Python version and package manager, and the Node package manager, with the user before installing anything. Do not assume.

**Write `README.md`.** `CLAUDE.md` documents the three `just` commands as an interface but deliberately contains no setup steps, because the toolchain is undecided until this task. Once it is decided, `README.md` must record the actual sequence a person runs on a fresh clone:

1. Install Python and Node dependencies — the real commands for the chosen managers
2. Copy `.env.example` to `.env` and fill in each key, including `SEC_USER_AGENT`
3. Initialise the database
4. Place `data/tickers.csv` (Task 1.1 produces it)
5. The three `just` commands and what each does
6. The expected first-run duration: the price backfill takes roughly two hours at 50 requests/hour, and is not hung

**Done when:** `just ingest`, `just api`, and `just web` each exist and run without error, even if they do nothing yet. `README.md` exists and its setup steps work from a fresh clone. `.gitignore` contains `.env`, `data/dashboard.db`, and `data/raw/`.

### Task 0.2 — Config layer

Implement exactly as specified in `CONFIG_LAYER.md`: `tomllib` for `config.toml`, Pydantic for `.env`, one shared module, typed objects, loud failure on a missing key.

**Done when:** importing the config module with an empty `.env` raises a clear error naming the missing key; with a populated `.env` it returns typed values; and a typo in a config key name is a type error rather than a silent `None`.

### Task 0.3 — Database schema

Create all eight tables from the schema below. Use plain SQL in a single init script. **No ORM, no Alembic.**

| Table | Columns |
|---|---|
| `tickers` | symbol, name, cik, sector, weight, added_manually, in_universe |
| `prices` | symbol, date, open, high, low, close, adj_close, volume |
| `fundamentals` | symbol, period_end, fiscal_period, metric, value, unit, restated, source_accn |
| `filings` | cik, symbol, accession, form_type, filed_at, item_codes, url |
| `articles` | uuid, title, description, snippet, url, source, published_at, lane, ai_summary, summary_basis, tags |
| `article_tickers` | uuid, symbol, match_score, highlighted_in, sentiment_score, is_primary |
| `flag_results` | run_id, symbol, check_id, tripped, as_of_period, detail |
| `runs` | run_id, started_at, finished_at, status, config_hash, source_calls, source_failures |
| `raw_responses` | run_id, source, endpoint, payload, fetched_at |

**Migration strategy:** derived tables (`prices`, `fundamentals`, `flag_results`) may be dropped and rebuilt from `raw_responses` at any time. Only `articles`, `article_tickers`, `raw_responses`, and `runs` need care. This is why no migration framework is needed.

**Done when:** the init script is idempotent — running it twice leaves the schema unchanged and loses no data.

---

## Phase 1 — Universe and prices

### Task 1.1 — Build the universe

1. The user supplies the IGM holdings file (downloaded from iShares).
2. Take the top ~100 rows by weight.
3. Add `AMZN` and `TSLA` with `added_manually = true`.
4. Write `data/tickers.csv` with `symbol,name,cik,weight,added_manually` — leaving `cik` empty for now.

**Done when:** `data/tickers.csv` has ~101 rows, includes `AMZN`, `TSLA`, and `IGM` itself as the benchmark, and no duplicate symbols.

### Task 1.2 — CIK mapping

Fetch and cache SEC `company_tickers.json`. Populate the `cik` column in `tickers`.

**Done when:** every row in `tickers` has a 10-digit zero-padded CIK, and any symbol that failed to resolve is listed explicitly in the output rather than silently skipped.

### Task 1.3 — Price ingest, backfill mode

Implement Tiingo EOD fetching per `DATA_SOURCES.md` §2.

- Token bucket honouring `rate_limits.tiingo`
- Exponential backoff on 429
- **Hard stop at `max_calls_per_run`**
- Write every raw payload to `raw_responses`
- Backfill `windows.backfill_years` of history

**Expect this to take roughly two hours** at 50 requests/hour. Log progress so it does not look hung.

**Done when:** `prices` holds ~2 years of daily adjusted rows for all ~101 symbols; the `runs` row records 101 calls and 0 failures; and a second invocation fetches only new dates rather than re-fetching history.

### Task 1.4 — Return calculations

Implement the windows from `SPEC.md` §5.

- Trailing 5 trading days, taken from the price series itself — **no holiday calendar**
- MoM and YoY calendar-anchored to month ends
- Relative return against `IGM`
- Movers ranked within the universe, filtered by `min_avg_volume`

**Done when:** one hand-picked ticker's 5-day and YoY returns match a brokerage or chart site to within rounding. Pick a liquid name that paid a dividend in the window, so adjustment handling is actually exercised. **Record which ticker was checked and the two figures in a comment.**

---

## Phase 2 — Fundamentals

This phase has the highest risk of silently wrong output. Read `DATA_SOURCES.md` §3–6 in full before writing code.

### Task 2.1 — Derive the XBRL tag map

**Do not write a tag map from memory.**

1. Fetch `companyfacts` for `AAPL`, `NVDA`, `GOOGL`, `AVGO`, `PLTR`
2. For each metric in `DATA_SOURCES.md` §5, print every candidate tag each company actually reports, with period coverage
3. Build ordered fallback chains from what was observed
4. Commit to `data/xbrl_map.toml`
5. Run across the full universe and log every ticker/metric pair resolving to nothing

**Done when:** `data/xbrl_map.toml` exists, was built from observed data, and a coverage report lists exactly which ticker/metric pairs are unresolved. Gaps are acceptable; undocumented gaps are not.

### Task 2.2 — Period selection

Implement `DATA_SOURCES.md` §4.1 exactly.

- Select by **duration**, not by form type
- Derive Q4 as `FY − (Q1 + Q2 + Q3)`
- **Trailing 4Q is `null` if any of the four quarters is missing** — never a three-quarter sum
- Balance-sheet items use the latest instant fact

**Done when:** a unit test proves that a ticker missing one quarter yields `null` for every trailing-4Q metric, and that a derived Q4 equals FY minus the three reported quarters for at least two reference tickers with different fiscal-year ends (`AAPL` September, `NVDA` January).

### Task 2.3 — Restatement handling

Implement `DATA_SOURCES.md` §4.2. Group by `(tag, start, end)`, latest `filed` wins, set `restated = true` when distinct values existed.

**Done when:** a test using a saved `companyfacts` payload containing an amended period selects the later-filed value and marks the row `restated`.

### Task 2.4 — Metric computation

Implement every formula in `DATA_SOURCES.md` §5, with every stated guard.

Particular attention to:
- **ROIC** — use the pinned definition. Do not substitute another
- **Interest coverage** — below `interest_expense_floor`, return `null` with a `note`. Never infinity
- **FCF conversion** — `null` when net income is at or below `net_income_floor`
- **FCF** — do **not** net out stock compensation. SBC is tracked separately and deliberately

**Done when:** every metric for `NVDA` and `AAPL` is computed and manually sanity-checked against their latest 10-K, with any divergence explained. Null counts are reported per metric across the universe.

### Task 2.5 — Red-flag checks

Implement the 7 automated checks from `DATA_SOURCES.md` §6.1, all thresholds from config. Write results to `flag_results` per run so "newly tripped" can diff.

Add the 4 manual checks from §6.2 as static `CheckRow` entries — displayed, never evaluated.

**Done when:** each check's trip rate across the universe is reported. **If any single check trips on more than half the universe, stop and report it** — the threshold is wrong, not the universe.

---

## Phase 3 — News

### Task 3.1 — Marketaux ingest

Implement `DATA_SOURCES.md` §7.2.

- `filter_entities=true` always
- Batch `symbols_per_call` tickers per request
- `published_after` from the last run
- Convert `published_at` to ET
- Compute `is_primary` from `highlighted_in` and `match_score_floor`
- **Discard `highlight` text after computing `is_primary`** — it is a verbatim publisher excerpt
- Dedupe on `similar` first, then normalized title within `dedupe_title_window_hours`
- Do **not** store `sentiment_score` in any field the API exposes

**Done when:** one run stores articles for the universe inside the call budget; a report shows the primary/mention split; and a hand-check of 20 primaries confirms they are genuinely about the company.

### Task 3.2 — Source allowlist

Run one query at `limit=50`, output every distinct `source`, and have the user classify them into `data/sources_allow.csv`.

**Done when:** the allowlist exists with ~30 classified sources and the filter is applied at ingest.

### Task 3.3 — Sector news

Implement Google News RSS and GDELT keyword queries from `data/sector_queries.txt`. Set `lane` per source. **No ticker attribution** — these rows never populate `article_tickers`.

**Done when:** sector articles are stored with `lane` set, deduped, and no row has a ticker association.

### Task 3.4 — Filings

Fetch EDGAR submissions per CIK. Store 8-K, 10-Q, 10-K with `item_codes`. Feed the `governance_events` check from item codes `4.01`, `4.02`, `5.02`.

**Done when:** recent filings for the universe are stored with item codes parsed, and the governance check trips correctly on a known example.

### Task 3.5 — AI summaries

Implement per `DATA_SOURCES.md` §8. Nightly only, `summary_basis: "headline_excerpt"`, cost ceiling from `max_articles_per_run`, prompt per the stated requirements.

**Done when:** summaries exist for stored articles, every one carries its basis label, and 10 spot-checked summaries contain no figure or attribution absent from the source text.

---

## Phase 4 — Read layer

### Task 4.1 — FastAPI endpoints

Implement every endpoint and row shape in `API_CONTRACT.md`.

- **No endpoint may call an external API.** Database reads only
- Observe all four conventions: explicit nulls, decimal returns, ISO timestamps, plain dates
- Implement the error table, including `503` with `last_attempt` when no run has succeeded
- Keys stay server-side

**Done when:** every endpoint returns a response validating against the contract; a response-shape test asserts that no metric returns `0` where `null` is meant; and `grep` finds no outbound HTTP call anywhere in `/api`.

### Task 4.2 — Run orchestration

Wire the phases into one idempotent entry point, keyed by date.

- Re-running the same date must not double-write
- Continue on per-item failure; abort only on total source failure
- Record per-source call and failure counts in `runs`
- Set `status = "degraded"` above `degraded_failure_tolerance`
- **Stamp the config hash and key values into the `runs` row** (`CONFIG_LAYER.md` §6)

**Done when:** killing the job midway and re-running produces the same final state as an uninterrupted run, with no duplicate rows.

### Task 4.3 — Cron

A cron entry calling the ingest script at `schedule.run_at` in `schedule.timezone`.

**Not a FastAPI background task** — those die with the server, and the job must run whether or not the UI is open.

**Done when:** the crontab line is documented in the README and a manual trigger of the same command succeeds.

---

## Phase 5 — Front end

Build in this order. Each screen should be usable before the next is started.

### Task 5.1 — Main page

Blocks per `SPEC.md` §4.1, from `GET /api/sector`. Global `as_of` and the degraded banner from `GET /api/meta`.

"Movers with no news" filters `has_news == false` client-side — no extra request.

**Done when:** the page renders from live API data, hides `earnings_upcoming` when `null`, and shows the degraded banner when `status` is `"degraded"`.

### Task 5.2 — Ticker page

Sticky header plus two tabs per `SPEC.md` §4.2, from `GET /api/ticker/{symbol}`.

The sticky header must stay visible while scrolling **and** when switching tabs — that is the whole reason tabs are acceptable here.

**Done when:** both tabs render; the header stays fixed; every `null` renders as an em dash; and `MetricSeries.note` is displayed when present.

### Task 5.3 — Empty and error states

Implement every row of the table in `API_CONTRACT.md` §6.

**Done when:** each of the seven conditions is reachable in a test and renders its intended state. In particular: `tripped: null` is visually distinct from `tripped: false`, and an empty news panel says so rather than being padded.

---

## Phase 6 — Verification

### Task 6.1 — Fixture tests

Build tests that replay saved `raw_responses` payloads through the full derivation chain. No network access in tests.

**Done when:** the suite runs offline and covers at least: Q4 derivation, the missing-quarter null case, restatement selection, the ROIC tax-rate guard, the interest-coverage floor, and primary/mention classification.

### Task 6.2 — Hand-verification record

Produce a short `VERIFIED.md` recording:

- The ticker whose returns were checked by hand, the source checked against, and the figures
- The two tickers whose fundamentals were checked against their 10-K
- The trip rate of each red-flag check across the universe
- Null counts per metric
- The primary/mention split and the result of the 20-article hand-check

**Done when:** the file exists and every number in it was checked by a human, not computed by the code under test.

---

## Open items to raise with the user

Do not guess these. Ask.

1. **Python and Node versions, and package managers** (Task 0.1)
2. **`summaries.model`** — unset in config; AI summaries cannot run without it
3. **Earnings calendar source** — verify Finnhub's calendar works on a free key before building the block. If it does not, leave `earnings_upcoming: null` and omit the panel
4. **`min_avg_volume`** — set after seeing the real volume distribution, not before
5. **`match_score_floor`** — start permissive, calibrate after hand-labelling ~50 articles
6. **Full-text extraction** — only if the user has checked specific publishers' terms. Default stays `headline_excerpt`
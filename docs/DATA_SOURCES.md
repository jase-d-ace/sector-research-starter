# Data Sources, EDGAR Rules, Formulas, and Thresholds

Every external dependency, its constraints, and the exact derivation rules for every number the dashboard displays.

## 1. Role inventory

| Role | Source | Cost | Notes |
|---|---|---|---|
| Universe + weights | IGM holdings file (iShares) | Free | Manual download; see `SPEC.md` §2 |
| Daily adjusted prices + volume | **Tiingo End-of-Day** | Free tier | Primary price source |
| Benchmark prices | Tiingo EOD (`IGM`) | Free | One extra ticker |
| Per-ticker news | **Marketaux** | Free, ~100 calls/day | Sole per-ticker news source |
| Sector news | Google News RSS, GDELT DOC API | Free | Keyword queries |
| Opinion lane | Seeking Alpha feeds, newsletters | Free | Personal/non-commercial terms |
| Fundamentals | SEC EDGAR `companyfacts` | Free | Requires User-Agent header |
| Ticker → CIK | SEC `company_tickers.json` | Free | Hard dependency; see §3 |
| Filings | SEC EDGAR submissions per CIK | Free | 8-K item codes matter |
| Earnings calendar | Unresolved | — | See §7 |
| AI summaries | Anthropic API | Paid, low | Nightly batch only |

## 2. Prices — Tiingo End-of-Day

**Base:** `https://api.tiingo.com/tiingo/daily/{ticker}/prices`

**Why Tiingo and not Finnhub:** Finnhub moved US historical OHLCV candles behind a paid plan around 2025 — the free tier returns 403 for stock candles — and it does not expose adjusted close at all. Every return calculation depends on adjusted prices, so Finnhub cannot serve this role.

**Tiingo provides:** daily OHLCV for 100,000+ US equities and ETFs with split and dividend adjustments. Use the adjusted fields.

**Free-tier limits:** 50 requests/hour, 1,000/day. License is internal-use only, which suits a private dashboard.

**Implications:**
- ~101 tickers (universe + IGM) is ~101 calls. At 50/hour that is **roughly two hours per full run.** This is expected, not a hang.
- **Two distinct modes:**
  - **Backfill** (first run): fetch ~2 years per ticker so YoY and charts have history. Still ~101 calls, just larger responses.
  - **Incremental** (nightly): fetch only dates after the last stored date per ticker.
- Implement a token bucket or explicit sleeps. Retry with exponential backoff on 429.
- **Hard per-run call cap in config.** A loop bug must not be able to drain the daily budget.

**Backup if Tiingo proves unsuitable:** Massive's free plan offers end-of-day data with 2 years of history at 5 calls/min — enough for YoY. Marketstack's free plan is 100 requests/month and is unusable at this scale.

## 3. Fundamentals — SEC EDGAR

### 3.1 CIK mapping (hard dependency)

EDGAR is keyed on CIK, not ticker. `companyfacts` requires a zero-padded 10-digit CIK (`CIK0001045810`), not `NVDA`.

- Fetch `https://www.sec.gov/files/company_tickers.json` once
- Cache it, store the resolved `cik` on each row of `data/tickers.csv`
- Refresh occasionally (quarterly is ample)

**This blocks the entire fundamentals and filings path.** Build it first.

### 3.2 Request requirements

- Endpoint: `https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`
- **A `User-Agent` header containing a contact email is required.** Requests without it are rejected. Put the value in config.
- Rate-limit politely (SEC publishes fair-access guidance; stay well under it)
- Responses are large. Save raw and parse from disk rather than re-fetching

### 3.3 The XBRL tag map — derive, do not guess

Tag names are not consistent across companies. `Revenues`, `RevenueFromContractWithCustomerExcludingAssessedTax`, and `SalesRevenueNet` all appear for revenue, and capex tags vary widely.

**Do not write a tag map from memory.** Instead:

1. Fetch `companyfacts` for five reference tickers: `AAPL`, `NVDA`, `GOOGL`, `AVGO`, `PLTR`
2. For each metric in §5, print every candidate tag each company actually reports, with period coverage
3. Build an ordered fallback chain per metric from observed data
4. Commit the result to `data/xbrl_map.toml`
5. Run it across the full universe and log every ticker/metric pair that resolves to nothing. Extend the chain until coverage is acceptable, or accept nulls and record which names lack which metrics

Expect incomplete coverage. Financial-sector-style tags, newly public companies, and unusual reporting all produce gaps. **Gaps are nulls, never zeros.**

## 4. EDGAR data model — three rules that must be implemented exactly

Getting any of these wrong produces plausible-looking but incorrect numbers.

### 4.1 Period selection by duration, not by form

Each fact carries `start`, `end`, `fy`, `fp`, `form`, `filed`, and `accn`. A single 10-Q reports both a 3-month value and a cumulative year-to-date value for the same tag. **Only the duration distinguishes them.**

| Fact kind | Selection rule |
|---|---|
| Quarterly flow | `end − start` between 80 and 100 days |
| Annual flow | `end − start` between 350 and 380 days |
| Balance-sheet item (instant) | Single `end`, no `start`. Take the latest `end` ≤ as-of date |

**Q4 has no 10-Q and must be derived:** `Q4 = FY − (Q1 + Q2 + Q3)` for the same fiscal year. Compute only when all three quarters are present.

**Trailing 4Q** = the sum of the four most recent quarterly values, some of which are derived Q4 values.

> **If any of the four quarters is missing, the trailing-4Q result is null.** Never return a three-quarter sum labelled as a year. This single mistake would silently understate every trailing metric.

**Flow metrics** (duration-based): revenue, operating cash flow, capex, net income, share-based compensation, D&A, interest expense, income tax expense, pretax income, buybacks.

**Instant metrics** (point-in-time): cash and equivalents, short-term investments, total debt, operating lease liabilities, total equity, goodwill, accounts receivable, inventory.

### 4.2 Restatements and amendments

`companyfacts` returns multiple values for the same period, filed at different times — original, restated, and `10-K/A` amendments.

- Group facts by `(tag, start, end)`
- **The latest `filed` date wins.** Tiebreak on `accn`
- Superseded values remain in `raw_responses`; nothing extra to store
- **Set `restated = true` on the row when two or more distinct values existed for the same period**

That flag is a genuine signal, not bookkeeping: it detects restatements independently of 8-K parsing.

### 4.3 Fiscal-year misalignment

Apple's fiscal year ends in September; Nvidia's in January.

- Every `fundamentals` row stores both `period_end` (date) and `fiscal_period` (e.g. `FY2026 Q3`)
- **Within a company:** YoY compares the same `fp` across adjacent `fy`. Clean and correct
- **Across companies:** compare only on `period_end`, and always display the period end beside the number
- **Prohibited:** ranking or sorting the universe on any single-quarter metric. Comparing Apple's September quarter to Nvidia's January quarter is not a comparison
- Trailing-4Q comparisons are safer across companies because they smooth the offset, but still carry up to ~3 months of misalignment. Surface that caveat in the UI rather than hiding it

## 5. Formula definitions

Every formula below is derivable from `companyfacts`. Where a definition is contested, the chosen one is stated — do not substitute an alternative.

| Metric | Definition | Guard |
|---|---|---|
| Revenue growth (YoY) | `Revenue(Q) / Revenue(Q−4) − 1` | Null if either quarter missing |
| Gross margin | `(Revenue − CostOfRevenue) / Revenue` | Null when CostOfRevenue is not reported |
| Operating margin | `OperatingIncomeLoss / Revenue` | — |
| Free cash flow | `OperatingCashFlow − Capex` | Standard FCF; does **not** subtract SBC |
| FCF conversion | `FCF / NetIncome`, trailing 4Q | **Null when NetIncome ≤ 0 or near zero** — otherwise meaningless |
| EBITDA | `OperatingIncomeLoss + D&A`, trailing 4Q | Label as operating EBITDA |
| Net debt | `(total debt + operating lease liabilities) − cash − short-term investments` | Leases **included**, matching rating-agency practice |
| Net debt / EBITDA | Latest net debt ÷ trailing-4Q EBITDA | Mixes a snapshot with a flow — standard, but note it |
| Interest coverage | `OperatingIncomeLoss / InterestExpense`, trailing 4Q | **If interest expense is below the config floor, report "n/a — minimal debt". Never infinity** |
| ROIC | `NOPAT / InvestedCapital` | See below |
| Share count change | Diluted weighted-average shares, YoY | — |
| SBC as % revenue | `ShareBasedCompensation / Revenue`, trailing 4Q | — |

### ROIC, pinned down

ROIC has at least four common definitions. **Use this one:**

- `NOPAT = OperatingIncomeLoss × (1 − effective_tax_rate)`
- `effective_tax_rate = IncomeTaxExpense / PretaxIncome`
  - **Guard:** if the computed rate is negative or above 0.50, fall back to the statutory rate in config (default 0.21)
- `InvestedCapital = total debt + total equity − cash and equivalents` (financing approach — simpler to derive from the balance sheet than the operating approach)
- Use **ending** invested capital in v1, not the period average. Simpler; slightly overstates ROIC for fast-growing companies. Record this limitation in the UI

### A note on FCF and stock compensation

Standard free cash flow does not subtract share-based compensation, which flatters technology companies specifically. That is precisely why SBC is tracked as its own metric rather than buried inside FCF. Do not "improve" the FCF formula by netting SBC — keep them separate and visible.

## 6. Red-flag checks

### 6.1 Automated (7 checks)

All thresholds live in `[thresholds]` in config so they can be tuned against real output.

| `check_id` | Trip condition |
|---|---|
| `receivables_outrunning_revenue` | AR YoY growth − revenue YoY growth > 10pp for 2+ consecutive quarters |
| `inventory_outrunning_revenue` | Same comparison, > 15pp (inventory is lumpier) |
| `ocf_below_net_income` | OCF ÷ NI < 0.8 in 3 of the last 4 quarters |
| `dilutive_stock_comp` | SBC ÷ revenue > 10% **and** diluted share count up YoY |
| `goodwill_without_returns` | Goodwill YoY growth > 20% **and** ROIC declining across 4 quarters |
| `debt_funded_buybacks` | Buybacks > FCF **and** total debt up YoY |
| `governance_events` | 8-K item codes: `4.01` auditor change, `4.02` restatement / non-reliance, within `governance_lookback_days` (365). `5.02` officer departure was dropped 2026-12-12: it also covers routine appointments and pay changes, and tripped 38 of 102 tickers in a 90-day window |

**"Newly tripped" requires state.** Store each check's result per ticker per run so the main-page block can diff against the previous run.

Thresholds are defaults, not truths. They vary by industry and will need tuning.

### 6.2 Manual checks (4 — displayed, never computed)

These cannot be derived from EDGAR structured data. **Display them on the Fundamentals tab as an unchecked list with a reason, so the user is prompted to look.** Do not attempt to automate them.

| `check_id` | Why not automatable |
|---|---|
| `adjusted_vs_gaap_gap` | Non-GAAP figures are not XBRL-tagged; they live in press-release tables |
| `customer_concentration` | Narrative text in the 10-K, not a tagged fact |
| `repeated_guidance_cuts` | Guidance appears in press releases and calls, untagged |
| `serial_acquisitions` | Partially covered by `goodwill_without_returns`; full detection needs deal history |

### 6.3 Benchmark values for interpretation

Display-only context, not pass/fail gates:

- ROIC above ~12–15% sustained for several years, against a cost of capital of roughly 8–10%
- FCF conversion at or above ~80%
- Net debt / EBITDA below ~2–3x
- Interest coverage above ~5–8x

## 7. News sources

### 7.1 Core principle: no article-to-ticker matcher

**Every source either arrives already tagged with a ticker, or is only ever asked a sector-level question.** Nothing is attributed after the fact.

There is **no** alias dictionary, **no** ambiguous-ticker blocklist, and **no** entity-resolution layer. Do not build one.

|  | **Ticker-attributed → ticker page** | **Sector-wide → main page** |
|---|---|---|
| **Reporting** | Marketaux, SEC 8-K, company IR feeds | Google News sector queries, GDELT, MarketWatch, Investing.com |
| **Opinion** | Seeking Alpha per-symbol feeds | Seeking Alpha main feed and `market_currents`, newsletters |

### 7.2 Marketaux (per-ticker news)

**Call shape:**
```
GET https://api.marketaux.com/v1/news/all
  ?symbols=NVDA,AMD,AVGO
  &filter_entities=true
  &language=en
  &published_after={last_run_iso}
  &limit=50
  &api_token={MARKETAUX_TOKEN}
```

Articles return an `entities` array; each entity carries `symbol`, `name`, `exchange`, `industry`, `match_score`, `sentiment_score`, and `highlights` with `highlighted_in`.

**Multiple symbols per call** — ~100 tickers batched 10 per call is ~10 calls per run, well inside the ~100/day budget.

> **Correction, observed 2026-12-10:** the free tier returns **3 articles per request** regardless of `limit` (`meta.limit: 3`), and this account is capped at **25 requests/day** (newer free signups; older ones get 100). Batching 10 symbols into one call therefore yields 3 articles for 10 tickers, dominated by megacaps. The ingest instead makes **one call per symbol**, capped at `rate_limits.marketaux.max_calls_per_run` (25): the first calls go to exactly the movers the main page shows — 5 best, 5 worst and 5 "other movers" (`universe.movers_*_n`, chosen by the same function the API uses), after the `min_avg_volume` filter — and the remaining 10 go to whichever symbols were fetched longest ago, so every ticker is refreshed roughly every 9 trading days. Each symbol keeps its own `published_after`. **Consequence: `has_news` is backed by a same-night news check for every mover shown; for a ticker that is not a mover it may just mean it was not asked about recently.** When the allowlist is enforced, kept sources are also passed as `domains=` so the three slots are not spent on sources that would be dropped. Raw payloads are stored with `highlight` text removed (rule 7); `highlighted_in` and `match_score` are kept, so `is_primary` can be recomputed without a call (`just news reapply`).

**Observed behaviour from a 3-article sample:**

| Article | Ticker | `match_score` | `highlighted_in` | Reality |
|---|---|---|---|---|
| Amazon/Anthropic (Reuters via investing.com) | AMZN | 34.3 | `title` | Genuinely about the company |
| Market recap | TSLA | 17.5 | `main_text` | A mention in a list of movers |
| "Trump wins 2024" | TSLA | 12.1 | `main_text` | Incidental — the highlight was a clause about Trump's own holdings |

Two of three would be wrong on a ticker page. **`highlighted_in` is the discriminator.**

**Filter rules:**

1. **Always** pass `filter_entities=true`. Without it, every entity an article mentions is returned, not just tracked tickers
2. **Primary** = `highlighted_in == "title"`, **or** a `main_text` hit above the configured `match_score` floor
3. **Mention** = everything else. Store it, but hide it behind a toggle
4. `match_score` ranked correctly in the sample (34 / 17 / 12), but three samples cannot set a threshold. **Start permissive, then calibrate the floor against hand-labelled articles**
5. Apply the source allowlist (§7.4)
6. **Never rank or sort by `sentiment_score`.** In the sample, the incidental article scored 0.7783 positive while the genuine one scored 0. The score attaches to the matched highlight, not the article's thesis
7. **Do not store `highlight` text long-term** — it is a verbatim publisher excerpt. Use it to compute `is_primary`, then discard

**Timezone:** `published_at` is UTC with a `Z` suffix. **Convert to ET before aligning news to move dates**, or the two-day proximity window is off by a day on after-hours stories.

**Dedupe:** Marketaux returns a `similar` array — its own clustering. Use it first. Fall back to a normalized-title match within a same-day window. URL alone is insufficient: wire stories are republished at many URLs with identical text.

### 7.3 Sector-wide sources

**Filter at query time, not after.** Both Google News RSS and the GDELT DOC API accept keyword queries, so the query itself is the sector label.

- Google News RSS: `https://news.google.com/rss/search?q={query}`
- GDELT DOC API: keyword + date-range queries. **Disabled since 2026-12-11** (`rate_limits.sector_news.gdelt_enabled = false`): every request returned 429, including a single request after an hour idle, so the refusal is not caused by our request rate

Maintain 10–20 query strings in `data/sector_queries.txt`. Starting set: `semiconductors`, `AI chips`, `cloud computing`, `tech earnings`, `data center capex`.

MarketWatch (`feeds.marketwatch.com/marketwatch/topstories`) and Investing.com (`investing.com/rss/news_25.rss`) are general firehoses covering bonds, oil, retail, and the Fed alongside tech. Usable, but they require sector filtering; prefer the queryable sources.

Dedupe and the source allowlist apply here too. Ticker attribution does not.

### 7.4 Source allowlist — the biggest quality lever

Marketaux aggregates thousands of sources. In the three-article sample, one was Reuters via investing.com and two were low-quality SEO sites.

- Maintain ~30 trusted sources in `data/sources_allow.csv` with a keep/drop column
- Route everything else to an "other sources" bucket, or drop it
- Build the initial list empirically: run one query with `limit=50`, scan the `source` field across all 50 results, and classify

### 7.5 Known gap

A story about a universe name that Marketaux does not index will appear in the sector panel but never attach to the ticker.

- **v1: accept it.** Measure Marketaux's per-ticker recall before building any compensation
- **Later, if needed:** a regex for cashtags (`$NVDA`) and the financial-press parenthetical convention (`Nvidia Corp. (NASDAQ: NVDA)`) over sector articles, as bonus attribution. ~20 lines, near-zero false positives, no dictionary to maintain
- **Never** add fuzzy matching or embeddings for attribution. They produce confident garbage

### 7.6 Earnings calendar — unresolved

The "earnings upcoming" block depends on a free calendar source. Finnhub advertises earnings, IPO, and economic calendars at 60 calls/min on its free tier, but given that its stock candles moved to paid, **verify the calendar endpoint actually returns data on a free key before building the block.** FMP is the alternative.

If neither works, omit the block. The API returns `earnings_upcoming: null` and the UI hides the panel.

### 7.7 Rejected sources

| Source | Reason |
|---|---|
| Finnhub (prices) | US candles are paid; no adjusted close |
| EODHD | Free plan ~20 calls/day — too small |
| Benzinga, Finage, Barchart | Effectively paid |
| Apify Seeking Alpha scrapers | Paid per result; SA's public API exposes only the market-news feed, so the ticker parameter does not filter. Article bodies are paywalled |
| Unofficial Yahoo Finance scrapers | Fragile and against terms |
| Reddit | API restricted; commercial use needs a paid agreement. At most a mention count — never a sentiment signal, trivially manipulated |
| Analyst ratings (any) | Paid across all providers checked. Out of scope |

Note: **Tiingo appears twice in this project** — its End-of-Day *price* API is the chosen price source (§2), while its *news* API is a separate product and is not used. Keep the two rate limits distinct.

## 8. AI summaries

- Run in the nightly job, never on request
- Use a small, inexpensive model. Check current pricing at docs.claude.com
- **Default basis is headline and excerpt.** Set `summary_basis: "headline_excerpt"` on the row and label it in the UI
- Full article text may only be used where the publisher's terms permit. Check terms and `robots.txt` per source before any extraction
- **Store only** the summary, headline, source, and link. Never store full article text
- Every summary displays its source link
- Spot-check output regularly. Known failure modes: misstated figures, misattributed quotes

**Prompt requirements:**
- Summarize only what the supplied text states
- State explicitly when the text is too vague to summarize
- Do not infer, predict, or evaluate
- Do not produce a sentiment judgement
- Output 1–2 sentences

Also tag each article by type: `earnings`, `guidance`, `analyst_action`, `m_and_a`, `legal`, `other`. Tagging is useful; sentiment scoring is not.

## 9. Terms and licensing summary

| Source | Constraint |
|---|---|
| Tiingo free tier | Internal use only |
| Marketaux free tier | Check current terms |
| Seeking Alpha feeds | Stated personal, non-commercial use |
| MarketWatch feeds | Stated personal, non-commercial use |
| SEC EDGAR | Public domain; User-Agent required |
| Publisher article text | Per-publisher; check terms and robots.txt |

**Keep the dashboard private.** Several of these preclude redistribution.

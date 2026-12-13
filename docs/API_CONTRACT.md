# API Contract

The seam between the FastAPI read layer and the React front end. Both sides build against this document.

## 1. Design rules

- **One fat endpoint per screen**, not one per panel. The data is already precomputed by the nightly job, so there is no benefit to splitting and a real cost in round trips.
- **No endpoint triggers an external fetch.** Every response is assembled from SQLite rows written hours earlier. The single exception is the post-v1 intraday endpoint, which is deliberately isolated and writes nothing.
- **Read-only.** There are no POST, PUT, PATCH, or DELETE endpoints in v1. Nothing in the UI mutates state.
- **No pagination.** Single user, bounded data.
- **No authentication.** Localhost only.

## 2. Conventions

These four are load-bearing. Violating any of them produces wrong output rather than an error.

| Rule | Detail |
|---|---|
| **Nulls are explicit** | A missing value is `null`. Never `0`, never an omitted key. The UI renders `null` as an em dash. A missing margin rendered as `0` looks like a finding |
| **Returns are decimals** | `0.0523`, not `5.23` and not `"5.23%"`. Formatting belongs to the UI |
| **Timestamps** | ISO 8601 with offset: `2026-12-04T18:30:00-05:00` |
| **Dates** | `YYYY-MM-DD`, no time component |

Additional:
- Currency amounts are raw units (dollars), unscaled. No thousands or millions abbreviation server-side
- Ratios are numbers, not strings
- `"n/a — minimal debt"` style sentinels are **not** returned as values. Interest coverage returns `null` plus a `note` field (see `MetricSeries`)
- Every top-level response includes `as_of`

## 3. Endpoints

### `GET /api/meta`

Run status. The UI calls this first and displays `as_of` globally.

```json
{
  "run_id": "2026-12-04",
  "as_of": "2026-12-04T18:47:12-05:00",
  "status": "ok",
  "sources": {
    "tiingo":    { "calls": 101, "failures": 0 },
    "marketaux": { "calls": 11,  "failures": 0 },
    "sec":       { "calls": 104, "failures": 2 },
    "rss":       { "calls": 14,  "failures": 1 }
  }
}
```

`status` is `"ok"` or `"degraded"`. Degraded means the run completed but per-source failures exceeded `run.degraded_failure_tolerance`. The UI shows a banner; it does not hide the data.

### `GET /api/tickers`

Universe list, for search and navigation.

```json
[ { "symbol": "NVDA", "name": "NVIDIA Corporation" } ]
```

### `GET /api/sector`

Everything on the main page.

```json
{
  "as_of": "2026-12-04T18:47:12-05:00",
  "benchmark": {
    "symbol": "IGM",
    "ret_5d": 0.0184,
    "ret_mom": -0.0231,
    "ret_yoy": 0.1402
  },
  "breadth": { "up": 61, "down": 38, "flat": 2, "total": 101 },
  "movers": {
    "top":    [ "<MoverRow>" ],
    "bottom": [ "<MoverRow>" ],
    "other":  [ "<MoverRow>" ]
  },
  "news": {
    "reporting": [ "<ArticleRow>" ],
    "opinion":   [ "<ArticleRow>" ]
  },
  "filings": [ "<FilingRow>" ],
  "earnings_upcoming": null,
  "newly_tripped_flags": [
    { "symbol": "XYZ", "check_id": "ocf_below_net_income", "as_of_period": "FY2026 Q3" }
  ]
}
```

`movers.top` is the `universe.movers_best_n` (5) best trailing-5-day returns, `movers.bottom` the `movers_worst_n` (5) worst, worst first, and `movers.other` the next `movers_other_n` (5) largest moves in either direction, largest first. All three come from `ingest.returns.select_movers` after the `min_avg_volume` filter — the same selection the nightly Marketaux fetch checks first, so `has_news` is backed by a same-night check for every mover shown. Do not select movers any other way in the API.

`earnings_upcoming` is `null` when no free calendar source has been resolved. The UI hides the panel rather than rendering an empty one.

The "movers with no news" panel is derived client-side by filtering `movers` on `has_news == false`. No separate query.

### `GET /api/ticker/{symbol}`

Everything on the ticker page, all tabs.

```json
{
  "as_of": "2026-12-04T18:47:12-05:00",
  "header": {
    "symbol": "NVDA",
    "name": "NVIDIA Corporation",
    "price": 181.42,
    "ret_5d": 0.0231,
    "ret_mom": -0.0117,
    "ret_yoy": 0.2884,
    "flag_count": 1
  },
  "performance": {
    "series": [ { "date": "2026-12-04", "adj_close": 181.42 } ],
    "relative": { "ret_5d": 0.0047, "ret_mom": 0.0114, "ret_yoy": 0.1482 }
  },
  "news": {
    "primary":  [ "<ArticleRow>" ],
    "mentions": [ "<ArticleRow>" ]
  },
  "fundamentals": {
    "metrics":       [ "<MetricSeries>" ],
    "flags":         [ "<FlagRow>" ],
    "manual_checks": [ "<CheckRow>" ]
  }
}
```

`series` is the full stored history (~2 years). The UI windows it.

### `GET /api/ticker/{symbol}/intraday` — post-v1, not in scope

Documented only so its boundary is clear. This is the one endpoint permitted to fetch live. It writes nothing to the nightly tables and shares no code path with them.

## 4. Row shapes

### `MoverRow`

```json
{
  "symbol": "NVDA",
  "name": "NVIDIA Corporation",
  "ret_5d": 0.0231,
  "ret_rel_5d": 0.0047,
  "avg_volume": 184920113,
  "has_news": true
}
```

### `ArticleRow`

```json
{
  "uuid": "70cb577e-c2dd-4dde-b501-f713823a4939",
  "title": "...",
  "url": "https://...",
  "source": "investing.com",
  "published_at": "2026-12-03T14:22:00-05:00",
  "lane": "reporting",
  "ai_summary": "...",
  "summary_basis": "headline_excerpt",
  "tags": ["earnings"],
  "match_score": 34.29,
  "highlighted_in": "title",
  "is_primary": true,
  "author_disclosed_position": null
}
```

- `lane` is `"reporting"` or `"opinion"`
- `summary_basis` is `"headline_excerpt"` or `"full_text"`. The UI labels it
- `tags` from: `earnings`, `guidance`, `analyst_action`, `m_and_a`, `legal`, `other`
- `match_score`, `highlighted_in`, `is_primary` are `null` for sector-lane articles — those are never ticker-attributed
- `author_disclosed_position` is for opinion-lane items; `null` when unknown
- **`published_at` is returned in ET**, already converted from Marketaux's UTC
- **No `sentiment_score` field.** Deliberately absent from the contract so it cannot drive UI sort order

### `FilingRow`

```json
{
  "symbol": "NVDA",
  "form_type": "8-K",
  "filed_at": "2026-12-03",
  "url": "https://www.sec.gov/...",
  "item_codes": ["5.02"]
}
```

`item_codes` is empty for forms without items (10-Q, 10-K).

### `MetricSeries`

```json
{
  "metric": "fcf_conversion",
  "label": "FCF Conversion",
  "unit": "ratio",
  "note": null,
  "periods": [
    {
      "period_end": "2026-09-27",
      "fiscal_period": "FY2026 Q3",
      "value": 0.94,
      "restated": false,
      "note": null
    },
    {
      "period_end": "2026-06-28",
      "fiscal_period": "FY2026 Q2",
      "value": null,
      "restated": false,
      "note": "net income at or below floor — conversion not meaningful"
    }
  ]
}
```

- `unit` is one of `ratio`, `percent`, `currency`, `shares`, `turns`
- `value: null` means the metric could not be derived — a missing tag, a guard tripping, or an incomplete trailing-4Q window. The UI renders an em dash
- Series-level `note` carries an explanation that applies to the metric as a whole (a definition caveat). It is usually `null`
- **Per-period `note`** explains that one value. It is set in two cases: the value is `null` by design (e.g. `"minimal debt — coverage not meaningful"`, `"EBITDA zero or negative — ratio not meaningful"`, `"no debt tagged — check balance sheet"`), or the value is present but rests on an assumption (e.g. `"excludes short-term investments (none tagged)"`, `"tax inputs not tagged — statutory rate used"`). The UI shows it beside the value or the em dash. A `null` value with a `null` note means only that an input was not reported
- `restated: true` means EDGAR held more than one distinct value for that period and the latest-filed one was used
- **`period_end` is authoritative for ordering and cross-company comparison.** `fiscal_period` is a display label only — fiscal years are not aligned across companies

### `FlagRow`

```json
{
  "check_id": "dilutive_stock_comp",
  "label": "Dilutive stock compensation",
  "tripped": true,
  "as_of_period": "FY2026 Q3",
  "detail": "SBC 12.4% of revenue; diluted shares +1.8% YoY",
  "newly_tripped": false
}
```

`tripped` may be `null` when the inputs were unavailable — distinct from `false`, which means the check ran and passed.

### `CheckRow`

Manual checks. Displayed, never evaluated.

```json
{
  "check_id": "customer_concentration",
  "label": "Customer concentration above 10% of revenue",
  "reason_not_automated": "Narrative text in the 10-K, not an XBRL-tagged fact",
  "source_hint": "https://www.sec.gov/..."
}
```

`source_hint` links the latest 10-K so the user can go look. There is no `tripped` field — these are prompts, not results.

### `EarningsRow`

```json
{ "symbol": "NVDA", "expected_date": "2026-12-09", "confirmed": false }
```

## 5. Errors

| Status | When | Body |
|---|---|---|
| `404` | Unknown symbol, or symbol not in the universe | `{ "error": "unknown_symbol", "symbol": "ZZZZ" }` |
| `503` | No successful run has ever completed | `{ "error": "no_data", "last_attempt": "2026-12-04T18:30:00-05:00" }` |
| `200` + `status: "degraded"` | A run completed with failures above tolerance | Normal body; the UI shows a banner |

**A degraded run is not an error.** Serve the data and say so. Partial data with an honest label is more useful than a blank screen.

## 6. Empty and error states the UI must handle

Each of these is a normal condition, not a bug:

| Condition | Response | UI behaviour |
|---|---|---|
| Ticker has no news | `news.primary` and `news.mentions` both `[]` | "No articles matched in this window." Never pad |
| Ticker has no fundamentals (recent IPO, tag gaps) | `metrics` present, all `value: null` | Em dashes, with a note that filings are unavailable |
| Mover with no news | `has_news: false` | Feeds the "movers with no news" panel. This is a finding, not a gap |
| No earnings source | `earnings_upcoming: null` | Hide the panel entirely |
| Degraded run | `status: "degraded"` | Banner naming which sources failed |
| No run yet | `503` | Setup message, not a crash |
| Flag inputs unavailable | `tripped: null` | Render as "not evaluated", visually distinct from "passed" |

The distinction between `null` and `false` on `tripped`, and between `null` and `0` on every metric, is the difference between an honest dashboard and a misleading one.

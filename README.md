# Sector Dashboard

Personal, single-user research dashboard for the technology sector. Runs locally. Not a product. Not investment advice.

## Setup

### Prerequisites

- Python 3.13+ (via [pyenv](https://github.com/pyenv/pyenv))
- [uv](https://docs.astral.sh/uv/) for Python dependency management
- Node.js 24+ with npm
- [just](https://github.com/casey/just) command runner

### 1. Install Python and Node dependencies

```bash
# Python (from repo root)
uv sync

# Node (React frontend)
cd web && npm install && cd ..
```

### 2. Configure environment

```bash
cp .env.example .env
```

Fill in each key in `.env`:

| Key | Description |
|---|---|
| `TIINGO_TOKEN` | API token from [tiingo.com](https://www.tiingo.com) |
| `MARKETAUX_TOKEN` | API token from [marketaux.com](https://www.marketaux.com) |
| `ANTHROPIC_API_KEY` | API key for AI summaries |
| `SEC_USER_AGENT` | Required by SEC EDGAR, e.g. `"sector-dashboard you@example.com"` |

### 3. Initialise the database

```bash
uv run python shared/init_db.py
```

### 4. Place the ticker universe

`data/tickers.csv` is built by the universe-building step (Task 1.1). It ships with the repo once generated.

### 5. Commands

| Command | What it does |
|---|---|
| `just ingest` | Run the nightly batch job (fetches prices, fundamentals, news, filings) |
| `just api` | Start the FastAPI read layer on port 8000 |
| `just web` | Start the React dev server on port 3000 |
| `just news marketaux` | Per-ticker news only: one Marketaux call per symbol, up to 25 calls: 15 biggest movers, then the 10 longest-unfetched tickers |
| `just news sector` | Sector news only (Google News RSS, plus GDELT when `gdelt_enabled`; queries in `data/sector_queries.txt`) |
| `just news summarize` | AI summaries and type tags for stored articles that have none |
| `just news sources` | Every news source seen in saved payloads, with its status in `data/sources_allow.csv` |
| `just news reapply` | Re-apply the source allowlist and `news.match_score_floor` to stored articles (no network) |
| `just filings` | Rebuild filings and red flags from saved SEC submissions (no network; `--fetch` to refresh) |

This Marketaux free key allows 25 requests a day, 3 articles each. A full `just ingest` uses all of them, so a second news run the same day fetches nothing.

### 6. First-run note

The initial price backfill fetches ~2 years of daily data for ~101 tickers at Tiingo's rate limit of 50 requests/hour. **This takes roughly two hours** and is not hung. Progress is logged to stdout.

# Sector Dashboard commands

ingest:
    uv run python -m ingest

api:
    uv run uvicorn api.main:app --reload --port 8000

web:
    cd web && npm start

# recompute fundamentals + red flags from saved SEC payloads (no network; add --fetch to refresh)
fundamentals *ARGS:
    uv run python -m ingest.fundamentals {{ARGS}}

test:
    uv run pytest -q

# readable view of one ticker's stored returns, fundamentals and red flags (no network)
inspect SYMBOL *ARGS:
    uv run python -m scripts.inspect_ticker {{SYMBOL}} {{ARGS}}

# news steps: marketaux | sector | summarize | reapply | sources | report
news STEP:
    uv run python -m ingest.news {{STEP}}

# rebuild filings + red flags from saved SEC submissions (no network; add --fetch to refresh)
filings *ARGS:
    uv run python -m ingest.filings {{ARGS}}

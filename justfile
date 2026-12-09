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

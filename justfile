# Sector Dashboard commands

ingest:
    uv run python -m ingest

api:
    uv run uvicorn api.main:app --reload --port 8000

web:
    cd web && npm start

"""Initialise the SQLite database. Idempotent — safe to run repeatedly."""

import sqlite3
from pathlib import Path

from shared.config import get_config

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS tickers (
    symbol          TEXT PRIMARY KEY,
    name            TEXT,
    cik             TEXT,
    sector          TEXT,
    weight          REAL,
    added_manually  INTEGER NOT NULL DEFAULT 0,
    in_universe     INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS prices (
    symbol      TEXT    NOT NULL,
    date        TEXT    NOT NULL,
    open        REAL,
    high        REAL,
    low         REAL,
    close       REAL,
    adj_close   REAL,
    volume      INTEGER,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS fundamentals (
    symbol        TEXT NOT NULL,
    period_end    TEXT NOT NULL,
    fiscal_period TEXT NOT NULL,
    metric        TEXT NOT NULL,
    value         REAL,
    unit          TEXT,
    restated      INTEGER NOT NULL DEFAULT 0,
    source_accn   TEXT,
    note          TEXT,
    PRIMARY KEY (symbol, period_end, fiscal_period, metric)
);

CREATE TABLE IF NOT EXISTS filings (
    cik         TEXT    NOT NULL,
    symbol      TEXT    NOT NULL,
    accession   TEXT    NOT NULL,
    form_type   TEXT    NOT NULL,
    filed_at    TEXT    NOT NULL,
    item_codes  TEXT,
    url         TEXT,
    PRIMARY KEY (accession)
);

CREATE TABLE IF NOT EXISTS articles (
    uuid            TEXT PRIMARY KEY,
    title           TEXT,
    description     TEXT,
    snippet         TEXT,
    url             TEXT,
    source          TEXT,
    published_at    TEXT,
    lane            TEXT,
    ai_summary      TEXT,
    summary_basis   TEXT,
    tags            TEXT
);

CREATE TABLE IF NOT EXISTS article_tickers (
    uuid            TEXT    NOT NULL,
    symbol          TEXT    NOT NULL,
    match_score     REAL,
    highlighted_in  TEXT,
    sentiment_score REAL,
    is_primary      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (uuid, symbol),
    FOREIGN KEY (uuid) REFERENCES articles(uuid)
);

CREATE TABLE IF NOT EXISTS flag_results (
    run_id      TEXT    NOT NULL,
    symbol      TEXT    NOT NULL,
    check_id    TEXT    NOT NULL,
    tripped     INTEGER,
    as_of_period TEXT,
    detail      TEXT,
    PRIMARY KEY (run_id, symbol, check_id),
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS runs (
    run_id          TEXT PRIMARY KEY,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'running',
    config_hash     TEXT,
    source_calls    TEXT,
    source_failures TEXT
);

CREATE TABLE IF NOT EXISTS raw_responses (
    run_id      TEXT    NOT NULL,
    source      TEXT    NOT NULL,
    endpoint    TEXT    NOT NULL,
    payload     TEXT,
    fetched_at  TEXT    NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_prices_symbol ON prices(symbol);
CREATE INDEX IF NOT EXISTS idx_fundamentals_symbol ON fundamentals(symbol);
CREATE INDEX IF NOT EXISTS idx_filings_symbol ON filings(symbol);
CREATE INDEX IF NOT EXISTS idx_article_tickers_symbol ON article_tickers(symbol);
CREATE INDEX IF NOT EXISTS idx_raw_responses_run ON raw_responses(run_id, source);
"""


def init_db(db_path: str | Path | None = None) -> None:
    if db_path is None:
        db_path = get_config().paths.database
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.close()
    print(f"Database initialised: {path}")


if __name__ == "__main__":
    init_db()

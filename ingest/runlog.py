"""Run bookkeeping for ingest steps invoked on their own (`just news`, `just filings`)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

from shared.config import AppConfig


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def start_run(conn: sqlite3.Connection, label: str) -> str:
    run_id = now_utc().strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    conn.execute(
        "INSERT INTO runs (run_id, started_at, status) VALUES (?, ?, 'running')",
        (run_id, now_utc().isoformat()),
    )
    conn.commit()
    print(f"=== {label} run {run_id} ===")
    return run_id


def finish_run(
    conn: sqlite3.Connection,
    config: AppConfig,
    run_id: str,
    calls: dict[str, int],
    failures: dict[str, int],
) -> str:
    """Close the run. `degraded` when any source's failure rate exceeds the tolerance."""
    worst = max((failures.get(s, 0) / n for s, n in calls.items() if n), default=0.0)
    status = "ok" if worst <= config.run.degraded_failure_tolerance else "degraded"
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, source_calls = ?, source_failures = ? "
        "WHERE run_id = ?",
        (now_utc().isoformat(), status, json.dumps(calls), json.dumps(failures), run_id),
    )
    conn.commit()
    print(f"=== run {run_id} finished: {status} ===")
    return status


def store_raw(conn: sqlite3.Connection, run_id: str, source: str, endpoint: str, payload: str) -> None:
    conn.execute(
        "INSERT INTO raw_responses (run_id, source, endpoint, payload, fetched_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, source, endpoint, payload, now_utc().isoformat()),
    )
    conn.commit()


def last_ok_fetch(conn: sqlite3.Connection, source: str, endpoint: str) -> datetime | None:
    """When this exact endpoint was last fetched successfully (failed calls use another endpoint label)."""
    row = conn.execute(
        "SELECT MAX(fetched_at) FROM raw_responses WHERE source = ? AND endpoint = ?",
        (source, endpoint),
    ).fetchone()
    return datetime.fromisoformat(row[0]) if row and row[0] else None

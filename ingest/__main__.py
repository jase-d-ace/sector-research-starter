"""Entry point for the nightly ingest job: python -m ingest"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timezone

from shared.config import get_config, get_secrets
from shared.db import get_connection
from ingest.fundamentals import compute_fundamentals, fetch_companyfacts
from ingest.prices import fetch_prices


def main() -> None:
    config = get_config()
    secrets = get_secrets()
    conn = get_connection()

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    started_at = datetime.now(timezone.utc).isoformat()

    conn.execute(
        "INSERT INTO runs (run_id, started_at, status) VALUES (?, ?, 'running')",
        (run_id, started_at),
    )
    conn.commit()

    print(f"=== ingest run {run_id} ===")
    print()

    print("--- prices (Tiingo EOD) ---")
    calls, failures = fetch_prices(conn, config, secrets, run_id)
    print(f"  calls={calls}  failures={failures}")
    print()

    print("--- fundamentals (SEC EDGAR companyfacts) ---")
    sec_calls, sec_failures = fetch_companyfacts(conn, config, secrets, run_id)
    print(f"  calls={sec_calls}  failures={sec_failures}")
    compute_fundamentals(conn, config, run_id)
    print()

    finished_at = datetime.now(timezone.utc).isoformat()
    worst = max(failures / max(calls, 1), sec_failures / max(sec_calls, 1))
    status = "ok" if worst == 0 else (
        "degraded" if worst <= config.run.degraded_failure_tolerance else "failed"
    )

    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, source_calls = ?, source_failures = ? "
        "WHERE run_id = ?",
        (
            finished_at,
            status,
            json.dumps({"tiingo": calls, "sec": sec_calls}),
            json.dumps({"tiingo": failures, "sec": sec_failures}),
            run_id,
        ),
    )
    conn.commit()
    conn.close()

    print(f"=== run {run_id} finished: {status} ===")
    sys.exit(0 if status != "failed" else 1)


if __name__ == "__main__":
    main()

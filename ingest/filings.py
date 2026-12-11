"""EDGAR filings — Task 3.4. 8-K, 10-Q and 10-K per CIK, with 8-K item codes.

`fetch_submissions` is the only function here that touches the network. Each
payload goes to `data/raw/submissions/{SYMBOL}.json` with a pointer row in
`raw_responses` (the same arrangement as companyfacts), so `store_filings` and
the `governance_events` check can be re-run at any time without a request.

Only the `filings.recent` block is read (EDGAR's most recent ~1000 filings per
company); the older paged files are never needed for a dashboard of new filings.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

from ingest.runlog import store_raw
from shared.config import AppConfig, Secrets, ThresholdsConfig

SOURCE = "sec"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}"
FORMS = ("8-K", "10-Q", "10-K")
FORM_WITH_ITEMS = "8-K"
TIMEOUT_SECS = 60


def submissions_dir(config: AppConfig) -> Path:
    return Path(config.paths.raw_responses) / "submissions"


def _universe(conn: sqlite3.Connection, config: AppConfig) -> list[tuple[str, str]]:
    from ingest.fundamentals import universe
    return universe(conn, config)


def fetch_submissions(
    conn: sqlite3.Connection, config: AppConfig, secrets: Secrets, run_id: str
) -> tuple[int, int]:
    """Refresh the submissions file for every company in the universe. Returns (calls, failures)."""
    rl = config.rate_limits.sec
    out_dir = submissions_dir(config)
    out_dir.mkdir(parents=True, exist_ok=True)
    calls = failures = 0
    names = _universe(conn, config)

    for i, (symbol, cik) in enumerate(names, 1):
        if calls >= rl.max_calls_per_run:
            print(f"  hard stop: reached max_calls_per_run ({rl.max_calls_per_run})")
            break
        if not cik:
            print(f"  [{i}/{len(names)}] {symbol}: no CIK, skipped")
            continue
        url = SUBMISSIONS_URL.format(cik=cik)
        calls += 1
        try:
            resp = httpx.get(url, headers={"User-Agent": secrets.sec_user_agent}, timeout=TIMEOUT_SECS)
            resp.raise_for_status()
            resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            failures += 1
            print(f"  [{i}/{len(names)}] {symbol}: FAILED ({exc})")
        else:
            path = out_dir / f"{symbol}.json"
            tmp = path.with_suffix(".json.tmp")
            tmp.write_bytes(resp.content)
            tmp.replace(path)
            store_raw(conn, run_id, SOURCE, url, json.dumps({
                "file": str(path), "bytes": len(resp.content),
                "sha256": hashlib.sha256(resp.content).hexdigest(),
            }))
        time.sleep(1 / rl.requests_per_sec)

    print(f"  submissions: {calls - failures} of {len(names)} fetched")
    return calls, failures


def parse_recent(symbol: str, payload: dict) -> list[tuple]:
    """Rows for the `filings` table from one submissions payload."""
    recent = (payload.get("filings") or {}).get("recent") or {}
    cik = str(payload.get("cik", "")).lstrip("0")
    rows = []
    for accession, form, filed, items, document in zip(
        recent.get("accessionNumber", []), recent.get("form", []), recent.get("filingDate", []),
        recent.get("items", []), recent.get("primaryDocument", []),
    ):
        if form not in FORMS:
            continue
        codes = [c.strip() for c in (items or "").split(",") if c.strip()] if form == FORM_WITH_ITEMS else []
        folder = accession.replace("-", "")
        url = ARCHIVE_URL.format(cik=cik, accession=folder, document=document or "")
        rows.append((cik.zfill(10), symbol, accession, form, filed, json.dumps(codes), url))
    return rows


def store_filings(conn: sqlite3.Connection, config: AppConfig) -> int:
    """Rebuild `filings` rows from the payloads on disk. No network. Returns rows written."""
    total = 0
    for symbol, _cik in _universe(conn, config):
        path = submissions_dir(config) / f"{symbol}.json"
        if not path.exists():
            continue
        rows = parse_recent(symbol, json.loads(path.read_text()))
        conn.executemany(
            "INSERT OR REPLACE INTO filings (cik, symbol, accession, form_type, filed_at, item_codes, url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        total += len(rows)
    conn.commit()
    return total


def governance_events(
    conn: sqlite3.Connection, symbol: str, th: ThresholdsConfig, ingested: bool, today: date
) -> tuple[bool | None, str]:
    """§6.1 `governance_events`: an 8-K carrying a watched item code inside the lookback window.

    None when this ticker's filings have never been ingested, or when it files
    no 8-Ks at all (foreign private issuers file 6-K instead) — "nothing to
    look at" is not the same as "no governance event".
    """
    if not ingested:
        return None, "filings not ingested for this ticker"
    files_8k = conn.execute(
        "SELECT 1 FROM filings WHERE symbol = ? AND form_type = ? LIMIT 1", (symbol, FORM_WITH_ITEMS)
    ).fetchone()
    if files_8k is None:
        return None, "files no 8-Ks (e.g. a foreign private issuer) — not evaluable"
    since = (today - timedelta(days=th.governance_lookback_days)).isoformat()
    hits = []
    for r in conn.execute(
        "SELECT filed_at, item_codes FROM filings WHERE symbol = ? AND form_type = ? "
        "AND filed_at >= ? AND filed_at <= ? ORDER BY filed_at DESC",
        (symbol, FORM_WITH_ITEMS, since, today.isoformat()),
    ):
        watched = [c for c in json.loads(r["item_codes"] or "[]") if c in th.governance_8k_items]
        if watched:
            hits.append(f"{r['filed_at']} item {', '.join(watched)}")
    if hits:
        return True, f"8-K in the last {th.governance_lookback_days} days: " + "; ".join(hits)
    return False, f"no 8-K with items {', '.join(th.governance_8k_items)} in the last {th.governance_lookback_days} days"


def report_filings(conn: sqlite3.Connection) -> None:
    for r in conn.execute(
        "SELECT form_type, COUNT(*) AS n, COUNT(DISTINCT symbol) AS symbols, MIN(filed_at) AS first, "
        "MAX(filed_at) AS last FROM filings GROUP BY form_type ORDER BY form_type"
    ):
        print(f"  {r['form_type']:<5} {r['n']:>6} filings across {r['symbols']} tickers "
              f"({r['first']} … {r['last']})")


def main() -> None:
    import argparse

    from ingest.fundamentals import compute_fundamentals
    from ingest.runlog import finish_run, start_run
    from shared.config import get_config, get_secrets
    from shared.db import get_connection

    parser = argparse.ArgumentParser(description="Rebuild filings and re-evaluate red flags.")
    parser.add_argument("--fetch", action="store_true", help="refresh submissions from SEC first")
    args = parser.parse_args()
    config, conn = get_config(), get_connection()
    run_id = start_run(conn, "filings")
    calls = failures = 0
    if args.fetch:
        calls, failures = fetch_submissions(conn, config, get_secrets(), run_id)
    print(f"  filings: {store_filings(conn, config)} rows written")
    report_filings(conn)
    compute_fundamentals(conn, config, run_id)      # re-evaluates every check, governance included
    finish_run(conn, config, run_id, {SOURCE: calls}, {SOURCE: failures})
    conn.close()


if __name__ == "__main__":
    main()

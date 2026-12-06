"""Tiingo End-of-Day price fetcher with token bucket and backfill/incremental modes."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone

import httpx

from shared.config import AppConfig, Secrets

TIINGO_BASE = "https://api.tiingo.com/tiingo/daily"


class TokenBucket:
    """Simple token bucket rate limiter honouring per_hour from config."""

    def __init__(self, per_hour: int) -> None:
        self._interval = 3600.0 / per_hour
        self._next_allowed = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        if now < self._next_allowed:
            sleep_for = self._next_allowed - now
            print(f"  rate-limit: sleeping {sleep_for:.1f}s")
            time.sleep(sleep_for)
        self._next_allowed = time.monotonic() + self._interval


def fetch_prices(
    conn: sqlite3.Connection,
    config: AppConfig,
    secrets: Secrets,
    run_id: str,
) -> tuple[int, int]:
    """Fetch EOD prices for all tickers. Returns (calls_made, failures)."""
    rl = config.rate_limits.tiingo
    bucket = TokenBucket(rl.per_hour)

    tickers = [
        row[0]
        for row in conn.execute(
            "SELECT symbol FROM tickers WHERE in_universe = 1 ORDER BY symbol"
        ).fetchall()
    ]

    backfill_start = date.today() - timedelta(days=config.windows.backfill_years * 365)

    calls = 0
    failures = 0

    for i, symbol in enumerate(tickers, 1):
        if calls >= rl.max_calls_per_run:
            print(f"  hard stop: reached max_calls_per_run ({rl.max_calls_per_run})")
            break

        last_date = conn.execute(
            "SELECT MAX(date) FROM prices WHERE symbol = ?", (symbol,)
        ).fetchone()[0]

        if last_date:
            start_date = (
                datetime.strptime(last_date, "%Y-%m-%d").date() + timedelta(days=1)
            )
            if start_date > date.today():
                print(f"  [{i}/{len(tickers)}] {symbol}: up to date")
                continue
        else:
            start_date = backfill_start

        print(
            f"  [{i}/{len(tickers)}] {symbol}: fetching from {start_date} ...",
            end="",
            flush=True,
        )

        success = _fetch_one(
            conn, symbol, start_date, secrets.tiingo_token, bucket, rl, run_id
        )
        calls += 1

        if success:
            print(" ok")
        else:
            failures += 1
            print(" FAILED")

    return calls, failures


def _fetch_one(
    conn: sqlite3.Connection,
    symbol: str,
    start_date: date,
    token: str,
    bucket: TokenBucket,
    rl,
    run_id: str,
) -> bool:
    """Fetch and store prices for one ticker. Returns True on success."""
    url = f"{TIINGO_BASE}/{symbol}/prices"
    params = {
        "startDate": start_date.isoformat(),
        "token": token,
    }
    headers = {"Content-Type": "application/json"}

    for attempt in range(rl.max_retries + 1):
        bucket.wait()
        try:
            resp = httpx.get(url, params=params, headers=headers, timeout=30)
        except httpx.HTTPError:
            if attempt < rl.max_retries:
                _backoff(attempt, rl.backoff_base_secs)
                continue
            return False

        if resp.status_code == 200:
            data = resp.json()
            _store_raw(conn, run_id, symbol, url, resp.text)
            _store_prices(conn, symbol, data)
            return True

        if resp.status_code == 429:
            if attempt < rl.max_retries:
                _backoff(attempt, rl.backoff_base_secs)
                continue
            return False

        _store_raw(conn, run_id, symbol, url, resp.text)
        return False

    return False


def _backoff(attempt: int, base_secs: int) -> None:
    wait = base_secs * (2**attempt)
    print(f" 429/error, backoff {wait}s ...", end="", flush=True)
    time.sleep(wait)


def _store_raw(
    conn: sqlite3.Connection, run_id: str, symbol: str, endpoint: str, payload: str
) -> None:
    conn.execute(
        "INSERT INTO raw_responses (run_id, source, endpoint, payload, fetched_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            run_id,
            "tiingo",
            endpoint,
            payload,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()


def _store_prices(conn: sqlite3.Connection, symbol: str, data: list[dict]) -> None:
    if not data:
        return
    rows = []
    for d in data:
        dt = d["date"][:10]
        rows.append((
            symbol,
            dt,
            d.get("open"),
            d.get("high"),
            d.get("low"),
            d.get("close"),
            d.get("adjClose"),
            d.get("volume"),
        ))
    conn.executemany(
        "INSERT OR REPLACE INTO prices "
        "(symbol, date, open, high, low, close, adj_close, volume) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()

"""Fetch SEC company_tickers.json and populate the cik column in data/tickers.csv."""

import csv
import json
import sys
from pathlib import Path

import httpx

TICKERS_PATH = Path("data/tickers.csv")
SEC_URL = "https://www.sec.gov/files/company_tickers.json"
CACHE_PATH = Path("data/company_tickers.json")


def fetch_company_tickers(user_agent: str) -> dict:
    if CACHE_PATH.exists():
        print(f"Using cached {CACHE_PATH}")
        return json.loads(CACHE_PATH.read_text())

    print(f"Fetching {SEC_URL} ...")
    resp = httpx.get(SEC_URL, headers={"User-Agent": user_agent}, timeout=30)
    resp.raise_for_status()
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(resp.text)
    print(f"Cached to {CACHE_PATH}")
    return resp.json()


def build_lookup(raw: dict) -> dict[str, str]:
    """Map uppercase ticker -> 10-digit zero-padded CIK."""
    lookup: dict[str, str] = {}
    for entry in raw.values():
        symbol = entry["ticker"].upper()
        cik = str(entry["cik_str"]).zfill(10)
        if symbol not in lookup:
            lookup[symbol] = cik
    return lookup


def main() -> None:
    from dotenv import dotenv_values
    env = dotenv_values(".env")
    user_agent = env.get("SEC_USER_AGENT", "").strip()
    if not user_agent:
        print("ERROR: SEC_USER_AGENT is empty in .env", file=sys.stderr)
        sys.exit(1)

    raw = fetch_company_tickers(user_agent)
    lookup = build_lookup(raw)

    rows = []
    missing = []
    with open(TICKERS_PATH, newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        for row in reader:
            symbol = row["symbol"]
            cik = lookup.get(symbol, "")
            if not cik:
                missing.append(symbol)
            row["cik"] = cik
            rows.append(row)

    with open(TICKERS_PATH, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    populated = sum(1 for r in rows if r["cik"])
    print(f"\nPopulated {populated}/{len(rows)} CIKs.")

    if missing:
        print(f"\nFailed to resolve ({len(missing)}):")
        for s in missing:
            print(f"  {s}")
    else:
        print("All symbols resolved.")


if __name__ == "__main__":
    main()

"""Entry point for the nightly ingest job: python -m ingest"""

from __future__ import annotations

from shared.config import get_config, get_secrets
from shared.db import get_connection
from ingest import filings, marketaux, summaries
from ingest.articles import reapply_rules, report_split
from ingest.fundamentals import compute_fundamentals, fetch_companyfacts
from ingest.prices import fetch_prices
from ingest.runlog import finish_run, start_run
from ingest.sector_news import fetch_sector_news


def main() -> None:
    config = get_config()
    secrets = get_secrets()
    conn = get_connection()
    run_id = start_run(conn, "ingest")
    calls: dict[str, int] = {}
    failures: dict[str, int] = {}

    print("\n--- prices (Tiingo EOD) ---")
    calls["tiingo"], failures["tiingo"] = fetch_prices(conn, config, secrets, run_id)

    print("\n--- fundamentals and filings (SEC EDGAR) ---")
    facts_calls, facts_failures = fetch_companyfacts(conn, config, secrets, run_id)
    subs_calls, subs_failures = filings.fetch_submissions(conn, config, secrets, run_id)
    calls["sec"], failures["sec"] = facts_calls + subs_calls, facts_failures + subs_failures
    print(f"  filings: {filings.store_filings(conn, config)} rows written")
    compute_fundamentals(conn, config, run_id)

    print("\n--- per-ticker news (Marketaux) ---")   # after prices: priority order uses tonight's movers
    reapply_rules(conn, config)
    calls[marketaux.SOURCE], failures[marketaux.SOURCE] = marketaux.fetch_marketaux(conn, config, secrets, run_id)

    print("\n--- sector news (Google News RSS, GDELT) ---")
    sector_calls, sector_failures = fetch_sector_news(conn, config, run_id)
    calls.update(sector_calls)
    failures.update(sector_failures)
    report_split(conn)

    print("\n--- AI summaries ---")
    calls[summaries.SOURCE], failures[summaries.SOURCE] = summaries.summarize_articles(conn, config, secrets)

    print()
    for source, n in calls.items():
        print(f"  {source:<12} calls={n}  failures={failures.get(source, 0)}")
    finish_run(conn, config, run_id, calls, failures)
    conn.close()


if __name__ == "__main__":
    main()

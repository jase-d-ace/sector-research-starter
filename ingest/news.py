"""News CLI: `just news <step>`. Each fetching step is also called by the nightly job."""

from __future__ import annotations

import argparse

from ingest.articles import reapply_rules, report_split
from ingest.runlog import finish_run, start_run
from shared.config import get_config, get_secrets
from shared.db import get_connection


def report_sources(conn, config) -> None:
    """Every source seen in saved raw payloads, with article counts and its allowlist status."""
    import json
    from collections import Counter

    from ingest.articles import load_allowlist, normalize_source
    from ingest.marketaux import SOURCE as MARKETAUX
    from ingest.sector_news import GDELT, GOOGLE, parse_gdelt, parse_google

    seen: dict[str, Counter] = {}
    for r in conn.execute(
        "SELECT source, endpoint, payload FROM raw_responses WHERE source IN (?, ?, ?)",
        (MARKETAUX, GOOGLE, GDELT),
    ):
        if r["source"] == MARKETAUX:
            names = [normalize_source(a.get("source")) for a in json.loads(r["payload"]).get("data") or []]
        else:
            parse = parse_google if r["source"] == GOOGLE else parse_gdelt
            names = [a.source for a in parse(r["payload"])]
        for name in names:
            seen.setdefault(name, Counter())[r["source"]] += 1
    allow = load_allowlist(config.news).entries or {}
    print("source,articles_seen,via,allowlist")
    for name, c in sorted(seen.items(), key=lambda kv: -sum(kv[1].values())):
        keep, lane = allow.get(name, (None, None))
        status = "UNCLASSIFIED" if keep is None else (f"keep:{lane}" if keep else "drop")
        print(f"{name},{sum(c.values())},{'+'.join(sorted(c))},{status}")


def main() -> None:
    parser = argparse.ArgumentParser(description="News ingest steps.")
    parser.add_argument("step", choices=["marketaux", "sector", "summarize", "reapply", "sources", "report"])
    args = parser.parse_args()
    config, conn = get_config(), get_connection()

    if args.step == "marketaux":
        from ingest.marketaux import SOURCE, fetch_marketaux
        run_id = start_run(conn, "marketaux")
        reapply_rules(conn, config)
        calls, failures = fetch_marketaux(conn, config, get_secrets(), run_id)
        report_split(conn)
        finish_run(conn, config, run_id, {SOURCE: calls}, {SOURCE: failures})
    elif args.step == "sector":
        from ingest.sector_news import fetch_sector_news
        run_id = start_run(conn, "sector news")
        reapply_rules(conn, config)
        calls, failures = fetch_sector_news(conn, config, run_id)
        report_split(conn)
        finish_run(conn, config, run_id, calls, failures)
    elif args.step == "summarize":
        from ingest.summaries import SOURCE, summarize_articles
        run_id = start_run(conn, "summaries")
        calls, failures = summarize_articles(conn, config, get_secrets())
        finish_run(conn, config, run_id, {SOURCE: calls}, {SOURCE: failures})
    elif args.step == "sources":
        report_sources(conn, config)
    elif args.step == "reapply":
        reapply_rules(conn, config)
        report_split(conn)
    elif args.step == "report":
        report_split(conn)
    conn.close()


if __name__ == "__main__":
    main()

"""Sector-wide news — DATA_SOURCES.md §7.3.

Google News RSS and the GDELT DOC API are each asked the keyword queries in
`data/sector_queries.txt`; the query is the sector label. These articles are
NEVER attributed to a ticker: nothing here writes `article_tickers`.

Neither source supplies an excerpt, so `description` and `snippet` stay null.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from ingest.articles import Article, ArticleStore, normalize_source
from ingest.runlog import last_ok_fetch, now_utc, store_raw
from shared.config import AppConfig

QUERIES_PATH = Path("data/sector_queries.txt")
GOOGLE, GDELT = "google_news", "gdelt"
GOOGLE_URL = "https://news.google.com/rss/search"
GDELT_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
TIMEOUT_SECS = 30
GDELT_SEENDATE = "%Y%m%dT%H%M%SZ"
ONE_DAY = timedelta(days=1)


def load_queries(path: Path = QUERIES_PATH) -> list[str]:
    lines = (line.strip() for line in path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _article(url: str, title: str, source: str, published: datetime) -> Article:
    return Article(
        uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, url)),
        title=title, url=url, source=normalize_source(source), published_at=published,
    )


def parse_google(xml_text: str) -> list[Article]:
    out = []
    for item in ET.fromstring(xml_text).iter("item"):
        src = item.find("source")
        title, link, pub = item.findtext("title"), item.findtext("link"), item.findtext("pubDate")
        if src is None or not src.get("url") or not title or not link or not pub:
            continue
        suffix = f" - {src.text}"          # Google appends the publisher name to every headline
        if src.text and title.endswith(suffix):
            title = title[: -len(suffix)]
        out.append(_article(link, title, src.get("url"), parsedate_to_datetime(pub)))
    return out


def parse_gdelt(json_text: str) -> list[Article]:
    out = []
    for a in json.loads(json_text).get("articles") or []:
        if not a.get("url") or not a.get("title") or not a.get("domain") or not a.get("seendate"):
            continue
        seen = datetime.strptime(a["seendate"], GDELT_SEENDATE).replace(tzinfo=timezone.utc)
        out.append(_article(a["url"], a["title"], a["domain"], seen))
    return out


def _get_google(query: str, days: int) -> str:
    resp = httpx.get(
        GOOGLE_URL,
        params={"q": f"{query} when:{days}d", "hl": "en-US", "gl": "US", "ceid": "US:en"},
        timeout=TIMEOUT_SECS, follow_redirects=True,
    )
    resp.raise_for_status()
    return resp.text


def _get_gdelt(query: str, days: int, max_records: int) -> str:
    phrase = f'"{query}"' if " " in query else query
    resp = httpx.get(
        GDELT_URL,
        params={"query": f"{phrase} sourcelang:english", "mode": "artlist", "format": "json",
                "sort": "datedesc", "maxrecords": max_records, "timespan": f"{days}d"},
        timeout=TIMEOUT_SECS,
    )
    resp.raise_for_status()
    json.loads(resp.text)  # GDELT reports query errors as plain text with HTTP 200
    return resp.text


def fetch_sector_news(
    conn: sqlite3.Connection, config: AppConfig, run_id: str
) -> tuple[dict[str, int], dict[str, int]]:
    """Run every query against both sources. Returns (calls, failures) keyed by source."""
    rl = config.rate_limits.sector_news
    store = ArticleStore(conn, config)
    if store.allowlist.entries is None:
        print("  WARNING: data/sources_allow.csv is missing — no source filtering, lane left null")
    first_run_floor = now_utc() - timedelta(days=config.news.first_run_lookback_days)
    sources = (GOOGLE, GDELT) if rl.gdelt_enabled else (GOOGLE,)
    if not rl.gdelt_enabled:
        print("  GDELT disabled in config (rate_limits.sector_news.gdelt_enabled) — Google News only")
    calls = {s: 0 for s in sources}
    failures = {s: 0 for s in sources}

    for query in load_queries():
        for source in sources:
            if sum(calls.values()) >= rl.max_calls_per_run:
                print(f"  hard stop: reached max_calls_per_run ({rl.max_calls_per_run})")
                return calls, failures
            since = last_ok_fetch(conn, source, query) or first_run_floor
            days = max(1, math.ceil((now_utc() - since) / ONE_DAY))
            calls[source] += 1
            try:
                if source == GOOGLE:
                    text = _get_google(query, days)
                    articles = parse_google(text)
                else:
                    text = _get_gdelt(query, days, rl.max_records)
                    articles = parse_gdelt(text)
            except (httpx.HTTPError, ValueError, ET.ParseError) as exc:
                failures[source] += 1
                print(f"  {source:<12} {query!r}: FAILED ({type(exc).__name__}: {str(exc)[:80]})")
            else:
                store_raw(conn, run_id, source, query, text)
                fresh = sorted((a for a in articles if a.published_at >= since),
                               key=lambda a: a.published_at, reverse=True)[: rl.max_records]
                before = store.stats.inserted
                for art in fresh:
                    store.add(art)
                conn.commit()
                print(f"  {source:<12} {query!r}: {len(articles)} returned, {len(fresh)} in window, "
                      f"{store.stats.inserted - before} stored")
            time.sleep(rl.min_interval_secs)

    s = store.stats
    print(f"  this run: {s.inserted} new sector articles, {s.duplicates} duplicates folded, "
          f"{s.not_allowed} from sources not on the allowlist")
    return calls, failures

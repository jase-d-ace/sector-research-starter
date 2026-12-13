"""News ingest (Phase 3): primary/mention rule, dedupe, allowlist, sector isolation. No network."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ingest.articles import Allowlist, Article, ArticleStore, is_primary, normalize_source, reapply_rules
from ingest.marketaux import ENDPOINT_PREFIX, priority_order, store_payload, strip_highlight_text
from ingest.sector_news import parse_gdelt, parse_google
from shared.config import load_config
from shared.init_db import SCHEMA

CONFIG = load_config(Path(__file__).resolve().parent.parent / "config.toml")
NEWS = CONFIG.news
FLOOR = NEWS.match_score_floor
T0 = datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc)
OPEN = Allowlist(None, enforce=True)          # allowlist file absent: nothing filtered


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def entity(symbol: str, score: float, *places: str) -> dict:
    return {"symbol": symbol, "match_score": score, "sentiment_score": 0.5,
            "highlights": [{"highlight": "verbatim publisher text", "sentiment": 0.5, "highlighted_in": p}
                           for p in places]}


def mx(uuid: str, title: str, entities: list[dict], similar: tuple[str, ...] = (),
       published: datetime = T0, source: str = "reuters.com") -> dict:
    return {"uuid": uuid, "title": title, "description": "d", "snippet": "s",
            "url": f"https://{source}/{uuid}", "source": source,
            "published_at": published.strftime("%Y-%m-%dT%H:%M:%S.000000Z"),
            "entities": entities, "similar": [{"uuid": s} for s in similar]}


def ingest(conn, *articles: dict, allow: Allowlist = OPEN, universe=frozenset({"NVDA", "TSLA"})):
    store = ArticleStore(conn, CONFIG, allow)
    store_payload({"data": list(articles)}, store, CONFIG, set(universe))
    conn.commit()
    return store


def test_primary_rule():
    assert is_primary("title", FLOOR - 1, NEWS) is True            # title hit, any score
    assert is_primary("main_text", FLOOR, NEWS) is True            # body hit at the floor
    assert is_primary("main_text", FLOOR - 0.1, NEWS) is False
    assert is_primary("main_text", None, NEWS) is False            # unknown score is not a pass
    assert is_primary(None, FLOOR + 50, NEWS) is False             # no highlight at all


def test_primary_and_mention_are_stored_and_classified():
    conn = db()
    ingest(conn,
           mx("a", "Nvidia ships", [entity("NVDA", FLOOR - 5, "main_text", "title")]),
           mx("b", "Market recap", [entity("TSLA", FLOOR - 5, "main_text")]),
           mx("c", "Someone else", [entity("ZZZZ", 99, "title")]))
    rows = {r["uuid"]: r for r in conn.execute("SELECT * FROM article_tickers")}
    assert rows["a"]["is_primary"] == 1 and rows["a"]["highlighted_in"] == "title"
    assert rows["b"]["is_primary"] == 0 and rows["b"]["highlighted_in"] == "main_text"
    assert "c" not in rows                                         # not a universe symbol
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 2


def test_published_at_is_stored_in_eastern_time():
    conn = db()
    ingest(conn, mx("a", "After-hours story", [entity("NVDA", 30, "title")]))
    # 23:30 UTC on Dec 3 is 18:30 ET the same day; 03:30 UTC would be the previous ET day.
    assert conn.execute("SELECT published_at FROM articles").fetchone()[0] == "2026-12-03T18:30:00-05:00"


def test_similar_cluster_folds_into_stored_article_and_keeps_the_ticker():
    conn = db()
    ingest(conn, mx("a", "Nvidia ships", [entity("NVDA", 30, "title")]))
    store = ingest(conn, mx("b", "A different headline", [entity("TSLA", 30, "title")], similar=("a",)))
    assert store.stats.duplicates == 1
    assert [r[0] for r in conn.execute("SELECT uuid FROM articles")] == ["a"]
    assert {r[0] for r in conn.execute("SELECT symbol FROM article_tickers WHERE uuid = 'a'")} == {"NVDA", "TSLA"}


def test_title_dedupe_respects_the_window():
    conn = db()
    window = timedelta(hours=NEWS.dedupe_title_window_hours)
    ingest(conn, mx("a", "Nvidia Ships New Chip!", [entity("NVDA", 30, "title")]))
    ingest(conn, mx("b", "nvidia ships new chip", [entity("NVDA", 30, "title")],
                    published=T0 + window, source="apnews.com"))
    ingest(conn, mx("c", "nvidia ships new chip", [entity("NVDA", 30, "title")],
                    published=T0 + window + timedelta(hours=1), source="apnews.com"))
    assert {r[0] for r in conn.execute("SELECT uuid FROM articles")} == {"a", "c"}


def test_repeat_sighting_never_downgrades_a_primary():
    conn = db()
    ingest(conn, mx("a", "Nvidia ships", [entity("NVDA", 30, "title")]))
    ingest(conn, mx("a", "Nvidia ships", [entity("NVDA", FLOOR - 5, "main_text")]))
    assert conn.execute("SELECT is_primary FROM article_tickers").fetchone()[0] == 1


def test_allowlist_drops_unlisted_and_dropped_sources_and_sets_lane():
    conn = db()
    allow = Allowlist({"reuters.com": (True, "reporting"), "seekingalpha.com": (True, "opinion"),
                       "seo-farm.biz": (False, None)}, enforce=True)
    store = ingest(conn,
                   mx("a", "One", [entity("NVDA", 30, "title")], source="reuters.com"),
                   mx("b", "Two", [entity("NVDA", 30, "title")], source="seekingalpha.com"),
                   mx("c", "Three", [entity("NVDA", 30, "title")], source="seo-farm.biz"),
                   mx("d", "Four", [entity("NVDA", 30, "title")], source="never-heard-of.it"),
                   allow=allow)
    assert dict(conn.execute("SELECT uuid, lane FROM articles").fetchall()) == {"a": "reporting", "b": "opinion"}
    assert store.stats.not_allowed == 2
    assert conn.execute("SELECT COUNT(*) FROM article_tickers").fetchone()[0] == 2
    lenient = dataclasses.replace(allow, enforce=False)
    assert lenient.decide("never-heard-of.it") == (True, None)
    assert lenient.decide("seo-farm.biz") == (False, None)


def test_sector_articles_never_get_a_ticker_and_yield_to_the_tagged_copy():
    conn = db()
    store = ArticleStore(conn, CONFIG, OPEN)
    sector = Article("s1", "Nvidia (NASDAQ: NVDA) ships new chip", "https://x/1", "reuters.com", T0)
    assert store.add(sector) == "s1"
    assert store.add(dataclasses.replace(sector, uuid="s2", url="https://x/2")) == "s1"   # title duplicate
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM article_tickers").fetchone()[0] == 0        # cashtag ignored

    store = ingest(conn, mx("m1", "Nvidia (NASDAQ: NVDA) ships new chip", [entity("NVDA", 30, "title")]))
    assert store.stats.replaced_sector == 1
    assert [r[0] for r in conn.execute("SELECT uuid FROM articles")] == ["m1"]
    # and a later sector copy folds into the tagged article without touching article_tickers
    assert ArticleStore(conn, CONFIG, OPEN).add(dataclasses.replace(sector, uuid="s3")) == "m1"
    assert conn.execute("SELECT COUNT(*) FROM article_tickers").fetchone()[0] == 1


def test_reapply_recomputes_primary_from_stored_columns():
    conn = db()
    ingest(conn, mx("a", "Recap", [entity("TSLA", FLOOR + 1, "main_text")]))
    assert conn.execute("SELECT is_primary FROM article_tickers").fetchone()[0] == 1
    stricter = dataclasses.replace(CONFIG, news=dataclasses.replace(NEWS, match_score_floor=FLOOR + 2))
    reapply_rules(conn, stricter)
    assert conn.execute("SELECT is_primary FROM article_tickers").fetchone()[0] == 0


def test_highlight_text_is_stripped_everywhere_but_the_discriminator_survives():
    art = mx("a", "t", [entity("NVDA", 30, "title")])
    art["similar"] = [{"uuid": "b", "entities": [entity("NVDA", 30, "main_text")]}]
    stripped = json.dumps(strip_highlight_text({"data": [art]}))
    assert "verbatim publisher text" not in stripped
    assert '"highlighted_in": "title"' in stripped


def test_sentiment_is_not_in_the_articles_table():
    cols = {r[1] for r in db().execute("PRAGMA table_info(articles)")}
    assert not any("sentiment" in c for c in cols)


def test_parse_google_rss():
    xml = """<rss><channel><item>
      <title>Chip stocks slide - Reuters</title>
      <link>https://news.google.com/rss/articles/abc</link>
      <pubDate>Thu, 03 Dec 2026 23:30:00 GMT</pubDate>
      <source url="https://www.reuters.com">Reuters</source>
    </item><item><title>No source - Nobody</title><link>https://x</link>
      <pubDate>Thu, 03 Dec 2026 23:30:00 GMT</pubDate></item></channel></rss>"""
    (art,) = parse_google(xml)
    assert (art.title, art.source, art.published_at) == ("Chip stocks slide", "reuters.com", T0)
    assert art.uuid == parse_google(xml)[0].uuid                    # deterministic from the URL


def test_parse_gdelt():
    payload = json.dumps({"articles": [
        {"url": "https://www.cnbc.com/a", "title": "AI capex", "seendate": "20261203T233000Z", "domain": "cnbc.com"},
        {"url": "https://x/b", "title": "", "seendate": "20261203T233000Z", "domain": "x"},
    ]})
    (art,) = parse_gdelt(payload)
    assert (art.source, art.published_at) == ("cnbc.com", T0)
    assert parse_gdelt("{}") == []


def test_normalize_source():
    assert normalize_source("https://www.Reuters.com/markets") == "reuters.com"


def test_priority_is_movers_first_then_longest_unfetched():
    conn = db()
    days = CONFIG.windows.weekly_trading_days
    u = CONFIG.universe
    n_movers = u.movers_best_n + u.movers_worst_n + u.movers_other_n
    symbols = [f"S{i:02d}" for i in range(n_movers + 5)]     # movers, 4 quiet, 1 thinly traded
    conn.execute("INSERT INTO runs (run_id, started_at) VALUES ('r', 'x')")
    for i, sym in enumerate(symbols):                       # S00 moves least, the last one most
        conn.execute("INSERT INTO tickers (symbol, weight) VALUES (?, ?)", (sym, 1.0))
        for d in range(days + 1):
            price = 100.0 if d < days else 100.0 + (i + 1) * (-1) ** i   # alternate up and down
            conn.execute("INSERT INTO prices (symbol, date, adj_close) VALUES (?, ?, ?)",
                         (sym, f"2026-12-{d + 1:02d}", price))
    quiet = symbols[:4]                                      # the four smallest moves
    for sym, at in zip(quiet[1:], ("2026-12-03", "2026-12-01", "2026-12-02")):
        conn.execute("INSERT INTO raw_responses VALUES ('r', 'marketaux', ?, '{}', ?)",
                     (ENDPOINT_PREFIX + sym, at))
    conn.execute("INSERT INTO raw_responses VALUES ('r', 'marketaux', ?, '{}', '2026-12-09')",
                 (ENDPOINT_PREFIX + quiet[0] + " [HTTP 402]",))    # a failed call is not a fetch

    # the biggest mover trades too thinly for the movers list, so it gets no mover slot
    thin = symbols[-1]
    conn.execute("UPDATE prices SET volume = ? WHERE symbol != ?", (CONFIG.universe.min_avg_volume, thin))
    conn.execute("UPDATE prices SET volume = ? WHERE symbol = ?", (CONFIG.universe.min_avg_volume - 1, thin))

    order, lead = priority_order(conn, CONFIG)
    assert lead == n_movers
    assert thin not in order[:n_movers]
    symbols = symbols[:-1]                                   # the rest of the test as if it were absent
    ups = [x for i, x in enumerate(symbols) if i % 2 == 0][::-1]     # even index moves up, bigger later
    downs = [x for i, x in enumerate(symbols) if i % 2 == 1][::-1]
    best, worst = ups[: u.movers_best_n], downs[: u.movers_worst_n]
    other = [x for x in symbols[::-1] if x not in best + worst][: u.movers_other_n]
    assert order[:n_movers] == best + worst + other
    rest = order[n_movers:]
    assert rest[:2] == [thin, quiet[0]] or rest[:2] == [quiet[0], thin]   # never fetched first (tie by weight, symbol)
    assert rest[-3:] == [quiet[2], quiet[3], quiet[1]]                    # then oldest fetch first


def test_select_movers_shows_best_and_worst_even_when_moves_are_lopsided():
    from ingest.returns import select_movers
    u = CONFIG.universe
    # a selloff: many big losers, only small gains — the best gainers still get their slots
    ranked = [{"symbol": f"UP{i}", "weekly": 0.01 * (10 - i)} for i in range(8)] + \
             [{"symbol": f"DN{i}", "weekly": -0.05 - 0.01 * i} for i in range(12)] + \
             [{"symbol": u.benchmark_symbol, "weekly": 0.5}]
    ranked.sort(key=lambda r: -r["weekly"])
    m = select_movers(ranked, CONFIG)
    assert [r["symbol"] for r in m["top"]] == [f"UP{i}" for i in range(u.movers_best_n)]
    assert [r["symbol"] for r in m["bottom"]] == [f"DN{i}" for i in range(11, 11 - u.movers_worst_n, -1)]
    other = [r["symbol"] for r in m["other"]]
    assert other == [f"DN{i}" for i in range(11 - u.movers_worst_n, 11 - u.movers_worst_n - u.movers_other_n, -1)]
    shown = [r["symbol"] for k in m for r in m[k]]
    assert len(shown) == len(set(shown)) and u.benchmark_symbol not in shown


def test_select_movers_never_repeats_a_ticker_in_a_small_universe():
    from ingest.returns import select_movers
    ranked = [{"symbol": s, "weekly": w} for s, w in (("A", 0.03), ("B", 0.01), ("C", -0.02))]
    m = select_movers(ranked, CONFIG)
    shown = [r["symbol"] for k in m for r in m[k]]
    assert sorted(shown) == ["A", "B", "C"]

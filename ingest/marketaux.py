"""Marketaux per-ticker news — DATA_SOURCES.md §7.2.

The free tier returns `page_limit` (3) articles per request, so the run spends
its call budget one symbol at a time: the biggest movers first
(`mover_calls_per_run`), then whichever symbols were fetched longest ago, so the
whole universe rotates through the remaining calls. Each symbol keeps its own
`published_after`.

Stored raw payloads have the `highlight` excerpt text removed (it is verbatim
publisher text, §7.2 rule 7). `highlighted_in` and `match_score` are kept, which
is everything `is_primary` needs, so the floor can be re-tuned without a call.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx

from ingest.articles import MAIN_TEXT, TITLE, Article, ArticleStore, is_primary, normalize_source
from ingest.returns import _avg_volume, compute_returns
from ingest.runlog import last_ok_fetch, now_utc, store_raw
from shared.config import AppConfig, Secrets

SOURCE = "marketaux"
URL = "https://api.marketaux.com/v1/news/all"
TIMEOUT_SECS = 30
QUOTA_STATUSES = (402, 429)  # usage limit reached — further calls today cannot succeed


ENDPOINT_PREFIX = "news/all?symbols="


def last_fetched(conn: sqlite3.Connection) -> dict[str, str]:
    """symbol → ISO time of its last successful fetch (failed calls carry an `[HTTP n]` endpoint suffix)."""
    out: dict[str, str] = {}
    for r in conn.execute(
        "SELECT endpoint, MAX(fetched_at) AS at FROM raw_responses "
        "WHERE source = ? AND endpoint LIKE ? AND endpoint NOT LIKE '%[HTTP%' GROUP BY endpoint",
        (SOURCE, ENDPOINT_PREFIX + "%"),
    ):
        for symbol in r["endpoint"].removeprefix(ENDPOINT_PREFIX).split(","):
            out[symbol] = max(out.get(symbol, ""), r["at"])
    return out


def priority_order(conn: sqlite3.Connection, config: AppConfig) -> tuple[list[str], int]:
    """Universe symbols in fetch order, and how many of them lead as movers. No benchmark.

    First the `mover_calls_per_run` symbols with the largest absolute weekly
    move (ties by index weight), among those passing the same `min_avg_volume`
    filter the dashboard's movers list uses. Then everything else, longest-unfetched first
    (never-fetched before all, ties by weight) — so with a budget that covers
    only part of the universe, every ticker still comes round in turn instead
    of the quiet ones never being asked about.
    """
    returns = compute_returns(conn, config)
    rows = conn.execute(
        "SELECT symbol, weight FROM tickers WHERE in_universe = 1 AND symbol != ?",
        (config.universe.benchmark_symbol,),
    ).fetchall()
    weight = {r["symbol"]: r["weight"] or 0.0 for r in rows}

    def by_move(symbol: str):
        move = returns.get(symbol, {}).get("weekly")
        return (move is None, -abs(move) if move is not None else 0.0, -weight[symbol], symbol)

    u = config.universe
    liquid = {s for s in weight
              if (v := _avg_volume(conn, s, u.volume_lookback_days)) is not None and v >= u.min_avg_volume}
    ranked = sorted(weight, key=by_move)
    movers = [s for s in ranked
              if s in liquid and returns.get(s, {}).get("weekly") is not None
              ][: config.rate_limits.marketaux.mover_calls_per_run]
    fetched = last_fetched(conn)
    rest = sorted((s for s in ranked if s not in movers),
                  key=lambda s: (fetched.get(s, ""), -weight[s], s))
    return movers + rest, len(movers)


def calls_used_today(conn: sqlite3.Connection) -> int:
    midnight = now_utc().replace(hour=0, minute=0, second=0, microsecond=0)
    return conn.execute(
        "SELECT COUNT(*) FROM raw_responses WHERE source = ? AND fetched_at >= ?",
        (SOURCE, midnight.isoformat()),
    ).fetchone()[0]


def strip_highlight_text(node):
    """Remove every `highlight` excerpt, wherever it sits (articles and their `similar` copies)."""
    if isinstance(node, dict):
        node.pop("highlight", None)
        for v in node.values():
            strip_highlight_text(v)
    elif isinstance(node, list):
        for v in node:
            strip_highlight_text(v)
    return node


def highlighted_in(entity: dict) -> str | None:
    places = {h.get("highlighted_in") for h in entity.get("highlights") or []}
    if TITLE in places:
        return TITLE
    return MAIN_TEXT if MAIN_TEXT in places else None


def store_payload(payload: dict, store: ArticleStore, config: AppConfig, universe: set[str]) -> dict[str, int]:
    """Write one response's articles and ticker rows. Returns counts for the run report."""
    counts = {"primary": 0, "mention": 0}
    for raw in payload.get("data") or []:
        entities = []
        for ent in raw.get("entities") or []:
            symbol = ent.get("symbol")
            if symbol not in universe:
                continue
            where = highlighted_in(ent)
            primary = is_primary(where, ent.get("match_score"), config.news)
            if primary or config.news.store_mentions:
                entities.append((symbol, ent.get("match_score"), where, ent.get("sentiment_score"), primary))
        if not entities:
            continue
        art = Article(
            uuid=raw["uuid"],
            title=raw.get("title") or "",
            url=raw.get("url") or "",
            source=normalize_source(raw.get("source")),
            published_at=datetime.fromisoformat(raw["published_at"].replace("Z", "+00:00")),
            description=raw.get("description") or None,
            snippet=raw.get("snippet") or None,
        )
        similar = tuple(s["uuid"] for s in raw.get("similar") or [] if s.get("uuid"))
        uuid = store.add(art, similar=similar, attributed=True)
        if uuid is None:
            continue
        for symbol, score, where, sentiment, primary in entities:
            store.attach(uuid, symbol, score, where, sentiment, primary)
            counts["primary" if primary else "mention"] += 1
    return counts


def fetch_marketaux(
    conn: sqlite3.Connection, config: AppConfig, secrets: Secrets, run_id: str
) -> tuple[int, int]:
    """Fetch per-ticker news in priority order. Returns (calls, failures)."""
    rl = config.rate_limits.marketaux
    store = ArticleStore(conn, config)
    symbols, n_movers = priority_order(conn, config)
    universe = set(symbols)
    batches = [symbols[i:i + rl.symbols_per_call] for i in range(0, len(symbols), rl.symbols_per_call)]

    used = calls_used_today(conn)
    budget = max(0, min(rl.max_calls_per_run, rl.per_day - used))
    print(f"  {len(symbols)} symbols; budget {budget} calls ({used} of {rl.per_day} daily calls already used): "
          f"top {n_movers} movers first, then longest-unfetched")
    if store.allowlist.entries is None:
        print("  WARNING: data/sources_allow.csv is missing — no source filtering, lane left null")

    first_run_floor = now_utc() - timedelta(days=config.news.first_run_lookback_days)
    domains = store.allowlist.kept_sources() if store.allowlist.enforce else []
    calls = failures = 0
    totals = {"primary": 0, "mention": 0}

    for i, batch in enumerate(batches, 1):
        if calls >= budget:
            skipped = sum(len(b) for b in batches[i - 1:])
            print(f"  budget reached — {skipped} symbols wait for a later night")
            break
        joined = ",".join(batch)
        endpoint = ENDPOINT_PREFIX + joined
        since = last_ok_fetch(conn, SOURCE, endpoint) or first_run_floor
        params = {
            "symbols": joined,
            "filter_entities": "true",
            "language": "en",
            "published_after": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
            "limit": rl.page_limit,
            "api_token": secrets.marketaux_token,
        }
        if domains:
            params["domains"] = ",".join(domains)

        calls += 1
        try:
            resp = httpx.get(URL, params=params, timeout=TIMEOUT_SECS)
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            failures += 1
            print(f"  [{i}/{len(batches)}] {joined}: FAILED ({type(exc).__name__})")  # never print the URL: it holds the token
            continue
        if resp.status_code != 200 or "data" not in payload:
            failures += 1
            store_raw(conn, run_id, SOURCE, f"{endpoint} [HTTP {resp.status_code}]", json.dumps(payload))
            print(f"  [{i}/{len(batches)}] {joined}: FAILED (HTTP {resp.status_code})")
            if resp.status_code in QUOTA_STATUSES:
                print("  usage limit reached — stopping")
                break
            continue

        store_raw(conn, run_id, SOURCE, endpoint, json.dumps(strip_highlight_text(payload)))
        counts = store_payload(payload, store, config, universe)
        conn.commit()
        for k in totals:
            totals[k] += counts[k]
        meta = payload.get("meta") or {}
        print(f"  [{i}/{len(batches)}] {joined}: {meta.get('returned')} of {meta.get('found')} found"
              f" → {counts['primary']} primary, {counts['mention']} mention")

    s = store.stats
    print(f"  this run: {s.inserted} new articles, {s.duplicates} duplicates folded, "
          f"{s.not_allowed} from sources not on the allowlist, {s.replaced_sector} sector copies replaced")
    print(f"  this run's ticker associations: {totals['primary']} primary, {totals['mention']} mention")
    return calls, failures

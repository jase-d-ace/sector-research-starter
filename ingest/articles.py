"""Article storage shared by every news source — DATA_SOURCES.md §7.

One place owns the three rules that apply to all news:

* the source allowlist (`data/sources_allow.csv`), which also assigns the lane;
* dedupe — the provider's own `similar` clustering first, then a normalized
  title match within `news.dedupe_title_window_hours`;
* the primary/mention rule for ticker-attributed articles.

Ticker attribution only ever comes from a source that supplies it (Marketaux).
A sector-feed article never gets an `article_tickers` row; "has no ticker rows"
is what marks an article as sector-origin. If Marketaux later returns the same
story, its version replaces the sector row rather than tagging it.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from shared.config import AppConfig, NewsConfig

ALLOWLIST_PATH = Path("data/sources_allow.csv")
LANES = ("reporting", "opinion")
KEEP, DROP = "keep", "drop"
TITLE, MAIN_TEXT = "title", "main_text"

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_title(title: str | None) -> str:
    return _NON_ALNUM.sub(" ", (title or "").lower()).strip()


def normalize_source(source: str | None) -> str:
    s = (source or "").strip().lower()
    s = re.sub(r"^https?://", "", s).split("/")[0]
    return s.removeprefix("www.")


def to_local_iso(dt: datetime, tz_name: str) -> str:
    """Timezone-aware datetime → ISO string in the configured zone (ET)."""
    return dt.astimezone(ZoneInfo(tz_name)).replace(microsecond=0).isoformat()


def is_primary(highlighted_in: str | None, match_score: float | None, news: NewsConfig) -> bool:
    """§7.2 rule 2. A title hit is primary; a body hit needs match_score at or above the floor."""
    if highlighted_in is None:
        return False
    if highlighted_in == TITLE and news.primary_requires_title:
        return True
    return match_score is not None and match_score >= news.match_score_floor


# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Allowlist:
    """source → (keep, lane). `entries is None` means the file does not exist yet."""

    entries: dict[str, tuple[bool, str | None]] | None
    enforce: bool

    def decide(self, source: str) -> tuple[bool, str | None]:
        """(accepted, lane). Unlisted sources are dropped only when enforcing."""
        if self.entries is None:
            return True, None
        entry = self.entries.get(source)
        if entry is None:
            return (not self.enforce), None
        keep, lane = entry
        return keep, (lane if keep else None)

    def kept_sources(self) -> list[str]:
        return sorted(s for s, (keep, _) in (self.entries or {}).items() if keep)


def load_allowlist(news: NewsConfig, path: Path = ALLOWLIST_PATH) -> Allowlist:
    if not path.exists():
        return Allowlist(None, news.enforce_source_allowlist)
    entries: dict[str, tuple[bool, str | None]] = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            source = normalize_source(row["source"])
            decision = row["keep"].strip().lower()
            lane = row.get("lane", "").strip().lower() or None
            if decision not in (KEEP, DROP):
                raise ValueError(f"{path}: {source}: keep must be '{KEEP}' or '{DROP}', got {decision!r}")
            if decision == KEEP and lane not in LANES:
                raise ValueError(f"{path}: {source}: a kept source needs lane {LANES}, got {lane!r}")
            entries[source] = (decision == KEEP, lane)
    return Allowlist(entries, news.enforce_source_allowlist)


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Article:
    uuid: str
    title: str
    url: str
    source: str               # normalized domain
    published_at: datetime    # timezone-aware
    description: str | None = None
    snippet: str | None = None


@dataclass(slots=True)
class StoreStats:
    inserted: int = 0
    duplicates: int = 0
    not_allowed: int = 0
    replaced_sector: int = 0


class ArticleStore:
    def __init__(self, conn: sqlite3.Connection, config: AppConfig, allowlist: Allowlist | None = None):
        self.conn = conn
        self.tz = config.schedule.timezone
        self.window = timedelta(hours=config.news.dedupe_title_window_hours)
        self.allowlist = allowlist or load_allowlist(config.news)
        self.stats = StoreStats()
        self._attributed = {r[0] for r in conn.execute("SELECT DISTINCT uuid FROM article_tickers")}
        self._known: set[str] = set()
        self._by_title: dict[str, list[tuple[datetime, str]]] = {}
        for r in conn.execute("SELECT uuid, title, published_at FROM articles"):
            self._index(r["uuid"], r["title"], datetime.fromisoformat(r["published_at"]))

    def _index(self, uuid: str, title: str | None, published: datetime) -> None:
        self._known.add(uuid)
        key = normalize_title(title)
        if key:
            self._by_title.setdefault(key, []).append((published, uuid))

    def _title_match(self, art: Article) -> str | None:
        for published, uuid in self._by_title.get(normalize_title(art.title), []):
            if abs(published - art.published_at) <= self.window:
                return uuid
        return None

    def _delete(self, uuid: str) -> None:
        self.conn.execute("DELETE FROM articles WHERE uuid = ?", (uuid,))
        self._known.discard(uuid)
        for entries in self._by_title.values():
            entries[:] = [e for e in entries if e[1] != uuid]

    def add(self, art: Article, similar: tuple[str, ...] = (), attributed: bool = False) -> str | None:
        """Store an article unless it is a duplicate or its source is not allowed.

        Returns the uuid that now represents the story (the existing one for a
        duplicate), or None when the source was rejected. `attributed` says the
        caller will attach ticker rows to the returned uuid.
        """
        accepted, lane = self.allowlist.decide(art.source)
        if not accepted:
            self.stats.not_allowed += 1
            return None
        if art.uuid in self._known:
            return art.uuid
        for other in similar:
            if other in self._known:
                self.stats.duplicates += 1
                return other
        twin = self._title_match(art)
        if twin is not None:
            if attributed and twin not in self._attributed:
                self._delete(twin)          # sector copy gives way to the ticker-tagged one
                self.stats.replaced_sector += 1
            else:
                self.stats.duplicates += 1
                return twin
        self.conn.execute(
            "INSERT INTO articles (uuid, title, description, snippet, url, source, published_at, lane) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (art.uuid, art.title, art.description, art.snippet, art.url, art.source,
             to_local_iso(art.published_at, self.tz), lane),
        )
        self._index(art.uuid, art.title, art.published_at)
        if attributed:
            self._attributed.add(art.uuid)
        self.stats.inserted += 1
        return art.uuid

    def attach(self, uuid: str, symbol: str, match_score: float | None, highlighted_in: str | None,
               sentiment_score: float | None, primary: bool) -> None:
        """Ticker association. A repeat sighting never downgrades a primary to a mention."""
        self._attributed.add(uuid)
        self.conn.execute(
            "INSERT INTO article_tickers (uuid, symbol, match_score, highlighted_in, sentiment_score, is_primary) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(uuid, symbol) DO UPDATE SET "
            "  match_score = excluded.match_score, highlighted_in = excluded.highlighted_in, "
            "  sentiment_score = excluded.sentiment_score, is_primary = excluded.is_primary "
            "WHERE excluded.is_primary >= article_tickers.is_primary",
            (uuid, symbol, match_score, highlighted_in, sentiment_score, int(primary)),
        )


# ---------------------------------------------------------------------------
# Re-apply tunable rules to stored rows (no network)
# ---------------------------------------------------------------------------

def reapply_rules(conn: sqlite3.Connection, config: AppConfig) -> None:
    """Bring stored articles in line with the current allowlist and match_score floor.

    Run after editing `data/sources_allow.csv` or `news.match_score_floor`.
    """
    allow = load_allowlist(config.news)
    removed = relaned = 0
    for r in conn.execute("SELECT uuid, source, lane FROM articles").fetchall():
        accepted, lane = allow.decide(r["source"])
        if not accepted:
            conn.execute("DELETE FROM article_tickers WHERE uuid = ?", (r["uuid"],))
            conn.execute("DELETE FROM articles WHERE uuid = ?", (r["uuid"],))
            removed += 1
        elif lane != r["lane"]:
            conn.execute("UPDATE articles SET lane = ? WHERE uuid = ?", (lane, r["uuid"]))
            relaned += 1
    flipped = 0
    for r in conn.execute(
        "SELECT uuid, symbol, match_score, highlighted_in, is_primary FROM article_tickers"
    ).fetchall():
        primary = int(is_primary(r["highlighted_in"], r["match_score"], config.news))
        if primary != r["is_primary"]:
            conn.execute(
                "UPDATE article_tickers SET is_primary = ? WHERE uuid = ? AND symbol = ?",
                (primary, r["uuid"], r["symbol"]),
            )
            flipped += 1
    if not config.news.store_mentions:
        conn.execute("DELETE FROM article_tickers WHERE is_primary = 0")
    conn.commit()
    state = "missing — nothing filtered" if allow.entries is None else f"{len(allow.entries)} sources"
    print(f"  allowlist ({state}): removed {removed} articles, set lane on {relaned}; "
          f"primary/mention changed on {flipped} ticker rows")


def report_split(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(is_primary), 0), COUNT(DISTINCT symbol) FROM article_tickers"
    ).fetchone()
    total, primary, symbols = row[0], row[1], row[2]
    articles = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    sector = conn.execute(
        "SELECT COUNT(*) FROM articles a WHERE NOT EXISTS "
        "(SELECT 1 FROM article_tickers t WHERE t.uuid = a.uuid)"
    ).fetchone()[0]
    print(f"  stored: {articles} articles ({articles - sector} ticker-attributed, {sector} sector)")
    print(f"  ticker associations: {total} across {symbols} symbols — "
          f"{primary} primary, {total - primary} mention")

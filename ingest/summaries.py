"""AI summaries of stored articles — DATA_SOURCES.md §8. Nightly only, never on request.

The model sees exactly what is stored: headline, description and snippet. No
article body is fetched, so every row is labelled `summary_basis =
"headline_excerpt"`. Sector-feed articles carry a headline only.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Literal

import anthropic
from pydantic import BaseModel

from shared.config import AppConfig, Secrets

SOURCE = "anthropic"
Tag = Literal["earnings", "guidance", "analyst_action", "m_and_a", "legal", "other"]

SYSTEM_PROMPT = """\
You write short factual summaries of news items for a personal research dashboard. \
You are given only a headline and, sometimes, a short excerpt — never the full article.

Summarize only what the supplied text states, in one or two sentences. Every figure, \
name and attribution in your summary must appear in the supplied text; do not add \
context from your own knowledge, and do not infer, predict or evaluate. Do not give \
a sentiment judgement or say whether the news is good or bad for anyone.

Excerpts are usually cut off mid-sentence, ending in "...". Never complete a \
truncated sentence and never guess what a cut-off figure refers to: leave out any \
fact whose sentence is incomplete. Do not comment on the excerpt being cut off; just \
report what the complete sentences state.

If the text is too vague to say what happened (a teaser, a question headline, a list \
of unrelated items), say so explicitly, for example: "The headline and excerpt are \
too vague to summarize: they do not say what was announced."

Also tag the item with every type that applies:
- earnings: reported financial results
- guidance: a company's forward outlook or forecast
- analyst_action: a rating, price-target or coverage change by an analyst
- m_and_a: mergers, acquisitions, divestitures, stake purchases
- legal: lawsuits, regulatory or government action, investigations
- other: none of the above (use alone)"""


class Summary(BaseModel):
    summary: str
    tags: list[Tag]


def _prompt(row: sqlite3.Row) -> str:
    parts = [f"Headline: {row['title']}", f"Source: {row['source']}"]
    if row["description"]:
        parts.append(f"Description: {row['description']}")
    if row["snippet"]:
        parts.append(f"Excerpt: {row['snippet']}")
    return "\n".join(parts)


def pending(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Unsummarized articles: primaries first, then sector articles, then mention-only; newest first."""
    return conn.execute(
        "SELECT a.uuid, a.title, a.source, a.description, a.snippet, "
        "  CASE WHEN MAX(t.is_primary) = 1 THEN 0 WHEN COUNT(t.uuid) = 0 THEN 1 ELSE 2 END AS rank "
        "FROM articles a LEFT JOIN article_tickers t ON t.uuid = a.uuid "
        "WHERE a.ai_summary IS NULL AND a.title IS NOT NULL AND a.title != '' "
        "GROUP BY a.uuid ORDER BY rank, a.published_at DESC LIMIT ?",
        (limit,),
    ).fetchall()


def summarize_articles(conn: sqlite3.Connection, config: AppConfig, secrets: Secrets) -> tuple[int, int]:
    """Summarize and tag up to `max_articles_per_run` articles. Returns (calls, failures)."""
    cfg = config.summaries
    if not cfg.enabled:
        print("  summaries disabled in config")
        return 0, 0
    if not cfg.model:
        raise ValueError("summaries.model is not set in config.toml")
    rows = pending(conn, cfg.max_articles_per_run)
    waiting = conn.execute("SELECT COUNT(*) FROM articles WHERE ai_summary IS NULL").fetchone()[0]
    print(f"  {waiting} articles without a summary; doing {len(rows)} "
          f"(ceiling {cfg.max_articles_per_run}) with {cfg.model}")
    client = anthropic.Anthropic(api_key=secrets.anthropic_api_key)
    calls = failures = tokens_in = tokens_out = 0

    for i, row in enumerate(rows, 1):
        calls += 1
        try:
            resp = client.messages.parse(
                model=cfg.model,
                max_tokens=cfg.max_output_tokens,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": _prompt(row)}],
                output_config={"effort": "low"},
                output_format=Summary,
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError) as exc:
            failures += 1
            print(f"  stopping — every call would fail: {type(exc).__name__}: {exc.message}")
            break
        except anthropic.APIStatusError as exc:
            failures += 1
            print(f"  [{i}/{len(rows)}] FAILED (HTTP {exc.status_code}): {row['title'][:60]}")
            continue
        except anthropic.APIConnectionError:
            failures += 1
            print(f"  [{i}/{len(rows)}] FAILED (network): {row['title'][:60]}")
            continue

        tokens_in += resp.usage.input_tokens
        tokens_out += resp.usage.output_tokens
        result = resp.parsed_output
        if resp.stop_reason != "end_turn" or result is None or not result.summary.strip():
            failures += 1                      # refusal or truncation: leave the summary null
            print(f"  [{i}/{len(rows)}] no summary (stop_reason={resp.stop_reason}): {row['title'][:60]}")
            continue
        tags = list(dict.fromkeys(result.tags)) or ["other"]
        if len(tags) > 1 and "other" in tags:
            tags.remove("other")
        conn.execute(
            "UPDATE articles SET ai_summary = ?, summary_basis = ?, tags = ? WHERE uuid = ?",
            (result.summary.strip(), cfg.basis, json.dumps(tags), row["uuid"]),
        )
        conn.commit()
        if i % 20 == 0 or i == len(rows):
            print(f"  [{i}/{len(rows)}] summarized", flush=True)

    print(f"  tokens: {tokens_in:,} in, {tokens_out:,} out")
    return calls, failures

"""Return calculations: 5-day, MoM, YoY, relative to benchmark, movers.

Verified 2026-12-05 against Yahoo Finance for AAPL (dividend-paying):
  5-day (Nov 27 → Dec 4, 2026): -3.53% — matches Yahoo 5D exactly
  YoY (Nov 2025 → Nov 2026 month-end): +27.40% — arithmetic verified (354.00 / 277.87)
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime

from shared.config import AppConfig


def compute_returns(conn: sqlite3.Connection, config: AppConfig) -> dict[str, dict]:
    """Compute all return windows for every ticker. Returns {symbol: {window: value}}."""
    benchmark = config.universe.benchmark_symbol
    tickers = [
        r[0]
        for r in conn.execute(
            "SELECT symbol FROM tickers WHERE in_universe = 1 ORDER BY symbol"
        ).fetchall()
    ]

    results: dict[str, dict] = {}
    benchmark_returns: dict[str, float | None] = {}

    for symbol in tickers:
        prices = _get_prices(conn, symbol)
        if not prices:
            results[symbol] = {
                "weekly": None, "mom": None, "yoy": None,
                "rel_weekly": None, "rel_mom": None, "rel_yoy": None,
            }
            continue

        weekly = _weekly_return(prices, config.windows.weekly_trading_days)
        mom = _mom_return(prices)
        yoy = _yoy_return(prices)

        results[symbol] = {
            "weekly": weekly,
            "mom": mom,
            "yoy": yoy,
        }

        if symbol == benchmark:
            benchmark_returns = {"weekly": weekly, "mom": mom, "yoy": yoy}

    for symbol, r in results.items():
        for window in ("weekly", "mom", "yoy"):
            stock_ret = r.get(window)
            bench_ret = benchmark_returns.get(window)
            if stock_ret is not None and bench_ret is not None:
                r[f"rel_{window}"] = stock_ret - bench_ret
            else:
                r[f"rel_{window}"] = None

    return results


def rank_movers(
    conn: sqlite3.Connection,
    config: AppConfig,
    returns: dict[str, dict],
) -> list[dict]:
    """Rank universe by weekly return, filtered by min_avg_volume. Returns sorted list."""
    min_vol = config.universe.min_avg_volume
    lookback = config.universe.volume_lookback_days

    ranked = []
    for symbol, r in returns.items():
        if r["weekly"] is None:
            continue

        avg_vol = _avg_volume(conn, symbol, lookback)
        if avg_vol is None or avg_vol < min_vol:
            continue

        ranked.append({
            "symbol": symbol,
            "weekly": r["weekly"],
            "rel_weekly": r["rel_weekly"],
            "avg_volume": avg_vol,
        })

    ranked.sort(key=lambda x: x["weekly"], reverse=True)
    return ranked


def select_movers(ranked: list[dict], config: AppConfig) -> dict[str, list[dict]]:
    """The movers the main page shows: best, worst, and "other" (next largest moves either way).

    `ranked` is `rank_movers` output (volume-filtered, sorted by weekly return,
    best first). The benchmark is never a mover. The Marketaux fetch calls
    this too, so every mover on the page has had its news checked.
    """
    u = config.universe
    rows = [r for r in ranked if r["symbol"] != u.benchmark_symbol]
    best = rows[: u.movers_best_n]
    taken = {r["symbol"] for r in best}
    worst = [r for r in reversed(rows) if r["symbol"] not in taken][: u.movers_worst_n]
    taken |= {r["symbol"] for r in worst}
    other = sorted((r for r in rows if r["symbol"] not in taken),
                   key=lambda r: -abs(r["weekly"]))[: u.movers_other_n]
    return {"top": best, "bottom": worst, "other": other}


def _get_prices(conn: sqlite3.Connection, symbol: str) -> list[tuple[str, float]]:
    """Return (date, adj_close) sorted ascending."""
    rows = conn.execute(
        "SELECT date, adj_close FROM prices WHERE symbol = ? AND adj_close IS NOT NULL "
        "ORDER BY date ASC",
        (symbol,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _weekly_return(prices: list[tuple[str, float]], trading_days: int) -> float | None:
    if len(prices) < trading_days + 1:
        return None
    latest = prices[-1][1]
    earlier = prices[-(trading_days + 1)][1]
    if earlier == 0:
        return None
    return (latest - earlier) / earlier


def _mom_return(prices: list[tuple[str, float]]) -> float | None:
    """Latest month-end close vs prior month-end close."""
    month_ends = _month_end_prices(prices)
    if len(month_ends) < 2:
        return None
    latest_me = month_ends[-1][1]
    prior_me = month_ends[-2][1]
    if prior_me == 0:
        return None
    return (latest_me - prior_me) / prior_me


def _yoy_return(prices: list[tuple[str, float]]) -> float | None:
    """Latest month-end close vs same month one year ago."""
    month_ends = _month_end_prices(prices)
    if len(month_ends) < 2:
        return None

    latest_date, latest_price = month_ends[-1]
    latest_dt = datetime.strptime(latest_date, "%Y-%m-%d").date()
    target_year = latest_dt.year - 1
    target_month = latest_dt.month

    for d, p in month_ends:
        dt = datetime.strptime(d, "%Y-%m-%d").date()
        if dt.year == target_year and dt.month == target_month:
            if p == 0:
                return None
            return (latest_price - p) / p

    return None


def _month_end_prices(prices: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Extract the last trading day of each completed calendar month from the price series."""
    if not prices:
        return []

    latest_date = datetime.strptime(prices[-1][0], "%Y-%m-%d").date()
    current_month = (latest_date.year, latest_date.month)

    by_month: dict[tuple[int, int], tuple[str, float]] = {}
    for d, p in prices:
        dt = datetime.strptime(d, "%Y-%m-%d").date()
        key = (dt.year, dt.month)
        if key == current_month:
            continue
        by_month[key] = (d, p)

    return [by_month[k] for k in sorted(by_month)]


def _avg_volume(conn: sqlite3.Connection, symbol: str, lookback: int) -> float | None:
    row = conn.execute(
        "SELECT AVG(volume) FROM ("
        "  SELECT volume FROM prices WHERE symbol = ? AND volume IS NOT NULL "
        "  ORDER BY date DESC LIMIT ?"
        ")",
        (symbol, lookback),
    ).fetchone()
    return row[0] if row and row[0] is not None else None

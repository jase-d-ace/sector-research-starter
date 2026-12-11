"""Print one ticker's stored data in a readable view: returns, fundamentals, red flags.

Reads SQLite only — no network. A development aid for hand-checking numbers
(e.g. Task 2.4: compare against the latest 10-K), not part of the nightly job.

    just inspect NVDA
    just inspect AAPL --quarters 8
"""

from __future__ import annotations

import argparse
import sqlite3
import sys

from ingest.fundamentals import QUARTERLY_METRICS
from ingest.returns import compute_returns
from shared.checks import AUTOMATED_CHECKS, MANUAL_CHECKS
from shared.config import get_config
from shared.db import get_connection

DASH = "—"
SECTIONS = {
    "Income statement (quarter)": [
        "revenue", "cost_of_revenue", "operating_income", "net_income", "pretax_income",
        "income_tax_expense", "interest_expense", "depreciation_amortization", "sbc",
        "diluted_shares",
    ],
    "Cash flow (quarter)": ["operating_cash_flow", "capex", "fcf", "buybacks"],
    "Balance sheet (quarter end)": [
        "cash", "short_term_investments", "total_debt", "operating_lease_liabilities",
        "total_equity", "goodwill", "accounts_receivable", "inventory",
    ],
    "Ratios": [
        "revenue_growth_yoy", "gross_margin", "operating_margin", "sbc_pct_revenue",
        "share_count_change_yoy",
    ],
    "Trailing 4 quarters": [
        "fcf_conversion", "ebitda", "net_debt", "net_debt_to_ebitda", "interest_coverage", "roic",
    ],
}
TREND_METRICS = ["revenue", "revenue_growth_yoy", "gross_margin", "operating_margin", "fcf", "roic"]


def fmt(value: float | None, unit: str) -> str:
    if value is None:
        return DASH
    if unit == "percent":
        return f"{value * 100:.1f}%"
    if unit == "ratio":
        return f"{value:.2f}"
    if unit == "turns":
        return f"{value:.1f}x"
    if unit == "shares":
        return f"{value / 1e6:,.0f}M sh"
    sign = "-" if value < 0 else ""
    a = abs(value)
    return f"{sign}${a / 1e9:,.2f}B" if a >= 1e9 else f"{sign}${a / 1e6:,.1f}M"


def fmt_return(value: float | None) -> str:
    return DASH if value is None else f"{value * 100:+.2f}%"


def heading(text: str) -> None:
    print(f"\n{text}\n{'-' * len(text)}")


def show_returns(conn: sqlite3.Connection, symbol: str) -> None:
    config = get_config()
    last = conn.execute(
        "SELECT date, close, adj_close FROM prices WHERE symbol = ? ORDER BY date DESC LIMIT 1",
        (symbol,),
    ).fetchone()
    heading("Price and returns")
    if last is None:
        print(f"  no prices stored {DASH}")
        return
    r = compute_returns(conn, config)[symbol]
    print(f"  last close   {last['close']:,.2f} on {last['date']} (adj {last['adj_close']:,.2f})")
    bench = config.universe.benchmark_symbol
    print(f"  {'window':<8}{'return':>10}{'vs ' + bench:>12}")
    for label, key in (("5-day", "weekly"), ("MoM", "mom"), ("YoY", "yoy")):
        print(f"  {label:<8}{fmt_return(r[key]):>10}{fmt_return(r['rel_' + key]):>12}")


def show_fundamentals(conn: sqlite3.Connection, symbol: str, quarters: int) -> None:
    rows = conn.execute(
        "SELECT period_end, fiscal_period, metric, value, unit, restated, note "
        "FROM fundamentals WHERE symbol = ?",
        (symbol,),
    ).fetchall()
    quarterly = [r for r in rows if " Q" in r["fiscal_period"]]
    if not quarterly:
        heading("Fundamentals")
        print(f"  no fundamentals stored {DASH} (no us-gaap facts, or not yet computed)")
        return

    with_revenue = {r["period_end"] for r in quarterly if r["metric"] == "revenue" and r["value"] is not None}
    latest_end = max(with_revenue or {r["period_end"] for r in quarterly})
    latest = {r["metric"]: r for r in quarterly if r["period_end"] == latest_end}
    label = next(iter(latest.values()))["fiscal_period"]

    heading(f"Fundamentals — latest quarter {label} (period end {latest_end})")
    print("  * = restated in EDGAR; notes explain nulls and assumptions")
    for section, metrics in SECTIONS.items():
        print(f"\n  {section}")
        for m in metrics:
            r = latest.get(m)
            value = fmt(r["value"], r["unit"]) if r else DASH
            mark = "*" if r and r["restated"] else " "
            note = f"   ({r['note']})" if r and r["note"] else ""
            print(f"    {m:<28}{value:>14}{mark}{note}")

    annual = [r for r in rows if " Q" not in r["fiscal_period"]]
    if annual:
        fy_end = max(r["period_end"] for r in annual)
        fy = {r["metric"]: r for r in annual if r["period_end"] == fy_end}
        fy_label = next(iter(fy.values()))["fiscal_period"]
        heading(f"Latest fiscal year {fy_label} (ended {fy_end}) — compare against the 10-K")
        for m, r in fy.items():
            print(f"    {m:<28}{fmt(r['value'], r['unit']):>14}{'*' if r['restated'] else ''}")

    ends = sorted({r["period_end"] for r in quarterly if r["period_end"] <= latest_end})[-quarters:]
    by_key = {(r["period_end"], r["metric"]): r for r in quarterly}
    heading(f"Trend — last {len(ends)} quarters (period end is authoritative)")
    labels = [by_key[(e, "revenue")]["fiscal_period"] if (e, "revenue") in by_key else e for e in ends]
    print(f"    {'':<20}" + "".join(f"{x:>13}" for x in labels))
    print(f"    {'':<20}" + "".join(f"{e:>13}" for e in ends))
    for m in TREND_METRICS:
        cells = [
            fmt(by_key[(e, m)]["value"], QUARTERLY_METRICS[m]) if (e, m) in by_key else DASH
            for e in ends
        ]
        print(f"    {m:<20}" + "".join(f"{c:>13}" for c in cells))


def show_flags(conn: sqlite3.Connection, symbol: str) -> None:
    run = conn.execute(
        "SELECT run_id FROM flag_results WHERE symbol = ? ORDER BY run_id DESC LIMIT 1", (symbol,)
    ).fetchone()
    heading("Red flags (automated)" + (f" — run {run['run_id']}" if run else ""))
    if run is None:
        print(f"  no flag results stored {DASH}")
    else:
        results = {
            r["check_id"]: r
            for r in conn.execute(
                "SELECT check_id, tripped, as_of_period, detail FROM flag_results "
                "WHERE run_id = ? AND symbol = ?",
                (run["run_id"], symbol),
            )
        }
        state = {1: "TRIPPED", 0: "pass", None: "n/a"}
        for check_id in AUTOMATED_CHECKS:
            r = results.get(check_id)
            status = state[r["tripped"]] if r else "n/a"
            print(f"  {status:<8} {check_id:<32} {r['detail'] if r else ''}")

    heading("Manual checks (not evaluated — go look)")
    for c in MANUAL_CHECKS:
        print(f"  [ ] {c.label}  — {c.reason_not_automated}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("symbol")
    parser.add_argument("--quarters", type=int, default=5, help="quarters in the trend table")
    args = parser.parse_args()
    symbol = args.symbol.upper()

    conn = get_connection()
    t = conn.execute(
        "SELECT symbol, name, cik, in_universe FROM tickers WHERE symbol = ?", (symbol,)
    ).fetchone()
    if t is None:
        sys.exit(f"{symbol}: not in the tickers table")

    title = f"{t['symbol']} — {t['name']}  (CIK {t['cik'] or DASH})"
    print(f"{title}\n{'=' * len(title)}")
    if not t["in_universe"]:
        print("  note: not currently in the universe")

    show_returns(conn, symbol)
    show_fundamentals(conn, symbol, args.quarters)
    show_flags(conn, symbol)


if __name__ == "__main__":
    main()

"""Automated red-flag checks — DATA_SOURCES.md §6.1. All thresholds from [thresholds].

Every check is three-valued: True (tripped), False (ran and passed), None
(inputs unavailable). None is never collapsed to False. A compound check is
False as soon as one leg is known False, True only when every leg is known
True, and None otherwise.

Interpretations the document leaves open:

* "ROIC declining across N quarters" = trailing-4Q ROIC at the latest quarter-end
  is below its value N quarters earlier (N = goodwill_roic_decline_qtrs). The
  detail string shows the whole sequence so a single bad endpoint is visible.
* `ocf_below_net_income` — a quarter whose net income is at or below
  `net_income_floor` has no meaningful OCF ÷ NI ratio and counts as unknown.
* `governance_events` is evaluated from the `filings` table (ingest/filings.py)
  and passed in. It is None for a ticker whose filings were never ingested. It
  does not depend on fundamentals, so it is reported even when every other
  check is None for lack of them.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ingest.edgar import QUARTERS_PER_YEAR, Val
from ingest.fundamentals import Company, _growth
from shared.checks import AUTOMATED_CHECKS
from shared.config import FundamentalsConfig, ThresholdsConfig

PERCENT = 100.0  # decimal → percentage points; unit conversion, not a threshold


@dataclass(frozen=True, slots=True)
class FlagResult:
    check_id: str
    tripped: bool | None
    as_of_period: str | None
    detail: str


def _all(*legs: bool | None) -> bool | None:
    if any(leg is False for leg in legs):
        return False
    if all(leg is True for leg in legs):
        return True
    return None


def _pct(v: Val | float | None) -> str:
    if v is None:
        return "n/a"
    x = v.value if isinstance(v, Val) else v
    return f"{x * PERCENT:+.1f}%"


def _outrunning(co: Company, n: int, balance_metric: str, threshold_pp: float, quarters: int,
                noun: str) -> tuple[bool | None, str]:
    """Balance-sheet item YoY growth minus revenue YoY growth > threshold, N quarters running."""
    legs: list[bool | None] = []
    gaps: list[str] = []
    for k in range(quarters):
        m = n - k
        item = _growth(co.get(balance_metric, m), co.get(balance_metric, m - QUARTERS_PER_YEAR))
        rev = co.get("revenue_growth_yoy", m)
        if item is None or rev is None:
            legs.append(None)
            gaps.append("n/a")
        else:
            gap_pp = (item.value - rev.value) * PERCENT
            legs.append(gap_pp > threshold_pp)
            gaps.append(f"{gap_pp:+.1f}pp")
    return _all(*legs), f"{noun} growth minus revenue growth, latest first: {', '.join(gaps)}"


GOVERNANCE = "governance_events"
GOVERNANCE_NOT_SUPPLIED: tuple[bool | None, str] = (None, "filings not ingested for this ticker")


def evaluate_checks(
    co: Company, th: ThresholdsConfig, cfg: FundamentalsConfig,
    governance: tuple[bool | None, str] = GOVERNANCE_NOT_SUPPLIED,
) -> list[FlagResult]:
    latest = co.latest
    if latest is None:
        return [
            FlagResult(c, *((governance[0], None, governance[1]) if c == GOVERNANCE
                            else (None, None, "no fundamentals available")))
            for c in AUTOMATED_CHECKS
        ]
    n, period = latest.n, latest.fiscal_period
    year_ago = n - QUARTERS_PER_YEAR
    out: list[FlagResult] = []

    def add(check_id: str, tripped: bool | None, detail: str) -> None:
        out.append(FlagResult(check_id, tripped, period, detail))

    add("receivables_outrunning_revenue", *_outrunning(
        co, n, "accounts_receivable", th.receivables_vs_revenue_pp,
        th.receivables_consecutive_qtrs, "receivables"))
    add("inventory_outrunning_revenue", *_outrunning(
        co, n, "inventory", th.inventory_vs_revenue_pp,
        th.inventory_consecutive_qtrs, "inventory"))

    # OCF ÷ NI below the ratio in at least K of the last 4 quarters.
    below = unknown = 0
    for k in range(QUARTERS_PER_YEAR):
        ocf, ni = co.get("operating_cash_flow", n - k), co.get("net_income", n - k)
        if ocf is None or ni is None or ni.value <= cfg.net_income_floor:
            unknown += 1
        elif ocf.value / ni.value < th.ocf_to_ni_ratio:
            below += 1
    need = th.ocf_to_ni_quarters_of_four
    ocf_tripped = True if below >= need else (False if below + unknown < need else None)
    add("ocf_below_net_income", ocf_tripped,
        f"OCF/NI below {th.ocf_to_ni_ratio} in {below} of last {QUARTERS_PER_YEAR} quarters"
        + (f" ({unknown} not evaluable)" if unknown else ""))

    sbc = co.get("sbc_pct_revenue", n)
    shares = co.get("share_count_change_yoy", n)
    add("dilutive_stock_comp",
        _all(None if sbc is None else sbc.value * PERCENT > th.sbc_to_revenue_pct,
             None if shares is None else shares.value > 0),
        f"SBC {_pct(sbc).lstrip('+')} of revenue; diluted shares {_pct(shares)} YoY")

    goodwill = _growth(co.get("goodwill", n), co.get("goodwill", year_ago))
    roics = [co.get("roic", n - k) for k in range(th.goodwill_roic_decline_qtrs + 1)]
    roic_now, roic_then = roics[0], roics[-1]
    declining = (
        None if roic_now is None or roic_then is None else roic_now.value < roic_then.value
    )
    add("goodwill_without_returns",
        _all(None if goodwill is None else goodwill.value * PERCENT > th.goodwill_growth_pct,
             declining),
        f"goodwill {_pct(goodwill)} YoY; ROIC latest first: "
        + ", ".join(_pct(r).lstrip("+") for r in roics))

    buybacks, fcf = co.ttm("buybacks", n), co.ttm("fcf", n)
    debt_now, debt_then = co.get("total_debt", n), co.get("total_debt", year_ago)
    add("debt_funded_buybacks",
        _all(None if buybacks is None or fcf is None else buybacks.value > fcf.value,
             None if debt_now is None or debt_then is None else debt_now.value > debt_then.value),
        "trailing-4Q buybacks "
        + ("n/a" if buybacks is None else f"{buybacks.value:,.0f}")
        + " vs FCF " + ("n/a" if fcf is None else f"{fcf.value:,.0f}")
        + "; total debt "
        + ("n/a" if debt_now is None or debt_then is None
           else ("up" if debt_now.value > debt_then.value else "not up")) + " YoY")

    add(GOVERNANCE, *governance)
    return out


def write_flag_results(
    conn: sqlite3.Connection, run_id: str, results: dict[str, list[FlagResult]]
) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO flag_results (run_id, symbol, check_id, tripped, as_of_period, detail) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (run_id, symbol, r.check_id, None if r.tripped is None else int(r.tripped),
             r.as_of_period, r.detail)
            for symbol, rs in results.items() for r in rs
        ],
    )
    conn.commit()


def report_trip_rates(results: dict[str, list[FlagResult]]) -> bool:
    """Print each check's trip rate. Returns False if any check trips on over half the universe."""
    total = len(results)
    ok = True
    print(f"\n  red-flag trip rates across {total} tickers:")
    for check_id in AUTOMATED_CHECKS:
        rs = [r for rows in results.values() for r in rows if r.check_id == check_id]
        tripped = [s for s, rows in results.items() for r in rows
                   if r.check_id == check_id and r.tripped is True]
        passed = sum(r.tripped is False for r in rs)
        unknown = sum(r.tripped is None for r in rs)
        print(f"    {check_id:<32} tripped {len(tripped):>3}  passed {passed:>3}  null {unknown:>3}"
              f"   {', '.join(tripped[:15])}{', …' if len(tripped) > 15 else ''}")
        if total and len(tripped) * 2 > total:
            ok = False
            print(f"    ^^^ STOP: {check_id} trips on more than half the universe — "
                  "the threshold is wrong, not the universe")
    return ok

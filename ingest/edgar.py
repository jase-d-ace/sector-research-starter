"""EDGAR companyfacts period selection — DATA_SOURCES.md §4.1 and §4.2.

Pure functions over an already-loaded companyfacts payload. No I/O, no network.

Rules implemented here:

* Facts are selected by DURATION (end − start), never by form type or by the
  `fp` field. `fy`/`fp` describe the filing a fact appeared in, not the fact.
* Restatements: facts are grouped by (start, end); the latest `filed` wins,
  tiebreak on `accn`; `restated` is set when 2+ distinct values existed.
* Q4 has no 10-Q. It is derived as FY − (Q1 + Q2 + Q3), only when all three
  quarters are known.
* Cash-flow-statement items are reported in 10-Qs as YEAR-TO-DATE values only
  (3, 6, 9 months), so Q2 and Q3 have no 3-month fact. They are de-cumulated
  the same way Q4 is: Q2 = YTD(6m) − Q1, Q3 = YTD(9m) − (Q1 + Q2). YTD facts
  are also recognised by duration.
* A quarter that cannot be established is None. Nothing here ever substitutes
  zero, and `trailing_sum` returns None if any quarter of the window is None.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable

from shared.config import FundamentalsConfig

QUARTERS_PER_YEAR = 4  # structural, not a tunable
ANNUAL_FP = "FY"        # EDGAR's fiscal-period code on facts from an annual report


@dataclass(frozen=True, slots=True)
class Val:
    """A number plus its provenance. Arithmetic helpers below propagate None."""

    value: float
    restated: bool = False
    accn: str | None = None


def vsum(*vals: Val | None) -> Val | None:
    if not vals or any(v is None for v in vals):
        return None
    return Val(
        sum(v.value for v in vals),  # type: ignore[union-attr]
        any(v.restated for v in vals),  # type: ignore[union-attr]
        vals[-1].accn,  # type: ignore[union-attr]
    )


def vsub(a: Val | None, b: Val | None) -> Val | None:
    if a is None or b is None:
        return None
    return Val(a.value - b.value, a.restated or b.restated, a.accn)


def vdiv(a: Val | None, b: Val | None) -> Val | None:
    """a / b; None if either side is missing or the denominator is zero."""
    if a is None or b is None or b.value == 0:
        return None
    return Val(a.value / b.value, a.restated or b.restated, a.accn)


# ---------------------------------------------------------------------------
# §4.2 — restatements
# ---------------------------------------------------------------------------

Period = tuple[date | None, date]  # (start, end); start is None for instants


def select_latest(raw_facts: Iterable[dict]) -> dict[Period, Val]:
    """Collapse raw facts to one value per (start, end). Latest `filed` wins."""
    groups: dict[tuple[str | None, str], list[dict]] = {}
    for f in raw_facts:
        if f.get("val") is None or "end" not in f:
            continue
        groups.setdefault((f.get("start"), f["end"]), []).append(f)

    out: dict[Period, Val] = {}
    for (start, end), facts in groups.items():
        best = max(facts, key=lambda f: (f.get("filed", ""), f.get("accn", "")))
        restated = len({f["val"] for f in facts}) > 1
        out[(date.fromisoformat(start) if start else None, date.fromisoformat(end))] = Val(
            float(best["val"]), restated, best.get("accn")
        )
    return out


def tag_periods(gaap: dict, tag: str, unit: str) -> dict[Period, Val]:
    facts = gaap.get(tag, {}).get("units", {}).get(unit)
    return select_latest(facts) if facts else {}


# ---------------------------------------------------------------------------
# Fiscal calendar — derived from the company's own annual facts
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class FiscalYear:
    label: int       # e.g. 2026 for "FY2026"
    start: date
    end: date
    complete: bool   # False for the in-progress year (end is projected)

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def _in(days: int, bounds: tuple[int, int]) -> bool:
    return bounds[0] <= days <= bounds[1]


def fiscal_calendar(
    gaap: dict, flow_tags: Iterable[str], unit: str, cfg: FundamentalsConfig
) -> list[FiscalYear]:
    """Fiscal years, oldest first, ending with a projected in-progress year.

    Built from annual-duration facts across the mapped flow tags, chained
    backwards: the year before (S, E) is the annual period ending at S − 1.
    Only the most recent year takes its label from EDGAR's `fy`; earlier
    labels are counted back from it, because `fy` on a comparative fact is
    the fiscal year of the later filing that repeated it.
    """
    tol = cfg.fiscal_calendar_tolerance_days
    support: Counter[tuple[date, date]] = Counter()
    fy_labels: dict[tuple[date, date], int] = {}

    for tag in flow_tags:
        seen: set[tuple[date, date]] = set()
        for f in gaap.get(tag, {}).get("units", {}).get(unit, []):
            # fp is used ONLY to locate fiscal-year boundaries: some filers
            # (AMZN) also report trailing-twelve-month columns in 10-Qs, which
            # have annual duration but are not fiscal years. Values are still
            # selected by duration everywhere else.
            if "start" not in f or f.get("val") is None or f.get("fp") != ANNUAL_FP:
                continue
            s, e = date.fromisoformat(f["start"]), date.fromisoformat(f["end"])
            if not _in((e - s).days, cfg.annual_duration_days):
                continue
            seen.add((s, e))
            if f.get("fy") is not None:
                fy_labels[(s, e)] = min(fy_labels.get((s, e), f["fy"]), f["fy"])
        support.update(seen)

    if not support:
        return []

    # Anchor on the latest annual period at least two tags agree on.
    agreed = [p for p, n in support.items() if n > 1] or list(support)
    anchor = max(agreed, key=lambda p: (p[1], support[p]))
    label = fy_labels.get(anchor, anchor[1].year)

    years = [FiscalYear(label, anchor[0], anchor[1], True)]
    while True:
        want_end = years[0].start - timedelta(days=1)
        prev = [p for p in support if abs((p[1] - want_end).days) <= tol]
        if not prev:
            break
        p = max(prev, key=lambda q: support[q])
        years.insert(0, FiscalYear(years[0].label - 1, p[0], p[1], True))

    last = years[-1]
    next_start = last.end + timedelta(days=1)
    years.append(
        FiscalYear(last.label + 1, next_start, next_start + (last.end - last.start), False)
    )
    return years


def quarter_index(fy: FiscalYear, end: date, cfg: FundamentalsConfig) -> int | None:
    """Which fiscal quarter (1–4) of `fy` a period ending on `end` closes."""
    qlen = fy.days / QUARTERS_PER_YEAR
    pos = ((end - fy.start).days + 1) / qlen
    idx = round(pos)
    if not 1 <= idx <= QUARTERS_PER_YEAR:
        return None
    if abs(pos - idx) * qlen > cfg.fiscal_calendar_tolerance_days:
        return None
    return idx


# ---------------------------------------------------------------------------
# §4.1 — quarterly and annual flow values
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Point:
    period_end: date
    val: Val
    derived: bool = False


QuarterKey = tuple[int, int]  # (fiscal-year label, quarter 1–4)


def flow_series(
    periods: dict[Period, Val],
    calendar: list[FiscalYear],
    cfg: FundamentalsConfig,
    additive: bool = True,
) -> tuple[dict[QuarterKey, Point], dict[int, Point]]:
    """Quarterly and annual values for one tag.

    `additive=False` is for weighted-average share counts, which cannot be
    de-cumulated: only directly reported 3-month facts are used, and Q4 stays
    None.
    """
    tol = cfg.fiscal_calendar_tolerance_days
    ytd_bounds = {
        1: cfg.quarter_duration_days,
        2: cfg.half_year_duration_days,
        3: cfg.nine_month_duration_days,
        4: cfg.annual_duration_days,
    }
    quarters: dict[QuarterKey, Point] = {}
    annual: dict[int, Point] = {}

    flows = [(s, e, v) for (s, e), v in periods.items() if s is not None]

    for fy in calendar:
        direct: dict[int, Point] = {}   # reported 3-month facts
        ytd: dict[int, Point] = {}      # facts starting at the fiscal-year start
        qlen = fy.days / QUARTERS_PER_YEAR

        for s, e, v in flows:
            if s < fy.start - timedelta(days=tol) or e > fy.end + timedelta(days=tol):
                continue
            idx = quarter_index(fy, e, cfg)
            if idx is None:
                continue
            dur = (e - s).days
            from_year_start = abs((s - fy.start).days) <= tol
            if from_year_start and _in(dur, ytd_bounds[idx]):
                ytd[idx] = Point(e, v)
            if _in(dur, cfg.quarter_duration_days):
                expected_start = fy.start + timedelta(days=round((idx - 1) * qlen))
                if abs((s - expected_start).days) <= tol:
                    direct[idx] = Point(e, v)

        if 4 in ytd and fy.complete:
            annual[fy.label] = ytd[4]

        running: Val | None = Val(0.0)  # Q1 + … + Q(k−1); None once a quarter is unknown
        for k in range(1, QUARTERS_PER_YEAR + 1):
            point: Point | None = direct.get(k)
            if point is None and additive and k in ytd:
                # Prefer the sum of the quarters already established (this is
                # FY − (Q1 + Q2 + Q3) for k = 4); fall back to the prior YTD fact.
                base = running if running is not None else (
                    ytd[k - 1].val if (k - 1) in ytd else None
                )
                diff = vsub(ytd[k].val, base)
                if diff is not None:
                    point = Point(ytd[k].period_end, diff, derived=k > 1)
            if point is not None:
                quarters[(fy.label, k)] = point
            running = (
                vsum(running, point.val)
                if running is not None and point is not None
                else None
            )

    return quarters, annual


def trailing_sum(series: dict[int, Val | None], n: int) -> Val | None:
    """Sum of the four quarters ending at ordinal `n`.

    None if ANY of the four is missing — never a three-quarter sum.
    """
    return vsum(*(series.get(n - i) for i in range(QUARTERS_PER_YEAR)))


# ---------------------------------------------------------------------------
# §4.1 — instants
# ---------------------------------------------------------------------------

def instant_at(periods: dict[Period, Val], as_of: date, max_age_days: int) -> Val | None:
    """Latest instant fact with end ≤ as_of, no older than `max_age_days`."""
    best: tuple[date, Val] | None = None
    for (s, e), v in periods.items():
        if s is not None or e > as_of or (as_of - e).days > max_age_days:
            continue
        if best is None or e > best[0]:
            best = (e, v)
    return best[1] if best else None

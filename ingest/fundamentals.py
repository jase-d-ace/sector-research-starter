"""Fundamentals: companyfacts → base values → metrics → `fundamentals` rows.

Verified by hand 2026-12-10 (Task 2.4) against the 10-K documents, in $M:
  AAPL FY2026 10-K (accn 0000320193-26-000026, FY ended 2026-09-26) and
  NVDA FY2026 10-K (accn 0001045810-26-000021, FY ended 2026-01-25).
  Matched exactly: revenue, cost of revenue, operating income, pretax income,
  tax, net income, diluted shares, OCF, capex, buybacks, SBC, D&A, cash,
  total debt, operating leases, equity, goodwill, receivables, inventory, and
  NVDA interest expense (259). Examples: AAPL revenue 478,834, NVDA 215,938;
  NVDA capex 6,042 ("purchases related to property and equipment and
  intangible assets").
  Explained divergences:
  * AAPL total debt: 78,114 matched the 10-K's term debt (current + non-current).
    Since 2026-12-10 commercial paper (1,997) is added, giving 80,111 — see
    combine_debt.
  * AAPL interest expense and coverage are null: not tagged since FY2023.
    "Other income/(expense), net" (1,174) is a net figure, not a substitute.
  * AAPL goodwill is null: not reported as a tagged figure.
  * NVDA marketable securities: the 10-K shows 39,520; we show 39,065, the
    figure NVDA's later 10-Qs (filed 2026-05-20 and 2026-08-26) give for the
    same balance sheet date under a different tag. Latest filed is used. The
    `restated` flag cannot see this because the tags differ.

Formulas are DATA_SOURCES.md §5, with every stated guard. Period selection and
restatement handling live in ingest/edgar.py.

Decisions the documents do not spell out (all reported by `python -m ingest.fundamentals`):

* Total debt = noncurrent debt + current debt. If only one of the two tags is
  present on a balance sheet the other line is taken as not existing (filers
  omit zero lines). If NEITHER is present, total debt is None — a missing tag
  cannot be told apart from a debt-free company, so net debt and ROIC are None.
* Net debt: cash and total debt are required. Short-term investments and
  operating leases contribute nothing when the company reports no such tag for
  that balance sheet — and the row carries a note saying so, so the assumption
  is visible wherever the number is.
* Every suppressed value and every assumption-based value carries a per-period
  note. A bare null means only "input not reported".
* ROIC uses the statutory tax rate (with a note) when the tax inputs are not
  tagged, the same fallback the spec prescribes for an out-of-range rate.
* Operating lease liabilities are often tagged only in the annual note, so the
  latest value is carried forward up to `lease_carry_forward_days`. Every other
  instant must sit on the quarter-end balance sheet itself.
* Net debt / EBITDA is None when trailing EBITDA ≤ 0; ROIC is None when invested
  capital ≤ 0. A negative denominator produces a number that reads as a finding.
* Weighted-average diluted shares cannot be de-cumulated, so there is no Q4
  quarterly value. At Q4 the YoY share change compares the two fiscal-year
  averages instead.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import time
import tomllib
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

from ingest import edgar
from ingest.edgar import QUARTERS_PER_YEAR, Val, vdiv, vsub, vsum
from shared.config import AppConfig, FundamentalsConfig, Secrets
from shared.init_db import SCHEMA

EDGAR_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
XBRL_MAP_PATH = Path("data/xbrl_map.toml")
CURRENCY_UNIT = "USD"
SHARES_UNIT = "shares"

NOTE_MINIMAL_DEBT = "minimal debt — coverage not meaningful"
NOTE_NET_INCOME_FLOOR = "net income at or below floor — conversion not meaningful"
NOTE_NO_DEBT_TAG = "no debt tagged — check balance sheet"
NOTE_NO_STI = "excludes short-term investments (none tagged)"
NOTE_NO_LEASES = "excludes operating leases (none tagged)"
NOTE_EBITDA_NEGATIVE = "EBITDA zero or negative — ratio not meaningful"
NOTE_INVESTED_CAPITAL = "invested capital zero or negative — not meaningful"
NOTE_TAX_NOT_TAGGED = "tax inputs not tagged — statutory rate used"
NOTE_TAX_OUT_OF_RANGE = "effective tax rate out of range — statutory rate used"

# metric -> API unit (API_CONTRACT.md MetricSeries). "percent" values are decimals.
QUARTERLY_METRICS: dict[str, str] = {
    "revenue": "currency",
    "cost_of_revenue": "currency",
    "operating_income": "currency",
    "operating_cash_flow": "currency",
    "capex": "currency",
    "net_income": "currency",
    "sbc": "currency",
    "depreciation_amortization": "currency",
    "interest_expense": "currency",
    "income_tax_expense": "currency",
    "pretax_income": "currency",
    "buybacks": "currency",
    "diluted_shares": "shares",
    "cash": "currency",
    "short_term_investments": "currency",
    "total_debt": "currency",
    "operating_lease_liabilities": "currency",
    "total_equity": "currency",
    "goodwill": "currency",
    "accounts_receivable": "currency",
    "inventory": "currency",
    "revenue_growth_yoy": "percent",
    "gross_margin": "percent",
    "operating_margin": "percent",
    "fcf": "currency",
    "fcf_conversion": "ratio",
    "ebitda": "currency",
    "net_debt": "currency",
    "net_debt_to_ebitda": "turns",
    "interest_coverage": "turns",
    "roic": "percent",
    "share_count_change_yoy": "percent",
    "sbc_pct_revenue": "percent",
}
ANNUAL_METRICS = (
    "revenue", "cost_of_revenue", "operating_income", "operating_cash_flow", "capex",
    "net_income", "sbc", "depreciation_amortization", "interest_expense",
    "income_tax_expense", "pretax_income", "buybacks", "diluted_shares",
    "revenue_growth_yoy", "gross_margin", "operating_margin", "fcf",
)
FLOW_METRICS = (
    "revenue", "cost_of_revenue", "operating_income", "operating_cash_flow", "capex",
    "net_income", "sbc", "depreciation_amortization", "interest_expense",
    "income_tax_expense", "pretax_income", "buybacks", "diluted_shares",
)
NON_ADDITIVE = {"diluted_shares"}
SIMPLE_INSTANTS = ("cash", "short_term_investments", "total_equity", "goodwill",
                   "accounts_receivable", "inventory")


def load_xbrl_map(path: Path = XBRL_MAP_PATH) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def ordinal(label: int, q: int) -> int:
    return label * QUARTERS_PER_YEAR + (q - 1)


@dataclass(slots=True)
class Slot:
    n: int
    label: int
    q: int
    period_end: date

    @property
    def fiscal_period(self) -> str:
        return f"FY{self.label} Q{self.q}"


@dataclass(slots=True)
class Company:
    symbol: str
    slots: dict[int, Slot] = field(default_factory=dict)
    q: dict[str, dict[int, Val | None]] = field(default_factory=dict)       # metric -> ordinal -> value
    annual: dict[str, dict[int, Val | None]] = field(default_factory=dict)  # metric -> FY label -> value
    annual_end: dict[int, date] = field(default_factory=dict)
    notes: dict[tuple[str, int], str] = field(default_factory=dict)
    assumptions: set[str] = field(default_factory=set)

    def get(self, metric: str, n: int) -> Val | None:
        return self.q.get(metric, {}).get(n)

    def note(self, metric: str, n: int, text: str) -> None:
        """Attach a per-period note; several notes on one value are joined."""
        prior = self.notes.get((metric, n))
        self.notes[(metric, n)] = f"{prior}; {text}" if prior else text

    def ttm(self, metric: str, n: int) -> Val | None:
        """Trailing-4Q sum. None if any quarter is missing."""
        return edgar.trailing_sum(self.q.get(metric, {}), n)

    @property
    def latest(self) -> Slot | None:
        with_rev = [n for n in self.slots if self.get("revenue", n) is not None]
        pool = with_rev or list(self.slots)
        return self.slots[max(pool)] if pool else None


def _growth(now: Val | None, prior: Val | None) -> Val | None:
    """now / prior − 1. None if either is missing or the base is not positive."""
    if now is None or prior is None or prior.value <= 0:
        return None
    return Val(now.value / prior.value - 1, now.restated or prior.restated, now.accn)


def combine_debt(
    noncurrent: Val | None, nc_tag: str | None,
    current: Val | None, cur_tag: str | None,
    commercial_paper: Val | None, current_portion: Val | None,
    includes_current: set[str], current_portion_tags: list[str], tolerance: float,
) -> Val | None:
    """Total debt = long-term debt (incl. current portion) + short-term borrowings.

    Commercial paper is added unless the current-debt figure actually summed
    already contains it. A "current portion of long-term debt" tag never does.
    A broad tag (DebtCurrent, ShortTermBorrowings) contains it when
        broad − current portion of long-term debt ≥ commercial paper × (1 − tolerance)
    Tag names alone cannot decide this: NXPI's DebtCurrent excludes commercial
    paper while ACN's includes it.

    None when no long-term or current debt tag is present: an untagged balance
    sheet cannot be told apart from a debt-free one.
    """
    summed_current: Val | None = None
    if noncurrent is not None and nc_tag in includes_current:
        total = noncurrent
    elif noncurrent is not None and current is not None:
        total, summed_current = vsum(noncurrent, current), current
    elif noncurrent is not None:
        total = noncurrent
    elif current is not None:
        total, summed_current = current, current
    else:
        return None

    if commercial_paper is None or commercial_paper.value <= 0:
        return total
    contained = False
    if summed_current is not None and cur_tag not in current_portion_tags:
        excess = summed_current.value - (current_portion.value if current_portion else 0.0)
        contained = excess >= commercial_paper.value * (1 - tolerance)
    return total if contained else vsum(total, commercial_paper)


def build_company(symbol: str, payload: dict, xmap: dict, cfg: FundamentalsConfig) -> Company | None:
    """Derive every base value and metric for one ticker. None if there are no us-gaap facts."""
    gaap = payload.get("facts", {}).get("us-gaap")
    if not gaap:
        return None

    flow_map, inst_map = xmap["flow"], xmap["instant"]
    co = Company(symbol)

    calendar_tags = [t for m, tags in flow_map.items() if m not in NON_ADDITIVE for t in tags]
    calendar = edgar.fiscal_calendar(gaap, calendar_tags, CURRENCY_UNIT, cfg)
    if not calendar:
        return co
    # history_years complete years, plus one more for YoY bases, plus the in-progress year
    calendar = calendar[-(cfg.history_years + 2 + 1):]
    co.annual_end = {fy.label: fy.end for fy in calendar if fy.complete}

    # --- flows: per tag, then merged in chain order (first tag with data for the period wins)
    ends: dict[int, Counter] = {}

    def resolve_flow(metric: str) -> tuple[dict[int, Val | None], dict[int, Val | None]]:
        unit = SHARES_UNIT if metric in NON_ADDITIVE else CURRENCY_UNIT
        qv: dict[int, Val | None] = {}
        av: dict[int, Val | None] = {}
        for tag in flow_map.get(metric, []):
            periods = edgar.tag_periods(gaap, tag, unit)
            if not periods:
                continue
            quarters, annual = edgar.flow_series(
                periods, calendar, cfg, additive=metric not in NON_ADDITIVE
            )
            for (label, k), pt in quarters.items():
                n = ordinal(label, k)
                if n not in qv:
                    qv[n] = pt.val
                    ends.setdefault(n, Counter())[pt.period_end] += 1
            for label, pt in annual.items():
                av.setdefault(label, pt.val)
        return qv, av

    for metric in FLOW_METRICS:
        co.q[metric], co.annual[metric] = resolve_flow(metric)

    # D&A: combined tag preferred; otherwise depreciation + amortization, both required.
    dep_q, dep_a = resolve_flow("depreciation")
    amo_q, amo_a = resolve_flow("amortization_intangibles")
    for n in set(dep_q) & set(amo_q):
        co.q["depreciation_amortization"].setdefault(n, vsum(dep_q[n], amo_q[n]))
    for label in set(dep_a) & set(amo_a):
        co.annual["depreciation_amortization"].setdefault(label, vsum(dep_a[label], amo_a[label]))

    for n, counter in ends.items():
        label, k = divmod(n, QUARTERS_PER_YEAR)
        co.slots[n] = Slot(n, label, k + 1, counter.most_common(1)[0][0])

    # --- instants at each quarter-end balance sheet
    tol = cfg.fiscal_calendar_tolerance_days
    inst_periods = {
        tag: edgar.tag_periods(gaap, tag, CURRENCY_UNIT)
        for tags in inst_map.values() for tag in tags
    }

    def resolve_instant(metric: str, as_of: date, max_age: int = tol) -> tuple[Val | None, str | None]:
        for tag in inst_map.get(metric, []):
            v = edgar.instant_at(inst_periods[tag], as_of, max_age)
            if v is not None:
                return v, tag
        return None, None

    semantics = xmap.get("semantics", {})
    includes_current = set(semantics.get("debt_tags_including_current_portion", []))
    current_portion_tags = list(semantics.get("current_portion_of_long_term_debt_tags", []))
    for tag in current_portion_tags:
        inst_periods.setdefault(tag, edgar.tag_periods(gaap, tag, CURRENCY_UNIT))
    for m in (*SIMPLE_INSTANTS, "total_debt", "operating_lease_liabilities"):
        co.q[m] = {}

    for n, slot in co.slots.items():
        for m in SIMPLE_INSTANTS:
            co.q[m][n] = resolve_instant(m, slot.period_end)[0]

        noncurrent, nc_tag = resolve_instant("long_term_debt", slot.period_end)
        current, cur_tag = resolve_instant("debt_current", slot.period_end)
        portion = next(
            (v for t in current_portion_tags
             if (v := edgar.instant_at(inst_periods.get(t, {}), slot.period_end, tol)) is not None),
            None,
        )
        co.q["total_debt"][n] = combine_debt(
            noncurrent, nc_tag, current, cur_tag,
            resolve_instant("commercial_paper", slot.period_end)[0], portion,
            includes_current, current_portion_tags, cfg.commercial_paper_tolerance,
        )

        carry = cfg.lease_carry_forward_days
        lease, _ = resolve_instant("operating_lease_liabilities", slot.period_end, carry)
        if lease is None:
            lease = vsum(
                resolve_instant("operating_lease_liabilities_noncurrent", slot.period_end, carry)[0],
                resolve_instant("operating_lease_liabilities_current", slot.period_end, carry)[0],
            )
        co.q["operating_lease_liabilities"][n] = lease

    _derive_quarterly(co, cfg)
    _derive_annual(co)
    return co


def _derive_quarterly(co: Company, cfg: FundamentalsConfig) -> None:
    derived = (
        "revenue_growth_yoy", "gross_margin", "operating_margin", "fcf", "fcf_conversion",
        "ebitda", "net_debt", "net_debt_to_ebitda", "interest_coverage", "roic",
        "share_count_change_yoy", "sbc_pct_revenue",
    )
    for m in derived:
        co.q[m] = {}

    for n, slot in sorted(co.slots.items()):
        g = lambda m: co.get(m, n)  # noqa: E731
        rev = g("revenue")
        year_ago = n - QUARTERS_PER_YEAR

        co.q["revenue_growth_yoy"][n] = _growth(rev, co.get("revenue", year_ago))
        co.q["gross_margin"][n] = vdiv(vsub(rev, g("cost_of_revenue")), rev)
        co.q["operating_margin"][n] = vdiv(g("operating_income"), rev)
        # Standard FCF. SBC is deliberately NOT netted out — it is tracked separately.
        co.q["fcf"][n] = vsub(g("operating_cash_flow"), g("capex"))

        fcf_ttm = co.ttm("fcf", n)
        ni_ttm = co.ttm("net_income", n)
        if ni_ttm is not None and ni_ttm.value <= cfg.net_income_floor:
            co.q["fcf_conversion"][n] = None
            co.note("fcf_conversion", n, NOTE_NET_INCOME_FLOOR)
        else:
            co.q["fcf_conversion"][n] = vdiv(fcf_ttm, ni_ttm)

        oi_ttm = co.ttm("operating_income", n)
        ebitda = vsum(oi_ttm, co.ttm("depreciation_amortization", n))
        co.q["ebitda"][n] = ebitda

        # Net debt: leases included per config; see module docstring for absent components.
        debt, cash = g("total_debt"), g("cash")
        net_debt = None
        leverage_metrics = ("net_debt", "net_debt_to_ebitda")
        if debt is None:
            for m in ("total_debt", *leverage_metrics):
                co.note(m, n, NOTE_NO_DEBT_TAG)
        elif cash is not None:
            net_debt = vsub(debt, cash)
            sti = g("short_term_investments")
            if sti is not None:
                net_debt = vsub(net_debt, sti)
            else:
                co.assumptions.add("net_debt: no short-term-investments tag, taken as none held")
                for m in leverage_metrics:
                    co.note(m, n, NOTE_NO_STI)
            if cfg.include_leases_in_net_debt:
                lease = g("operating_lease_liabilities")
                if lease is not None:
                    net_debt = vsum(net_debt, lease)
                else:
                    co.assumptions.add("net_debt: no operating-lease tag, taken as none")
                    for m in leverage_metrics:
                        co.note(m, n, NOTE_NO_LEASES)
        co.q["net_debt"][n] = net_debt
        if ebitda is not None and ebitda.value <= 0:
            co.q["net_debt_to_ebitda"][n] = None  # the sign would read backwards
            co.note("net_debt_to_ebitda", n, NOTE_EBITDA_NEGATIVE)
        else:
            co.q["net_debt_to_ebitda"][n] = vdiv(net_debt, ebitda)

        interest_ttm = co.ttm("interest_expense", n)
        if interest_ttm is not None and interest_ttm.value < cfg.interest_expense_floor:
            co.q["interest_coverage"][n] = None  # never infinity
            co.note("interest_coverage", n, NOTE_MINIMAL_DEBT)
        else:
            co.q["interest_coverage"][n] = vdiv(oi_ttm, interest_ttm)

        co.q["roic"][n] = _roic(co, n, oi_ttm, cfg)

        shares_now, shares_then = g("diluted_shares"), co.get("diluted_shares", year_ago)
        if (shares_now is None or shares_then is None) and slot.q == QUARTERS_PER_YEAR:
            annual = co.annual.get("diluted_shares", {})
            shares_now, shares_then = annual.get(slot.label), annual.get(slot.label - 1)
        co.q["share_count_change_yoy"][n] = _growth(shares_now, shares_then)

        co.q["sbc_pct_revenue"][n] = vdiv(co.ttm("sbc", n), co.ttm("revenue", n))


def _roic(co: Company, n: int, oi_ttm: Val | None, cfg: FundamentalsConfig) -> Val | None:
    """ROIC as pinned in DATA_SOURCES.md §5: financing approach, ENDING invested capital."""
    if oi_ttm is None:
        return None
    if co.get("total_debt", n) is None:
        co.note("roic", n, NOTE_NO_DEBT_TAG)
        return None
    invested = vsub(vsum(co.get("total_debt", n), co.get("total_equity", n)), co.get("cash", n))
    if invested is None:
        return None
    if invested.value <= 0:
        co.note("roic", n, NOTE_INVESTED_CAPITAL)
        return None

    tax, pretax = co.ttm("income_tax_expense", n), co.ttm("pretax_income", n)
    restated = oi_ttm.restated or invested.restated
    if tax is None or pretax is None:
        rate = cfg.statutory_tax_rate
        co.note("roic", n, NOTE_TAX_NOT_TAGGED)
    else:
        restated = restated or tax.restated or pretax.restated
        rate = tax.value / pretax.value if pretax.value != 0 else None
        if rate is None or rate < 0 or rate > cfg.effective_tax_rate_max:
            rate = cfg.statutory_tax_rate
            co.note("roic", n, NOTE_TAX_OUT_OF_RANGE)
    return Val(oi_ttm.value * (1 - rate) / invested.value, restated, oi_ttm.accn)


def _derive_annual(co: Company) -> None:
    a = co.annual
    for m in ("revenue_growth_yoy", "gross_margin", "operating_margin", "fcf"):
        a[m] = {}
    for label in co.annual_end:
        rev = a["revenue"].get(label)
        a["revenue_growth_yoy"][label] = _growth(rev, a["revenue"].get(label - 1))
        a["gross_margin"][label] = vdiv(vsub(rev, a["cost_of_revenue"].get(label)), rev)
        a["operating_margin"][label] = vdiv(a["operating_income"].get(label), rev)
        a["fcf"][label] = vsub(a["operating_cash_flow"].get(label), a["capex"].get(label))


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def company_rows(co: Company, cfg: FundamentalsConfig) -> list[tuple]:
    """Rows for `fundamentals`. Nulls are written explicitly, never skipped or zeroed."""
    latest = co.latest
    if latest is None:
        return []
    first_label = latest.label - cfg.history_years
    rows = []

    def row(period_end: date, fiscal_period: str, metric: str, v: Val | None, note: str | None):
        rows.append((
            co.symbol, period_end.isoformat(), fiscal_period, metric,
            v.value if v else None, QUARTERLY_METRICS[metric],
            int(v.restated) if v else 0, v.accn if v else None, note,
        ))

    for n, slot in sorted(co.slots.items()):
        if slot.label < first_label:
            continue
        for metric in QUARTERLY_METRICS:
            row(slot.period_end, slot.fiscal_period, metric, co.get(metric, n),
                co.notes.get((metric, n)))
    for label, end in sorted(co.annual_end.items()):
        if label < first_label:
            continue
        for metric in ANNUAL_METRICS:
            row(end, f"FY{label}", metric, co.annual.get(metric, {}).get(label), None)
    return rows


def write_fundamentals(conn: sqlite3.Connection, companies: list[Company], cfg: FundamentalsConfig) -> int:
    """Rebuild `fundamentals` from scratch — it is a derived table (TASKS.md 0.3)."""
    rows = [r for co in companies for r in company_rows(co, cfg)]
    conn.execute("DROP TABLE IF EXISTS fundamentals")
    conn.executescript(SCHEMA)  # idempotent; recreates only what is missing
    conn.executemany(
        "INSERT INTO fundamentals (symbol, period_end, fiscal_period, metric, value, unit, "
        "restated, source_accn, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return len(rows)


# ---------------------------------------------------------------------------
# Fetch (nightly) — raw payloads go to disk, with a pointer row in raw_responses
# ---------------------------------------------------------------------------

def universe(conn: sqlite3.Connection, config: AppConfig) -> list[tuple[str, str]]:
    """(symbol, cik) for every company in the universe. The benchmark ETF files no financials."""
    return [
        (r["symbol"], r["cik"])
        for r in conn.execute(
            "SELECT symbol, cik FROM tickers WHERE in_universe = 1 AND symbol != ? ORDER BY symbol",
            (config.universe.benchmark_symbol,),
        )
    ]


def facts_dir(config: AppConfig) -> Path:
    return Path(config.paths.raw_responses) / "companyfacts"


def fetch_companyfacts(
    conn: sqlite3.Connection, config: AppConfig, secrets: Secrets, run_id: str
) -> tuple[int, int]:
    """Refresh companyfacts for the universe. Returns (calls, failures).

    Payloads are ~3 MB each, so the body is written to disk (DATA_SOURCES.md
    §3.2) and `raw_responses` records the path, size and hash. companyfacts is
    cumulative — the latest file contains every superseded value.
    """
    rl = config.rate_limits.sec
    out_dir = facts_dir(config)
    out_dir.mkdir(parents=True, exist_ok=True)
    calls = failures = 0
    names = universe(conn, config)

    for i, (symbol, cik) in enumerate(names, 1):
        if calls >= rl.max_calls_per_run:
            print(f"  hard stop: reached max_calls_per_run ({rl.max_calls_per_run})")
            break
        if not cik:
            print(f"  [{i}/{len(names)}] {symbol}: no CIK, skipped")
            continue
        url = EDGAR_URL.format(cik=cik)
        calls += 1
        try:
            resp = httpx.get(url, headers={"User-Agent": secrets.sec_user_agent}, timeout=60)
            resp.raise_for_status()
            resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            failures += 1
            print(f"  [{i}/{len(names)}] {symbol}: FAILED ({exc})")
        else:
            path = out_dir / f"{symbol}.json"
            tmp = path.with_suffix(".json.tmp")
            tmp.write_bytes(resp.content)
            tmp.replace(path)
            pointer = {
                "file": str(path),
                "bytes": len(resp.content),
                "sha256": hashlib.sha256(resp.content).hexdigest(),
            }
            conn.execute(
                "INSERT INTO raw_responses (run_id, source, endpoint, payload, fetched_at) "
                "VALUES (?, 'sec', ?, ?, ?)",
                (run_id, url, json.dumps(pointer), datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
            print(f"  [{i}/{len(names)}] {symbol}: ok ({len(resp.content) // 1024} KB)")
        time.sleep(1 / rl.requests_per_sec)

    return calls, failures


# ---------------------------------------------------------------------------
# Compute step (used by the nightly job and by the CLI)
# ---------------------------------------------------------------------------

def compute_fundamentals(conn: sqlite3.Connection, config: AppConfig, run_id: str) -> None:
    """Recompute `fundamentals` and `flag_results` from the payloads on disk. No network."""
    from ingest.flags import evaluate_checks, report_trip_rates, write_flag_results

    cfg = config.fundamentals
    xmap = load_xbrl_map()
    companies: list[Company] = []
    no_facts: list[str] = []
    names = universe(conn, config)

    for symbol, _cik in names:
        path = facts_dir(config) / f"{symbol}.json"
        co = None
        if path.exists():
            co = build_company(symbol, json.loads(path.read_text()), xmap, cfg)
        if co is None or co.latest is None:
            no_facts.append(symbol)
            co = Company(symbol)
        companies.append(co)

    n_rows = write_fundamentals(conn, companies, cfg)
    print(f"  fundamentals: {n_rows} rows for {len(companies) - len(no_facts)} of {len(names)} tickers")
    if no_facts:
        print(f"  no usable us-gaap facts (all metrics null): {', '.join(no_facts)}")

    report_null_counts(companies)
    report_assumptions(companies)

    from ingest.filings import governance_events, submissions_dir

    today = date.today()
    results = {
        co.symbol: evaluate_checks(
            co, config.thresholds, cfg,
            governance_events(conn, co.symbol, config.thresholds,
                              (submissions_dir(config) / f"{co.symbol}.json").exists(), today),
        )
        for co in companies
    }
    write_flag_results(conn, run_id, results)
    report_trip_rates(results)


def report_null_counts(companies: list[Company]) -> None:
    """Per metric: how many tickers have null at their latest quarter."""
    print(f"\n  null count per metric at each ticker's latest quarter (of {len(companies)}):")
    for metric in QUARTERLY_METRICS:
        nulls = [
            co.symbol for co in companies
            if co.latest is None or co.get(metric, co.latest.n) is None
        ]
        shown = ", ".join(nulls) if len(nulls) <= 12 else ", ".join(nulls[:12]) + ", …"
        print(f"    {metric:<28} {len(nulls):>3}  {shown}")


def report_assumptions(companies: list[Company]) -> None:
    """How many tickers carry each note at their latest quarter."""
    counts: Counter[tuple[str, str]] = Counter()
    for co in companies:
        if co.latest is None:
            continue
        for (metric, n), text in co.notes.items():
            if n == co.latest.n:
                counts.update((metric, part) for part in text.split("; "))
    if counts:
        print("\n  notes at each ticker's latest quarter (tickers):")
        for (metric, text), n in sorted(counts.items(), key=lambda kv: (kv[0][0], -kv[1])):
            print(f"    {n:>3}  {metric:<20} {text}")


def main() -> None:
    from shared.config import get_config, get_secrets
    from shared.db import get_connection

    parser = argparse.ArgumentParser(description="Recompute fundamentals and red-flag checks.")
    parser.add_argument("--fetch", action="store_true", help="refresh companyfacts from SEC first")
    args = parser.parse_args()

    config = get_config()
    conn = get_connection()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    conn.execute(
        "INSERT INTO runs (run_id, started_at, status) VALUES (?, ?, 'running')",
        (run_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    print(f"=== fundamentals run {run_id} ===")

    calls = failures = 0
    if args.fetch:
        calls, failures = fetch_companyfacts(conn, config, get_secrets(), run_id)
    compute_fundamentals(conn, config, run_id)

    tolerated = failures <= calls * config.run.degraded_failure_tolerance
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, source_calls = ?, source_failures = ? "
        "WHERE run_id = ?",
        (
            datetime.now(timezone.utc).isoformat(),
            "ok" if tolerated else "degraded",
            json.dumps({"sec": calls}),
            json.dumps({"sec": failures}),
            run_id,
        ),
    )
    conn.commit()
    conn.close()


if __name__ == "__main__":
    main()

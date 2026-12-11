"""Period selection, restatements, metric guards (Tasks 2.2–2.4). Offline.

Fixtures are real EDGAR companyfacts payloads trimmed by
scripts/make_companyfacts_fixture.py — values untouched.
"""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import pytest

from ingest import edgar
from ingest.edgar import Val
from ingest.fundamentals import (
    FLOW_METRICS, NOTE_EBITDA_NEGATIVE, NOTE_INVESTED_CAPITAL, NOTE_MINIMAL_DEBT,
    NOTE_NO_DEBT_TAG, NOTE_NO_LEASES, NOTE_NO_STI, NOTE_TAX_NOT_TAGGED,
    NOTE_TAX_OUT_OF_RANGE, Company, Slot, _derive_quarterly, build_company,
    load_xbrl_map, ordinal,
)
from shared.config import load_config

ROOT = Path(__file__).resolve().parent.parent
CFG = load_config(ROOT / "config.toml").fundamentals
XMAP = load_xbrl_map(ROOT / "data" / "xbrl_map.toml")

TRAILING_METRICS = ("fcf_conversion", "ebitda", "net_debt_to_ebitda", "roic", "sbc_pct_revenue")

# Reference tickers with different fiscal-year ends. For each: the revenue tag,
# the fiscal year under test, its (start, end), and the Q1–Q3 3-month periods.
REFERENCE = {
    "AAPL": {  # fiscal year ends late September
        "tag": "RevenueFromContractWithCustomerExcludingAssessedTax",
        "label": 2026,
        "fy": ("2025-09-28", "2026-09-26"),
        "quarters": [("2025-09-28", "2025-12-27"), ("2025-12-28", "2026-03-28"),
                     ("2026-03-29", "2026-06-27")],
        "expected_q4": 114_477_000_000,
    },
    "NVDA": {  # fiscal year ends late January
        "tag": "Revenues",
        "label": 2026,
        "fy": ("2025-01-27", "2026-01-25"),
        "quarters": [("2025-01-27", "2025-04-27"), ("2025-04-28", "2025-07-27"),
                     ("2025-07-28", "2025-10-26")],
        "expected_q4": 68_127_000_000,
    },
}


def payload(symbol: str) -> dict:
    return json.loads((ROOT / "tests" / "fixtures" / f"companyfacts_{symbol}.json").read_text())


def raw_value(p: dict, tag: str, start: str, end: str) -> float:
    """Read one fact straight from the payload, independently of the code under test."""
    vals = {f["val"] for f in p["facts"]["us-gaap"][tag]["units"]["USD"]
            if f.get("start") == start and f["end"] == end}
    assert len(vals) == 1, (tag, start, end, vals)
    return vals.pop()


def without_period_end(p: dict, end: str) -> dict:
    """The payload as if no fact for the period ending `end` had ever been filed."""
    p = copy.deepcopy(p)
    for body in p["facts"]["us-gaap"].values():
        for unit, facts in body["units"].items():
            body["units"][unit] = [f for f in facts if f["end"] != end]
    return p


# --- Task 2.2: Q4 derivation -------------------------------------------------

@pytest.mark.parametrize("symbol", ["AAPL", "NVDA"])
def test_derived_q4_equals_fy_minus_three_reported_quarters(symbol):
    ref, p = REFERENCE[symbol], payload(symbol)
    fy = raw_value(p, ref["tag"], *ref["fy"])
    q123 = [raw_value(p, ref["tag"], s, e) for s, e in ref["quarters"]]

    co = build_company(symbol, p, XMAP, CFG)
    q4 = co.get("revenue", ordinal(ref["label"], 4))

    assert q4 is not None
    assert q4.value == fy - sum(q123) == ref["expected_q4"]
    assert co.slots[ordinal(ref["label"], 4)].period_end == date.fromisoformat(ref["fy"][1])
    # and the four quarters add back to the 10-K figure
    assert co.ttm("revenue", ordinal(ref["label"], 4)).value == fy


def test_fiscal_years_are_not_aligned():
    aapl = build_company("AAPL", payload("AAPL"), XMAP, CFG)
    nvda = build_company("NVDA", payload("NVDA"), XMAP, CFG)
    assert aapl.annual_end[2026].month == 9
    assert nvda.annual_end[2026].month == 1


def test_selection_is_by_duration_not_form():
    """A 10-Q carries a 3-month and a year-to-date value for the same tag and period end."""
    p = payload("AAPL")
    tag = REFERENCE["AAPL"]["tag"]
    three_month = raw_value(p, tag, "2026-03-29", "2026-06-27")
    year_to_date = raw_value(p, tag, "2025-09-28", "2026-06-27")
    assert three_month != year_to_date
    co = build_company("AAPL", p, XMAP, CFG)
    assert co.get("revenue", ordinal(2026, 3)).value == three_month


def test_cash_flow_quarters_are_decumulated_from_year_to_date_facts():
    """10-Q cash-flow statements are YTD only: Q2 = YTD(6m) − Q1."""
    p = payload("AAPL")
    tag = "NetCashProvidedByUsedInOperatingActivities"
    q1 = raw_value(p, tag, "2025-09-28", "2025-12-27")
    h1 = raw_value(p, tag, "2025-09-28", "2026-03-28")
    co = build_company("AAPL", p, XMAP, CFG)
    assert co.get("operating_cash_flow", ordinal(2026, 2)).value == h1 - q1


# --- Task 2.2: a missing quarter nulls every trailing-4Q metric --------------

@pytest.mark.parametrize("symbol,missing_end,missing,affected,unaffected", [
    ("AAPL", "2026-03-28", (2026, 2), [(2026, 2), (2026, 3), (2026, 4)], (2025, 4)),
    ("NVDA", "2025-07-27", (2026, 2), [(2026, 2), (2026, 3), (2026, 4), (2027, 1)], (2027, 2)),
])
def test_missing_quarter_nulls_every_trailing_4q_metric(symbol, missing_end, missing, affected,
                                                        unaffected):
    full = build_company(symbol, payload(symbol), XMAP, CFG)
    holed = build_company(symbol, without_period_end(payload(symbol), missing_end), XMAP, CFG)

    for metric in FLOW_METRICS:
        assert holed.get(metric, ordinal(*missing)) is None, metric

    checked = 0
    for key in affected:
        n = ordinal(*key)
        for metric in FLOW_METRICS:
            assert holed.ttm(metric, n) is None, (metric, key)
        for metric in TRAILING_METRICS:
            assert holed.get(metric, n) is None, (metric, key)
            checked += full.get(metric, n) is not None
    assert checked > 0, "baseline had nothing non-null — the test would prove nothing"

    # A window that does not contain the missing quarter is untouched — for
    # income-statement items, which have their own 3-month facts. (Cash-flow
    # items are YTD-only, so the quarter AFTER a missing one cannot be
    # de-cumulated either and stays null a little longer. That is intended.)
    n = ordinal(*unaffected)
    for metric in ("revenue", "net_income"):
        assert holed.ttm(metric, n) is not None
        assert holed.ttm(metric, n).value == full.ttm(metric, n).value


def test_trailing_sum_never_returns_a_three_quarter_sum():
    series = {10: Val(1.0), 11: Val(2.0), 12: None, 13: Val(4.0)}
    assert edgar.trailing_sum(series, 13) is None
    assert edgar.trailing_sum({**series, 12: Val(3.0)}, 13).value == 10.0
    assert edgar.trailing_sum({11: Val(2.0), 12: Val(3.0), 13: Val(4.0)}, 13) is None


def test_weighted_average_shares_have_no_derived_q4():
    co = build_company("NVDA", payload("NVDA"), XMAP, CFG)
    assert co.get("diluted_shares", ordinal(2026, 3)) is not None
    assert co.get("diluted_shares", ordinal(2026, 4)) is None
    # the YoY change at Q4 falls back to the two fiscal-year averages
    assert co.get("share_count_change_yoy", ordinal(2026, 4)) is not None


# --- Task 2.3: restatements --------------------------------------------------

def test_latest_filed_wins_and_marks_restated_synthetic():
    facts = [
        {"start": "2025-01-01", "end": "2025-03-31", "val": 100, "filed": "2025-05-01", "accn": "A-1"},
        {"start": "2025-01-01", "end": "2025-03-31", "val": 90, "filed": "2026-05-01", "accn": "A-3"},
        {"start": "2025-04-01", "end": "2025-06-30", "val": 50, "filed": "2025-08-01", "accn": "A-2"},
        {"start": "2025-04-01", "end": "2025-06-30", "val": 50, "filed": "2026-08-01", "accn": "A-4"},
        # same filing date: tiebreak on accession number
        {"end": "2025-06-30", "val": 7, "filed": "2025-08-01", "accn": "A-2"},
        {"end": "2025-06-30", "val": 8, "filed": "2025-08-01", "accn": "A-9"},
    ]
    out = edgar.select_latest(facts)
    amended = out[(date(2025, 1, 1), date(2025, 3, 31))]
    assert (amended.value, amended.restated, amended.accn) == (90.0, True, "A-3")
    repeated = out[(date(2025, 4, 1), date(2025, 6, 30))]
    assert (repeated.value, repeated.restated) == (50.0, False)  # repeated comparative, not restated
    assert out[(None, date(2025, 6, 30))].value == 8.0


@pytest.mark.parametrize("tag,unit,start,end", [
    # genuinely amended a year later: 143M as first filed, 518M in the FY2024 Q3 10-Q
    ("AmortizationOfIntangibleAssets", "USD", "2022-01-31", "2022-10-30"),
    # re-reported after the June 2024 10-for-1 split
    ("WeightedAverageNumberOfDilutedSharesOutstanding", "shares", "2023-05-01", "2023-07-30"),
])
def test_restated_period_in_saved_payload_selects_later_filed_value(tag, unit, start, end):
    raw = [f for f in payload("NVDA")["facts"]["us-gaap"][tag]["units"][unit]
           if f.get("start") == start and f["end"] == end]
    assert len({f["val"] for f in raw}) > 1, "fixture no longer contains the amended period"
    last = max(raw, key=lambda f: f["filed"])
    first = min(raw, key=lambda f: f["filed"])
    assert last["val"] != first["val"]

    got = edgar.tag_periods(payload("NVDA")["facts"]["us-gaap"], tag, unit)[
        (date.fromisoformat(start), date.fromisoformat(end))
    ]
    assert got.value == last["val"]
    assert got.accn == last["accn"]
    assert got.restated is True


def test_restated_flag_reaches_the_fundamentals_row():
    from ingest.fundamentals import company_rows
    co = build_company("NVDA", payload("NVDA"), XMAP, CFG)
    rows = {(r[2], r[3]): r for r in company_rows(co, CFG)}
    row = rows[("FY2024 Q2", "diluted_shares")]  # quarter ended 2023-07-30
    assert row[4] == 24_994_000_000 and row[6] == 1


# --- Task 2.4: guards --------------------------------------------------------

def synthetic(**overrides: float | None) -> tuple[Company, int]:
    """Eight identical quarters of a simple company; override any base metric."""
    base: dict[str, float | None] = {
        "revenue": 1000e6, "cost_of_revenue": 400e6, "operating_income": 300e6,
        "operating_cash_flow": 280e6, "capex": 30e6, "net_income": 200e6, "sbc": 50e6,
        "depreciation_amortization": 40e6, "interest_expense": 10e6,
        "income_tax_expense": 50e6, "pretax_income": 250e6, "buybacks": 100e6,
        "diluted_shares": 100e6, "cash": 500e6, "short_term_investments": 100e6,
        "total_debt": 800e6, "operating_lease_liabilities": 50e6, "total_equity": 1200e6,
        "goodwill": 300e6, "accounts_receivable": 150e6, "inventory": 80e6,
    }
    base.update(overrides)
    co = Company("TEST")
    first = ordinal(2025, 1)
    for i in range(8):
        n = first + i
        label, k = divmod(n, 4)
        co.slots[n] = Slot(n, label, k + 1, date(2025, 3, 31))
    for metric, v in base.items():
        co.q[metric] = {n: (None if v is None else Val(v)) for n in co.slots}
    _derive_quarterly(co, CFG)
    return co, first + 7


def test_formulas_on_a_known_company():
    co, n = synthetic()
    assert co.get("gross_margin", n).value == pytest.approx(0.6)
    assert co.get("operating_margin", n).value == pytest.approx(0.3)
    assert co.get("fcf", n).value == 250e6                      # OCF − capex, SBC NOT subtracted
    assert co.get("fcf_conversion", n).value == pytest.approx(1000e6 / 800e6)
    assert co.get("ebitda", n).value == pytest.approx(1360e6)
    assert co.get("net_debt", n).value == pytest.approx(800e6 + 50e6 - 500e6 - 100e6)
    assert co.get("interest_coverage", n).value == pytest.approx(30.0)
    assert co.get("sbc_pct_revenue", n).value == pytest.approx(0.05)
    assert co.get("revenue_growth_yoy", n).value == pytest.approx(0.0)
    # NOPAT = 1200 × (1 − 0.20); invested capital = 800 + 1200 − 500
    assert co.get("roic", n).value == pytest.approx(1200e6 * 0.8 / 1500e6)


def test_interest_coverage_below_floor_is_null_with_note_never_infinity():
    for tiny in (0.0, CFG.interest_expense_floor / 8):
        co, n = synthetic(interest_expense=tiny)
        assert co.get("interest_coverage", n) is None
        assert co.notes[("interest_coverage", n)] == NOTE_MINIMAL_DEBT


def test_fcf_conversion_null_when_net_income_at_or_below_floor():
    for ni in (-50e6, 0.0, CFG.net_income_floor / 4):
        co, n = synthetic(net_income=ni)
        assert co.get("fcf_conversion", n) is None


@pytest.mark.parametrize("tax,pretax", [(-20e6, 250e6), (200e6, 250e6), (50e6, 0.0)])
def test_roic_falls_back_to_statutory_rate_when_effective_rate_invalid(tax, pretax):
    co, n = synthetic(income_tax_expense=tax, pretax_income=pretax)
    expected = 1200e6 * (1 - CFG.statutory_tax_rate) / 1500e6
    assert co.get("roic", n).value == pytest.approx(expected)
    assert co.notes[("roic", n)] == NOTE_TAX_OUT_OF_RANGE


def test_roic_uses_statutory_rate_with_note_when_tax_inputs_not_tagged():
    co, n = synthetic(pretax_income=None)
    assert co.get("roic", n).value == pytest.approx(1200e6 * (1 - CFG.statutory_tax_rate) / 1500e6)
    assert co.notes[("roic", n)] == NOTE_TAX_NOT_TAGGED


def test_plain_values_carry_no_note():
    co, n = synthetic()
    assert not [k for k in co.notes if k[1] == n]


def test_net_debt_computed_with_note_when_optional_lines_not_tagged():
    co, n = synthetic(short_term_investments=None, operating_lease_liabilities=None)
    assert co.get("net_debt", n).value == pytest.approx(800e6 - 500e6)
    for metric in ("net_debt", "net_debt_to_ebitda"):
        assert co.notes[(metric, n)] == f"{NOTE_NO_STI}; {NOTE_NO_LEASES}"


def test_negative_denominators_are_null_with_a_reason():
    co, n = synthetic(operating_income=-100e6)          # EBITDA = 4 × (−100 + 40) < 0
    assert co.get("net_debt_to_ebitda", n) is None
    assert co.notes[("net_debt_to_ebitda", n)] == NOTE_EBITDA_NEGATIVE
    co, n = synthetic(total_equity=-400e6)              # 800 − 400 − 500 < 0
    assert co.get("roic", n) is None
    assert co.notes[("roic", n)] == NOTE_INVESTED_CAPITAL


def test_missing_inputs_are_null_not_zero():
    co, n = synthetic(cost_of_revenue=None, total_debt=None)
    assert co.get("gross_margin", n) is None        # not a 100% margin
    assert co.get("net_debt", n) is None            # not "net cash"
    assert co.get("net_debt_to_ebitda", n) is None
    assert co.get("roic", n) is None
    for metric in ("total_debt", "net_debt", "net_debt_to_ebitda", "roic"):
        assert co.notes[(metric, n)] == NOTE_NO_DEBT_TAG


# --- total debt and commercial paper -----------------------------------------

SEMANTICS = XMAP["semantics"]
INCLUDES_CURRENT = set(SEMANTICS["debt_tags_including_current_portion"])
PORTION_TAGS = SEMANTICS["current_portion_of_long_term_debt_tags"]


def debt(noncurrent=None, nc_tag=None, current=None, cur_tag=None, cp=None, portion=None):
    from ingest.fundamentals import combine_debt
    v = lambda x: None if x is None else Val(x)  # noqa: E731
    total = combine_debt(v(noncurrent), nc_tag, v(current), cur_tag, v(cp), v(portion),
                         INCLUDES_CURRENT, PORTION_TAGS, CFG.commercial_paper_tolerance)
    return None if total is None else total.value


@pytest.mark.parametrize("symbol,period_end,expected", [
    # term debt 9,906 + 68,208, plus commercial paper 1,997 tagged on its own
    ("AAPL", "2026-09-26", 80_111_000_000),
    # LongTermDebt 12,781 + commercial paper 498 (DebtCurrent 2,489 = 1,991 + 498 proves it is separate)
    ("QCOM", "2026-06-28", 13_279_000_000),
])
def test_commercial_paper_added_to_total_debt_from_real_payloads(symbol, period_end, expected):
    co = build_company(symbol, payload(symbol), XMAP, CFG)
    n = next(n for n, s in co.slots.items() if s.period_end == date.fromisoformat(period_end))
    assert co.get("total_debt", n).value == expected


def test_commercial_paper_inside_a_broad_current_tag_is_not_double_counted():
    # ACN-style: DebtCurrent 113 already holds commercial paper of 100
    assert debt(noncurrent=5000, nc_tag="LongTermDebtNoncurrent",
                current=113, cur_tag="DebtCurrent", cp=100) == 5113


def test_broad_current_tag_equal_to_the_long_term_portion_excludes_commercial_paper():
    # NXPI-style: DebtCurrent 999 equals the current portion of long-term debt 999
    assert debt(noncurrent=10000, nc_tag="LongTermDebtNoncurrent",
                current=999, cur_tag="DebtCurrent", cp=2000, portion=999) == 12999


def test_face_versus_carrying_value_is_within_tolerance():
    # NOW-style: ShortTermBorrowings 2,086 carries commercial paper with a face value of 2,100
    assert debt(noncurrent=5000, nc_tag="LongTermDebtNoncurrent",
                current=2086, cur_tag="ShortTermBorrowings", cp=2100) == 7086


def test_narrow_current_tag_never_contains_commercial_paper():
    assert debt(noncurrent=68208, nc_tag="LongTermDebtNoncurrent",
                current=9906, cur_tag="LongTermDebtCurrent", cp=1997) == 80111


def test_commercial_paper_alone_does_not_invent_a_debt_total():
    assert debt(cp=500) is None
    assert debt(noncurrent=100, nc_tag="LongTermDebt", cp=0) == 100

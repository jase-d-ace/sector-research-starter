"""Red-flag checks (Task 2.5): three-valued results, thresholds from config."""

from __future__ import annotations

from pathlib import Path

from ingest.edgar import Val
from ingest.flags import _all, evaluate_checks
from ingest.fundamentals import Company, _derive_quarterly
from shared.checks import AUTOMATED_CHECKS, MANUAL_CHECKS
from shared.config import load_config
from tests.test_fundamentals import synthetic

CONFIG = load_config(Path(__file__).resolve().parent.parent / "config.toml")
TH, CFG = CONFIG.thresholds, CONFIG.fundamentals


def results(co: Company) -> dict[str, bool | None]:
    return {r.check_id: r.tripped for r in evaluate_checks(co, TH, CFG)}


def set_last(co: Company, metric: str, values: list[float]) -> None:
    """Overwrite the most recent quarters of a base metric (oldest first) and re-derive."""
    for n, v in zip(sorted(co.slots)[-len(values):], values):
        co.q[metric][n] = Val(v)
    _derive_quarterly(co, CFG)


def test_registry_has_seven_automated_and_four_manual_checks():
    assert len(AUTOMATED_CHECKS) == 7
    assert len(MANUAL_CHECKS) == 4
    assert not hasattr(MANUAL_CHECKS[0], "tripped")


def test_three_valued_and():
    assert _all(True, True) is True
    assert _all(True, None) is None
    assert _all(False, None) is False


def test_healthy_company_trips_nothing_and_governance_is_null_until_filings_exist():
    co, _ = synthetic()
    r = results(co)
    assert set(r) == set(AUTOMATED_CHECKS)
    assert r.pop("governance_events") is None
    assert all(v is False for v in r.values()), r


def test_company_without_fundamentals_is_null_not_passed():
    assert all(v is None for v in results(Company("EMPTY")).values())


def test_receivables_need_consecutive_quarters():
    co, _ = synthetic()
    set_last(co, "accounts_receivable", [150e6 * 1.5])          # one quarter only
    assert results(co)["receivables_outrunning_revenue"] is False
    set_last(co, "accounts_receivable", [150e6 * 1.5, 150e6 * 1.5])
    assert results(co)["receivables_outrunning_revenue"] is True


def test_missing_inventory_is_null_not_passed():
    co, _ = synthetic(inventory=None)
    assert results(co)["inventory_outrunning_revenue"] is None


def test_ocf_below_net_income_counts_quarters():
    co, _ = synthetic()
    set_last(co, "operating_cash_flow", [100e6, 100e6])          # 2 of 4 below 0.8 × NI
    assert results(co)["ocf_below_net_income"] is False
    set_last(co, "operating_cash_flow", [100e6, 100e6, 100e6])   # 3 of 4
    assert results(co)["ocf_below_net_income"] is True


def test_dilutive_stock_comp_needs_both_legs():
    co, _ = synthetic(sbc=150e6)                                  # 15% of revenue, shares flat
    assert results(co)["dilutive_stock_comp"] is False
    set_last(co, "diluted_shares", [103e6])
    assert results(co)["dilutive_stock_comp"] is True


def test_debt_funded_buybacks():
    co, _ = synthetic(buybacks=400e6)                             # above FCF of 250, debt flat
    assert results(co)["debt_funded_buybacks"] is False
    set_last(co, "total_debt", [900e6])
    assert results(co)["debt_funded_buybacks"] is True


def test_goodwill_without_returns():
    co, _ = synthetic()
    set_last(co, "goodwill", [400e6])                             # +33% YoY, ROIC flat
    assert results(co)["goodwill_without_returns"] is False
    set_last(co, "operating_income", [290e6, 270e6, 240e6, 200e6])
    assert results(co)["goodwill_without_returns"] is True


def test_roic_decline_compares_latest_with_n_quarters_earlier():
    co, _ = synthetic()
    set_last(co, "goodwill", [400e6])
    # a dip that fully recovers: latest ROIC is back above the level N quarters ago
    set_last(co, "operating_income", [250e6, 300e6, 300e6, 420e6])
    assert results(co)["goodwill_without_returns"] is False

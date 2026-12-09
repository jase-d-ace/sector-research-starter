"""Red-flag check registry — DATA_SOURCES.md §6. Shared by ingest (evaluation) and api (labels).

Automated checks are evaluated nightly into `flag_results`. Manual checks are
static prompts: displayed, never evaluated, and they have no `tripped` field.
"""

from __future__ import annotations

from dataclasses import dataclass

AUTOMATED_CHECKS: dict[str, str] = {
    "receivables_outrunning_revenue": "Receivables growing faster than revenue",
    "inventory_outrunning_revenue": "Inventory growing faster than revenue",
    "ocf_below_net_income": "Operating cash flow lagging net income",
    "dilutive_stock_comp": "Dilutive stock compensation",
    "goodwill_without_returns": "Goodwill growing while returns decline",
    "debt_funded_buybacks": "Buybacks exceeding free cash flow, funded by debt",
    "governance_events": "Auditor change, restatement, or officer departure (8-K)",
}


@dataclass(frozen=True, slots=True)
class CheckRow:
    check_id: str
    label: str
    reason_not_automated: str


MANUAL_CHECKS: tuple[CheckRow, ...] = (
    CheckRow(
        "adjusted_vs_gaap_gap",
        "Gap between adjusted (non-GAAP) and GAAP earnings",
        "Non-GAAP figures are not XBRL-tagged; they live in press-release tables",
    ),
    CheckRow(
        "customer_concentration",
        "Customer concentration above 10% of revenue",
        "Narrative text in the 10-K, not an XBRL-tagged fact",
    ),
    CheckRow(
        "repeated_guidance_cuts",
        "Repeated guidance cuts",
        "Guidance appears in press releases and calls, untagged",
    ),
    CheckRow(
        "serial_acquisitions",
        "Serial acquisitions",
        "Partially covered by goodwill_without_returns; full detection needs deal history",
    ),
)

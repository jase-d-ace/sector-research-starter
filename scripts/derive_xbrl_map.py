"""Derive the XBRL tag map from observed SEC EDGAR companyfacts data.

Steps:
1. Fetch companyfacts for reference tickers (AAPL, NVDA, GOOGL, AVGO, PLTR)
2. For each metric, discover which tags each company reports
3. Build ordered fallback chains
4. Write data/xbrl_map.toml
5. (Separate invocation) Run across full universe for coverage report
"""

from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx

from shared.config import get_secrets

EDGAR_BASE = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
CACHE_DIR = Path("data/raw/companyfacts")

REFERENCE_TICKERS = ["AAPL", "NVDA", "GOOGL", "AVGO", "PLTR"]

# --- Metric definitions: what we're looking for ---
# Each metric has a list of known candidate tag substrings to search for.
# We cast a wide net — the point is discovery, not guessing.

FLOW_METRICS = {
    "revenue": [
        "Revenue", "SalesRevenue", "RevenueFromContract",
    ],
    "cost_of_revenue": [
        "CostOfRevenue", "CostOfGoodsSold", "CostOfGoodsAndServicesSold",
    ],
    "operating_income": [
        "OperatingIncomeLoss", "OperatingIncome",
    ],
    "operating_cash_flow": [
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByOperatingActivities",
    ],
    "capex": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "CapitalExpenditure",
        "PurchaseOfPropertyPlantAndEquipment",
    ],
    "net_income": [
        "NetIncomeLoss", "NetIncome", "ProfitLoss",
    ],
    "sbc": [
        "ShareBasedCompensation",
        "AllocatedShareBasedCompensationExpense",
        "SharebasedCompensation",
        "StockBasedCompensation",
    ],
    "depreciation_amortization": [
        "DepreciationDepletionAndAmortization",
        "DepreciationAndAmortization",
        "Depreciation",
    ],
    "interest_expense": [
        "InterestExpense", "InterestPaid", "InterestExpenseDebt",
    ],
    "income_tax_expense": [
        "IncomeTaxExpenseBenefit", "IncomeTaxExpense",
    ],
    "pretax_income": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTax",
        "IncomeLossBeforeIncomeTax",
    ],
    "buybacks": [
        "PaymentsForRepurchaseOfCommonStock",
        "PaymentsForRepurchaseOfEquity",
        "StockRepurchased",
        "TreasuryStockValueAcquiredCostMethod",
    ],
    "diluted_shares": [
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "WeightedAverageNumberDilutedSharesOutstanding",
    ],
}

INSTANT_METRICS = {
    "cash": [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsAndShortTermInvestments",
        "CashAndCashEquivalents",
    ],
    "short_term_investments": [
        "ShortTermInvestments",
        "MarketableSecuritiesCurrent",
        "AvailableForSaleSecuritiesCurrent",
        "OtherShortTermInvestments",
    ],
    "total_debt": [
        "LongTermDebt",
        "DebtCurrent",
        "LongTermDebtNoncurrent",
        "ShortTermBorrowings",
        "LongTermDebtAndCapitalLeaseObligations",
    ],
    "operating_lease_liabilities": [
        "OperatingLeaseLiability",
        "OperatingLeaseLiabilityNoncurrent",
    ],
    "total_equity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    "goodwill": [
        "Goodwill",
    ],
    "accounts_receivable": [
        "AccountsReceivableNetCurrent",
        "AccountsReceivableNet",
        "ReceivablesNetCurrent",
    ],
    "inventory": [
        "InventoryNet",
        "InventoryFinishedGoods",
    ],
}


def load_cik_map() -> dict[str, str]:
    """Load symbol -> CIK from tickers.csv."""
    import csv
    ciks = {}
    with open("data/tickers.csv") as f:
        for row in csv.DictReader(f):
            ciks[row["symbol"]] = row["cik"]
    return ciks


def fetch_companyfacts(cik: str, symbol: str, user_agent: str) -> dict | None:
    """Fetch companyfacts, caching to disk."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{symbol}.json"

    if cache_file.exists():
        print(f"  {symbol}: using cached {cache_file}")
        return json.loads(cache_file.read_text())

    url = EDGAR_BASE.format(cik=cik)
    print(f"  {symbol}: fetching {url} ...", end="", flush=True)

    try:
        resp = httpx.get(url, headers={"User-Agent": user_agent}, timeout=30)
        resp.raise_for_status()
    except httpx.HTTPError as e:
        print(f" ERROR: {e}")
        return None

    cache_file.write_text(resp.text)
    print(f" ok ({len(resp.text) // 1024} KB)")
    time.sleep(0.2)  # polite delay
    return resp.json()


def analyze_tags(
    facts: dict, metric_name: str, candidates: list[str], is_instant: bool
) -> list[dict]:
    """Find all matching tags in a companyfacts payload. Returns list of tag info dicts."""
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    results = []

    for tag_name, tag_data in us_gaap.items():
        # Check if this tag matches any candidate substring
        matched = any(c.lower() in tag_name.lower() for c in candidates)
        if not matched:
            continue

        units = tag_data.get("units", {})
        # Pick the right unit key
        unit_key = None
        for k in units:
            if k in ("USD", "shares", "USD/shares", "pure"):
                unit_key = k
                break
        if not unit_key:
            unit_key = next(iter(units), None)
        if not unit_key:
            continue

        entries = units[unit_key]
        if not entries:
            continue

        if is_instant:
            instant_entries = [e for e in entries if "start" not in e and "end" in e]
            quarterly_entries = []
            annual_entries = []
        else:
            instant_entries = []
            quarterly_entries = []
            annual_entries = []
            for e in entries:
                if "start" not in e:
                    continue
                start = datetime.strptime(e["start"], "%Y-%m-%d")
                end = datetime.strptime(e["end"], "%Y-%m-%d")
                days = (end - start).days
                if 80 <= days <= 100:
                    quarterly_entries.append(e)
                elif 350 <= days <= 380:
                    annual_entries.append(e)

        total = len(instant_entries) + len(quarterly_entries) + len(annual_entries)
        if total == 0:
            continue

        # Period coverage
        all_entries = instant_entries or quarterly_entries or annual_entries
        dates = sorted(set(e["end"] for e in all_entries))
        first = dates[0] if dates else "?"
        last = dates[-1] if dates else "?"

        results.append({
            "tag": tag_name,
            "unit": unit_key,
            "quarterly_count": len(quarterly_entries),
            "annual_count": len(annual_entries),
            "instant_count": len(instant_entries),
            "first_date": first,
            "last_date": last,
            "is_instant": is_instant,
        })

    return results


def discover_reference_tickers():
    """Fetch and analyze the 5 reference tickers."""
    cik_map = load_cik_map()
    user_agent = get_secrets().sec_user_agent

    print("=== Fetching reference companyfacts ===\n")
    all_facts: dict[str, dict] = {}
    for symbol in REFERENCE_TICKERS:
        cik = cik_map.get(symbol)
        if not cik:
            print(f"  {symbol}: NO CIK — skipping")
            continue
        facts = fetch_companyfacts(cik, symbol, user_agent)
        if facts:
            all_facts[symbol] = facts

    print(f"\nLoaded {len(all_facts)} / {len(REFERENCE_TICKERS)} reference tickers\n")

    # Analyze each metric
    all_metrics = {**FLOW_METRICS, **INSTANT_METRICS}
    instant_set = set(INSTANT_METRICS.keys())

    report: dict[str, dict[str, list[dict]]] = {}

    for metric_name, candidates in all_metrics.items():
        is_instant = metric_name in instant_set
        report[metric_name] = {}

        print(f"--- {metric_name} {'(instant)' if is_instant else '(flow)'} ---")

        for symbol, facts in all_facts.items():
            tags = analyze_tags(facts, metric_name, candidates, is_instant)
            report[metric_name][symbol] = tags

            if tags:
                for t in tags:
                    if is_instant:
                        print(
                            f"  {symbol}: {t['tag']} [{t['unit']}] "
                            f"instants={t['instant_count']} "
                            f"({t['first_date']} → {t['last_date']})"
                        )
                    else:
                        print(
                            f"  {symbol}: {t['tag']} [{t['unit']}] "
                            f"Q={t['quarterly_count']} A={t['annual_count']} "
                            f"({t['first_date']} → {t['last_date']})"
                        )
            else:
                print(f"  {symbol}: NO MATCH")

        print()

    return report, all_facts


def build_fallback_chains(report: dict) -> dict[str, list[str]]:
    """From the discovery report, pick the best tag per metric, ordered by coverage."""
    chains: dict[str, list[str]] = {}
    instant_set = set(INSTANT_METRICS.keys())

    for metric_name, per_ticker in report.items():
        is_instant = metric_name in instant_set
        # Count how many tickers each tag covers
        tag_coverage: dict[str, int] = defaultdict(int)
        tag_total_entries: dict[str, int] = defaultdict(int)

        for symbol, tags in per_ticker.items():
            for t in tags:
                tag_coverage[t["tag"]] += 1
                if is_instant:
                    tag_total_entries[t["tag"]] += t["instant_count"]
                else:
                    tag_total_entries[t["tag"]] += t["quarterly_count"]

        # Sort by: coverage (desc), then total entries (desc)
        ranked = sorted(
            tag_coverage.keys(),
            key=lambda tag: (tag_coverage[tag], tag_total_entries[tag]),
            reverse=True,
        )

        chains[metric_name] = ranked
        if ranked:
            print(
                f"  {metric_name}: {ranked[0]} "
                f"({tag_coverage[ranked[0]]}/{len(per_ticker)} tickers)"
                + (f" + {len(ranked)-1} fallbacks" if len(ranked) > 1 else "")
            )
        else:
            print(f"  {metric_name}: NO TAGS FOUND")

    return chains


def write_toml(chains: dict[str, list[str]]) -> None:
    """Write the tag map to data/xbrl_map.toml."""
    instant_set = set(INSTANT_METRICS.keys())
    path = Path("data/xbrl_map.toml")

    lines = [
        "# XBRL tag fallback chains — derived from observed SEC EDGAR companyfacts data.",
        f"# Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d')} from: {', '.join(REFERENCE_TICKERS)}",
        "# Each metric lists tags in priority order. First match wins.",
        "",
    ]

    # Flow metrics
    lines.append("[flow]")
    lines.append("")
    for metric in FLOW_METRICS:
        tags = chains.get(metric, [])
        tag_list = ", ".join(f'"{t}"' for t in tags)
        lines.append(f"{metric} = [{tag_list}]")
    lines.append("")

    # Instant metrics
    lines.append("[instant]")
    lines.append("")
    for metric in INSTANT_METRICS:
        tags = chains.get(metric, [])
        tag_list = ", ".join(f'"{t}"' for t in tags)
        lines.append(f"{metric} = [{tag_list}]")
    lines.append("")

    path.write_text("\n".join(lines))
    print(f"\nWrote {path}")


def main_discover():
    """Run discovery on 5 reference tickers and build the tag map."""
    report, all_facts = discover_reference_tickers()

    print("=== Building fallback chains ===\n")
    chains = build_fallback_chains(report)

    print("\n=== Writing xbrl_map.toml ===")
    write_toml(chains)

    return report, chains


def main_coverage():
    """Run the tag map across the full universe and report gaps."""
    import csv
    import tomllib

    with open("data/xbrl_map.toml", "rb") as f:
        tag_map = tomllib.load(f)

    cik_map = load_cik_map()
    user_agent = get_secrets().sec_user_agent

    with open("data/tickers.csv") as f:
        tickers = [row["symbol"] for row in csv.DictReader(f)]

    print(f"=== Coverage check: {len(tickers)} tickers ===\n")

    # Fetch all companyfacts (cached where available)
    all_facts: dict[str, dict] = {}
    for i, symbol in enumerate(tickers, 1):
        cik = cik_map.get(symbol)
        if not cik:
            print(f"  [{i}/{len(tickers)}] {symbol}: NO CIK")
            continue
        facts = fetch_companyfacts(cik, symbol, user_agent)
        if facts:
            all_facts[symbol] = facts

    print(f"\nLoaded {len(all_facts)} / {len(tickers)} tickers\n")

    # Check coverage
    gaps: list[tuple[str, str]] = []
    metric_gap_count: dict[str, int] = defaultdict(int)
    ticker_gap_count: dict[str, int] = defaultdict(int)

    all_metrics_flat: dict[str, tuple[list[str], bool]] = {}
    for metric, tags in tag_map.get("flow", {}).items():
        all_metrics_flat[metric] = (tags, False)
    for metric, tags in tag_map.get("instant", {}).items():
        all_metrics_flat[metric] = (tags, True)

    for symbol, facts in sorted(all_facts.items()):
        us_gaap = facts.get("facts", {}).get("us-gaap", {})
        for metric, (tag_chain, is_instant) in all_metrics_flat.items():
            resolved = False
            for tag in tag_chain:
                if tag in us_gaap:
                    units = us_gaap[tag].get("units", {})
                    has_data = False
                    for unit_key, entries in units.items():
                        if is_instant:
                            has_data = any("start" not in e for e in entries)
                        else:
                            for e in entries:
                                if "start" in e:
                                    days = (
                                        datetime.strptime(e["end"], "%Y-%m-%d")
                                        - datetime.strptime(e["start"], "%Y-%m-%d")
                                    ).days
                                    if 80 <= days <= 100 or 350 <= days <= 380:
                                        has_data = True
                                        break
                        if has_data:
                            break
                    if has_data:
                        resolved = True
                        break
            if not resolved:
                gaps.append((symbol, metric))
                metric_gap_count[metric] += 1
                ticker_gap_count[symbol] += 1

    # Report
    print("=== Coverage Report ===\n")
    total_pairs = len(all_facts) * len(all_metrics_flat)
    print(f"Total ticker/metric pairs: {total_pairs}")
    print(f"Resolved: {total_pairs - len(gaps)}")
    print(f"Gaps: {len(gaps)}")
    print(f"Coverage: {(total_pairs - len(gaps)) / total_pairs * 100:.1f}%\n")

    print("--- Gaps by metric ---")
    for metric in sorted(all_metrics_flat.keys()):
        count = metric_gap_count.get(metric, 0)
        pct = count / len(all_facts) * 100
        marker = " <<<" if pct > 50 else ""
        print(f"  {metric}: {count} gaps ({pct:.0f}%){marker}")

    print("\n--- Tickers with most gaps ---")
    for symbol, count in sorted(ticker_gap_count.items(), key=lambda x: -x[1]):
        if count >= 3:
            print(f"  {symbol}: {count} missing metrics")

    print("\n--- Full gap list ---")
    for symbol, metric in sorted(gaps):
        print(f"  {symbol} / {metric}")

    # Write gap report to file
    report_path = Path("data/xbrl_coverage_report.txt")
    with open(report_path, "w") as f:
        f.write(f"XBRL Coverage Report — {datetime.now(timezone.utc).strftime('%Y-%m-%d')}\n")
        f.write(f"Tickers: {len(all_facts)} | Metrics: {len(all_metrics_flat)}\n")
        f.write(f"Total pairs: {total_pairs} | Resolved: {total_pairs - len(gaps)} | Gaps: {len(gaps)}\n")
        f.write(f"Coverage: {(total_pairs - len(gaps)) / total_pairs * 100:.1f}%\n\n")
        f.write("Gaps by metric:\n")
        for metric in sorted(all_metrics_flat.keys()):
            count = metric_gap_count.get(metric, 0)
            f.write(f"  {metric}: {count}/{len(all_facts)}\n")
        f.write("\nFull gap list:\n")
        for symbol, metric in sorted(gaps):
            f.write(f"  {symbol} / {metric}\n")

    print(f"\nWrote {report_path}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "coverage":
        main_coverage()
    else:
        main_discover()

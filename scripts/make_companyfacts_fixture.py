"""Trim a saved companyfacts payload to a small test fixture.

Keeps only the tags named in data/xbrl_map.toml and only facts ending on or
after a cutoff, so the fixture stays small enough to commit while remaining a
real EDGAR payload (no values are altered).

    uv run python scripts/make_companyfacts_fixture.py AAPL 2022-01-01
"""

import json
import sys
import tomllib
from pathlib import Path


def main(symbol: str, cutoff: str) -> None:
    xmap = tomllib.loads(Path("data/xbrl_map.toml").read_text())
    tags = {t for section in ("flow", "instant") for chain in xmap[section].values() for t in chain}
    payload = json.loads(Path(f"data/raw/companyfacts/{symbol}.json").read_text())

    gaap = {}
    for tag, body in payload["facts"]["us-gaap"].items():
        if tag not in tags:
            continue
        units = {
            unit: kept
            for unit, facts in body["units"].items()
            if (kept := [f for f in facts if f["end"] >= cutoff])
        }
        if units:
            gaap[tag] = {"units": units}

    out = {"cik": payload["cik"], "entityName": payload["entityName"], "facts": {"us-gaap": gaap}}
    path = Path(f"tests/fixtures/companyfacts_{symbol}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, separators=(",", ":")))
    print(f"{path}: {path.stat().st_size // 1024} KB, {len(gaap)} tags")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

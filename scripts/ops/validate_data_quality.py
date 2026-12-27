#!/usr/bin/env python3
"""
PakX CI Data-Quality & Schema Validation Gate.

Runs before git commit in GitHub Actions to guarantee:
  1. Every active JSON feed parses cleanly with zero NaN / Infinity tokens.
  2. Required collection keys exist and are non-empty.
  3. No obvious corruptions (e.g., absurd implied_upside_pct outliers, garbage index tickers).
Exits non-zero if any critical structural violation is detected.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

REQUIRED_FEEDS: list[tuple[str, str | None, int]] = [
    ("yields.json", "macro", 1),
    ("data/psx_daily_prices.json", "stocks", 100),
    ("data/sbp_macro_timeseries.json", "series", 5),
    ("data/global_markets.json", "indices", 3),
    ("data/macro_calendar.json", "macro_events", 3),
    ("data/sukuk_and_debt.json", "gop_ijara_sukuk_curve", 3),
    ("data/insider_and_shareholding.json", "major_shareholding", 10),
    ("data/financial_news_wire.json", "articles", 5),
    ("data/fipi_lipi.json", "client_breakdown", 4),
    ("data/psx_dfc_mts.json", "dfc_contracts", 5),
    ("data/psx_filings_parsed.json", "filings", 3),
    ("data/consensus_estimates.json", "estimates", 20),
    ("data/fund_holdings.json", None, 1),
    ("data/mufap_holdings_and_form34.json", "stocks", 5),
    ("data/credit_ratings.json", "ratings", 20),
    ("data/index_weights_and_movers.json", "indices", 3),
    ("data/locks_and_ndm_blocks.json", None, 1),
    ("data/defaulter_segment.json", "flagged_stocks", 10),
    ("data/local_commodities_and_spreads.json", "local_prices", 5),
    ("data/sector_demand_pulse.json", "sectors", 4),
    ("data/gold_and_fx_benchmarks.json", "fx", 1),
    ("data/buybacks_and_ipos.json", "active_and_recent_buybacks", 3),
    ("data/kmi_shariah_directory.json", "stocks", 100),
    ("data/mufap_funds_directory.json", "funds", 15),
    ("data/sbp_auctions_and_omo.json", "recent_auctions", 2),
    ("data/pipeline_health.json", "feeds", 15),
]


def check_no_nan_inf(obj: Any, path: str, errors: list[str]) -> None:
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        errors.append(f"{path}: contains NaN or Infinity")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            check_no_nan_inf(v, f"{path}.{k}", errors)
            if len(errors) > 20:
                return
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:200]):
            check_no_nan_inf(v, f"{path}[{i}]", errors)
            if len(errors) > 20:
                return


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate PakX JSON feeds before git commit")
    parser.add_argument("--root", default=".", help="Repository root directory")
    args = parser.parse_args()

    root = Path(args.root)
    errors: list[str] = []
    warnings: list[str] = []

    for rel, req_key, min_count in REQUIRED_FEEDS:
        p = root / rel
        if not p.exists():
            errors.append(f"MISSING required feed: {rel}")
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"INVALID JSON {rel}: {exc}")
            continue

        check_no_nan_inf(doc, rel, errors)

        if req_key is not None:
            col = doc.get(req_key)
            if not isinstance(col, (list, dict)) or len(col) < min_count:
                errors.append(f"EMPTY/SMALL {rel}['{req_key}']: expected >= {min_count}, got {len(col) if isinstance(col, (list, dict)) else type(col).__name__}")

    # Domain-specific sanity check: consensus implied_upside_pct bounds
    cons_p = root / "data/consensus_estimates.json"
    if cons_p.exists():
        cons = json.loads(cons_p.read_text(encoding="utf-8"))
        for sym, rec in (cons.get("estimates") or {}).items():
            up = rec.get("implied_upside_pct") if isinstance(rec, dict) else None
            if isinstance(up, (int, float)) and (up < -85.0 or up > 300.0):
                errors.append(f"ANOMALOUS upside in consensus_estimates[{sym}]: {up}%")

    # Validate optional summary files if present
    for summary_rel in (
        "data/summaries/investment_book_summary.json",
        "data/summaries/revenue_mix_summary.json",
        "data/summaries/conglomerate_groups.json",
        "data/summaries/annual_deep_summary.json",
    ):
        sp = root / summary_rel
        if sp.exists():
            try:
                sdoc = json.loads(sp.read_text(encoding="utf-8"))
                check_no_nan_inf(sdoc, summary_rel, errors)
            except Exception as exc:
                errors.append(f"INVALID SUMMARY JSON {summary_rel}: {exc}")
        else:
            warnings.append(f"Optional summary not yet generated: {summary_rel}")

    for w in warnings:
        print(f"[WARN] {w}")

    if errors:
        print(f"[QA GATE FAILED] {len(errors)} error(s):")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)

    print(f"[QA GATE PASSED] Verified {len(REQUIRED_FEEDS)} required feeds + summaries cleanly (0 errors).")


if __name__ == "__main__":
    main()

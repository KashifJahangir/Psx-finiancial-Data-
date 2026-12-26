#!/usr/bin/env python3
"""
PakX CI Data Freshness & Anomaly Watchdog.

Audits every static JSON data feed in `data/` (plus root `yields.json`), verifies
non-empty collections, real market date (`as_of_date` / `market_date`) staleness,
and fallback/seed `data_mode` degradation, writing `data/pipeline_health.json` so
the Android app displays transparent live vs. degraded feed diagnostics.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
from typing import Any

FEED_SPECS = [
    ("yields.json", None, 7),
    ("psx_daily_prices.json", "stocks", 5),
    ("fipi_lipi.json", "client_breakdown", 5),
    ("global_markets.json", "indices", 5),
    ("macro_calendar.json", "macro_events", 14),
    ("sukuk_and_debt.json", "gop_ijara_sukuk_curve", 14),
    ("insider_and_shareholding.json", "insider_transactions", 10),
    ("financial_news_wire.json", "articles", 5),
    ("sbp_macro_timeseries.json", "series", 30),
    ("mufap_holdings_and_form34.json", "stocks", 45),
    ("psx_dfc_mts.json", "dfc_contracts", 5),
    ("psx_filings_parsed.json", "filings", 5),
    ("consensus_estimates.json", "estimates", 14),
    ("index_weights_and_movers.json", "indices", 5),
    ("locks_and_ndm_blocks.json", None, 5),
    ("defaulter_segment.json", "flagged_stocks", 14),
    ("local_commodities_and_spreads.json", "local_prices", 7),
    ("sector_demand_pulse.json", "sectors", 35),
    ("gold_and_fx_benchmarks.json", "fx", 5),
    ("buybacks_and_ipos.json", "active_and_recent_buybacks", 14),
    ("kmi_shariah_directory.json", "stocks", 14),
    ("mufap_funds_directory.json", "funds", 7),
    ("sbp_auctions_and_omo.json", "recent_auctions", 14),
]

DEGRADED_MODE_TOKENS = ("FALLBACK", "SEED", "OFFLINE", "MOCK")


def parse_iso_utc(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    s = raw.strip().replace("Z", "+00:00")
    for candidate in (s, f"{s}T00:00:00+00:00"):
        try:
            parsed = dt.datetime.fromisoformat(candidate)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    for fmt in ("%d-%b-%Y", "%d/%m/%Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    return None


def resolve_feed_path(assets_dir: Path, filename: str) -> Path:
    direct = assets_dir / filename
    if direct.exists():
        return direct
    if filename == "yields.json":
        root_candidate = assets_dir.parent / "yields.json"
        if root_candidate.exists():
            return root_candidate
    return direct


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit PakX JSON feeds and write pipeline_health.json")
    parser.add_argument("--assets-dir", default="data")
    args = parser.parse_args()

    assets_dir = Path(args.assets_dir)
    now = dt.datetime.now(dt.timezone.utc)

    feeds_report: dict[str, Any] = {}
    stale_feeds: list[str] = []
    degraded_feeds: list[str] = []
    broken_feeds: list[str] = []

    for filename, collection_key, max_age_days in FEED_SPECS:
        path = resolve_feed_path(assets_dir, filename)
        if not path.exists():
            broken_feeds.append(filename)
            feeds_report[filename] = {"status": "MISSING", "records": 0}
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            broken_feeds.append(filename)
            feeds_report[filename] = {"status": "INVALID_JSON", "error": str(exc)}
            continue

        count = 1
        if collection_key:
            col = doc.get(collection_key)
            count = len(col) if isinstance(col, (list, dict)) else 0

        ts_raw = doc.get("updated_at_utc") or doc.get("last_updated_utc") or ""
        ts = parse_iso_utc(str(ts_raw))
        as_of_raw = doc.get("as_of_date") or doc.get("market_date") or ""
        as_of_ts = parse_iso_utc(str(as_of_raw))

        # Use the older of updated_at_utc and as_of_date so fallback rewrites cannot mask stale data
        effective_ts = ts
        if as_of_ts and (effective_ts is None or as_of_ts < effective_ts):
            effective_ts = as_of_ts

        age_days = round((now - effective_ts).total_seconds() / 86400.0, 2) if effective_ts else None
        data_mode = str(doc.get("data_mode") or "STANDARD")
        is_fallback_mode = any(tok in data_mode.upper() for tok in DEGRADED_MODE_TOKENS)
        is_stale = age_days is not None and age_days > max_age_days

        if count == 0:
            broken_feeds.append(filename)
            status = "EMPTY"
        elif is_fallback_mode:
            degraded_feeds.append(filename)
            if is_stale:
                stale_feeds.append(filename)
            status = "DEGRADED"
        elif is_stale:
            stale_feeds.append(filename)
            status = "STALE"
        else:
            status = "HEALTHY"

        entry: dict[str, Any] = {
            "status": status,
            "records": count,
            "data_mode": data_mode,
            "updated_at_utc": ts_raw,
            "age_days": age_days,
        }
        if as_of_raw:
            entry["as_of_date"] = as_of_raw
        feeds_report[filename] = entry

    overall = (
        "ERROR"
        if broken_feeds
        else ("DEGRADED" if (stale_feeds or degraded_feeds) else "HEALTHY")
    )
    health = {
        "updated_at_utc": now.isoformat(),
        "overall_status": overall,
        "healthy_count": sum(1 for v in feeds_report.values() if v.get("status") == "HEALTHY"),
        "total_feeds": len(FEED_SPECS),
        "stale_feeds": stale_feeds,
        "degraded_feeds": degraded_feeds,
        "broken_feeds": broken_feeds,
        "feeds": feeds_report,
    }

    out_path = assets_dir / "pipeline_health.json"
    out_path.write_text(json.dumps(health, indent=2), encoding="utf-8")
    print(
        f"Wrote {out_path} (overall={overall}, healthy={health['healthy_count']}/{health['total_feeds']}, "
        f"degraded={len(degraded_feeds)}, stale={len(stale_feeds)}, broken={len(broken_feeds)})"
    )


if __name__ == "__main__":
    main()

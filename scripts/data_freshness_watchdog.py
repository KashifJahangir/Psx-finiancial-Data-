#!/usr/bin/env python3
"""
PakX CI Data Freshness & Anomaly Watchdog.

Audits every static JSON data feed in `app/src/main/assets/`, verifies non-empty
collections and timestamp staleness, and writes `pipeline_health.json` so the
Android app can display transparent live vs. stale feed diagnostics.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
from typing import Any

FEED_SPECS = [
    ("yields.json", None, 7),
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
]


def parse_iso_utc(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(s)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit PakX JSON feeds and write pipeline_health.json")
    parser.add_argument("--assets-dir", default="app/src/main/assets")
    args = parser.parse_args()

    assets_dir = Path(args.assets_dir)
    now = dt.datetime.now(dt.timezone.utc)

    feeds_report: dict[str, Any] = {}
    stale_feeds: list[str] = []
    broken_feeds: list[str] = []

    for filename, collection_key, max_age_days in FEED_SPECS:
        path = assets_dir / filename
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
        age_days = round((now - ts).total_seconds() / 86400.0, 2) if ts else None

        is_stale = age_days is not None and age_days > max_age_days
        if count == 0:
            broken_feeds.append(filename)
            status = "EMPTY"
        elif is_stale:
            stale_feeds.append(filename)
            status = "STALE"
        else:
            status = "HEALTHY"

        feeds_report[filename] = {
            "status": status,
            "records": count,
            "data_mode": doc.get("data_mode") or "STANDARD",
            "updated_at_utc": ts_raw,
            "age_days": age_days,
        }

    overall = "ERROR" if broken_feeds else ("DEGRADED" if stale_feeds else "HEALTHY")
    health = {
        "updated_at_utc": now.isoformat(),
        "overall_status": overall,
        "healthy_count": sum(1 for v in feeds_report.values() if v.get("status") == "HEALTHY"),
        "total_feeds": len(FEED_SPECS),
        "stale_feeds": stale_feeds,
        "broken_feeds": broken_feeds,
        "feeds": feeds_report,
    }

    out_path = assets_dir / "pipeline_health.json"
    out_path.write_text(json.dumps(health, indent=2), encoding="utf-8")
    print(
        f"Wrote {out_path} (overall={overall}, healthy={health['healthy_count']}/{health['total_feeds']}, "
        f"stale={len(stale_feeds)}, broken={len(broken_feeds)})"
    )


if __name__ == "__main__":
    main()

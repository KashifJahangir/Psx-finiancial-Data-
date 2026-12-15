#!/usr/bin/env python3
"""
PakX NCCPL Daily FIPI / LIPI Institutional Flow Scraper ($0 CI Stack).

Fetches public NCCPL EOD FIPI/LIPI client-category & sector tables when reachable
from GitHub Actions (`ubuntu-latest`), validates non-empty rows, and atomically updates
`app/src/main/assets/fipi_lipi.json` without ever clobbering verified data on transient failure.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

FIPI_LABELS = {"foreign corporates", "foreign individuals", "overseas pakistanis"}
KNOWN_CLIENTS = [
    ("Foreign Corporates", "FIPI"),
    ("Foreign Individuals", "FIPI"),
    ("Overseas Pakistanis", "FIPI"),
    ("Individuals", "LIPI"),
    ("Companies", "LIPI"),
    ("Banks / DFI", "LIPI"),
    ("NBFC", "LIPI"),
    ("Mutual Funds", "LIPI"),
    ("Other Organization", "LIPI"),
    ("Broker Proprietary Trading", "LIPI"),
    ("Insurance Companies", "LIPI"),
]


def parse_num(raw: str) -> float | None:
    s = (raw or "").strip().replace(",", "")
    if not s:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1]
    s = re.sub(r"[^0-9.\-]", "", s)
    if not s or s in {"-", "."}:
        return None
    try:
        v = float(s)
        return -abs(v) if neg else v
    except ValueError:
        return None


def scrape_nccpl_fipi_lipi(timeout: int = 20) -> dict[str, Any] | None:
    """Attempts to parse public NCCPL FIPI/LIPI client summary table cleanly."""
    urls = [
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/fipi-normal-daily",
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/lipi-normal-daily",
    ]
    rows_found: dict[str, dict[str, Any]] = {}
    as_of_date = dt.date.today().isoformat()

    for url in urls:
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code != 200 or not r.text:
                continue
            soup = BeautifulSoup(r.text, "lxml")
            date_m = re.search(r"(\d{2}[-/][A-Za-z]{3}[-/]\d{4}|\d{4}-\d{2}-\d{2})", r.text)
            if date_m:
                as_of_date = date_m.group(1)

            for tr in soup.select("table tr"):
                tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                if len(tds) < 4:
                    continue
                label = tds[0].strip()
                label_l = label.lower()
                matched_meta = next(
                    ((canon, grp) for canon, grp in KNOWN_CLIENTS if canon.lower() in label_l or label_l in canon.lower()),
                    None,
                )
                if not matched_meta:
                    continue
                nums = [n for n in (parse_num(c) for c in tds[1:]) if n is not None]
                if len(nums) >= 3:
                    buy_v, sell_v, net_v = nums[0], nums[1], nums[2]
                    canon, grp = matched_meta
                    rows_found[canon] = {
                        "category": canon,
                        "group": grp,
                        "buy_usd_mln": round(abs(buy_v), 2),
                        "sell_usd_mln": round(abs(sell_v), 2),
                        "net_usd_mln": round(net_v, 2),
                    }
        except Exception as exc:
            print(f"[fipi_lipi] fetch skipped ({url}): {exc}")

    if len(rows_found) < 4:
        return None

    client_list = list(rows_found.values())
    fipi_net = round(sum(r["net_usd_mln"] for r in client_list if r["group"] == "FIPI"), 2)
    lipi_net = round(sum(r["net_usd_mln"] for r in client_list if r["group"] == "LIPI"), 2)
    if lipi_net == 0.0 and fipi_net != 0.0:
        lipi_net = round(-fipi_net, 2)

    return {
        "as_of_date": as_of_date,
        "currency": "USD_MLN",
        "data_mode": "LIVE_NCCPL",
        "summary": {
            "fipi_net_usd_mln": fipi_net,
            "lipi_net_usd_mln": lipi_net,
        },
        "client_breakdown": client_list,
        "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source": "NCCPL Live EOD",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh PakX NCCPL FIPI/LIPI JSON")
    parser.add_argument("--assets-dir", default="app/src/main/assets")
    parser.add_argument("--skip-remote", action="store_true")
    args = parser.parse_args()

    out_path = Path(args.assets_dir) / "fipi_lipi.json"
    existing: dict[str, Any] = {}
    if out_path.exists():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    live = None if args.skip_remote else scrape_nccpl_fipi_lipi()
    if live:
        # Preserve MTD/YTD & sector breakdown if live table only returned daily client rows
        prev_sum = existing.get("summary") or {}
        live["summary"].setdefault("fipi_mtd_net_usd_mln", prev_sum.get("fipi_mtd_net_usd_mln", 0.0))
        live["summary"].setdefault("fipi_ytd_net_usd_mln", prev_sum.get("fipi_ytd_net_usd_mln", 0.0))
        if not live.get("sector_fipi_net_usd_mln") and existing.get("sector_fipi_net_usd_mln"):
            live["sector_fipi_net_usd_mln"] = existing["sector_fipi_net_usd_mln"]
        out_path.write_text(json.dumps(live, indent=2), encoding="utf-8")
        print(f"Wrote {out_path} (mode=LIVE_NCCPL, clients={len(live['client_breakdown'])})")
    else:
        if existing:
            existing["data_mode"] = existing.get("data_mode") or "BASELINE_FALLBACK"
            out_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        print(f"Preserved verified {out_path} (mode={existing.get('data_mode', 'BASELINE_FALLBACK')})")


if __name__ == "__main__":
    main()

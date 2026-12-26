#!/usr/bin/env python3
"""
PakX NCCPL Daily FIPI / LIPI Institutional Flow Scraper ($0 CI Stack).

Fetches public NCCPL EOD FIPI/LIPI client-category & sector tables when reachable,
validates non-empty rows, and atomically updates `data/fipi_lipi.json` without
masking stale fallbacks as freshly updated live data.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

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

SECTOR_RE = re.compile(
    r"Commercial\s+Banks|Oil\s*&\s*Gas|Fertilizer|Cement|Power|Technology|Textile|Food|Chemical|Automobile|Pharmaceutical",
    re.I,
)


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


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def scrape_nccpl_fipi_lipi(timeout: int = 20) -> dict[str, Any] | None:
    """Attempts to parse public NCCPL FIPI/LIPI client & sector summary tables cleanly."""
    urls = [
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/fipi-normal-daily",
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/lipi-normal-daily",
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/fipi-lipi-daily",
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi",
    ]
    rows_found: dict[str, dict[str, Any]] = {}
    sector_rows: dict[str, float] = {}
    as_of_date = dt.date.today().isoformat()

    for url in urls:
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout, verify=False)
            if r.status_code != 200 or not r.text:
                print(f"[fipi_lipi] HTTP {r.status_code} from {url}")
                continue
            soup = BeautifulSoup(r.text, "lxml")
            date_m = re.search(r"(\d{2}[-/][A-Za-z]{3}[-/]\d{4}|\d{4}-\d{2}-\d{2})", r.text)
            if date_m:
                as_of_date = date_m.group(1)

            for tr in soup.select("table tr"):
                tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
                if len(tds) < 4:
                    continue
                label = tds[0].strip()
                label_l = label.lower()
                nums = [n for n in (parse_num(c) for c in tds[1:]) if n is not None]
                if len(nums) < 3:
                    continue

                matched_meta = next(
                    ((canon, grp) for canon, grp in KNOWN_CLIENTS if canon.lower() in label_l or label_l in canon.lower()),
                    None,
                )
                if matched_meta:
                    buy_v, sell_v, net_v = nums[0], nums[1], nums[2]
                    canon, grp = matched_meta
                    rows_found[canon] = {
                        "category": canon,
                        "group": grp,
                        "buy_usd_mln": round(abs(buy_v), 2),
                        "sell_usd_mln": round(abs(sell_v), 2),
                        "net_usd_mln": round(net_v, 2),
                    }
                elif SECTOR_RE.search(label):
                    sector_rows[label] = round(nums[-1], 2)
        except Exception as exc:
            print(f"[fipi_lipi] fetch failed ({url}): {exc}")

    if len(rows_found) < 4:
        return None

    client_list = list(rows_found.values())
    fipi_net = round(sum(r["net_usd_mln"] for r in client_list if r["group"] == "FIPI"), 2)
    lipi_net = round(sum(r["net_usd_mln"] for r in client_list if r["group"] == "LIPI"), 2)
    if lipi_net == 0.0 and fipi_net != 0.0:
        lipi_net = round(-fipi_net, 2)

    payload: dict[str, Any] = {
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
    if sector_rows:
        payload["sector_fipi_net_usd_mln"] = [
            {"sector": sec, "net_usd_mln": val} for sec, val in sector_rows.items()
        ]
    return payload


def scrape_nccpl_with_playwright(timeout_ms: int = 30000) -> dict[str, Any] | None:
    """Optional Playwright fallback for JS-rendered NCCPL FIPI/LIPI tables."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    urls = [
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/fipi-normal-daily",
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/lipi-normal-daily",
    ]
    rows_found: dict[str, dict[str, Any]] = {}
    sector_rows: dict[str, float] = {}
    as_of_date = dt.date.today().isoformat()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(user_agent=HEADERS["User-Agent"])
            for url in urls:
                try:
                    page.goto(url, wait_until="networkidle", timeout=timeout_ms)
                    html = page.content()
                    soup = BeautifulSoup(html, "lxml")
                    date_m = re.search(r"(\d{2}[-/][A-Za-z]{3}[-/]\d{4}|\d{4}-\d{2}-\d{2})", html)
                    if date_m:
                        as_of_date = date_m.group(1)
                    for tr in soup.select("table tr"):
                        tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
                        if len(tds) < 4:
                            continue
                        label = tds[0].strip()
                        label_l = label.lower()
                        nums = [n for n in (parse_num(c) for c in tds[1:]) if n is not None]
                        if len(nums) < 3:
                            continue
                        matched_meta = next(
                            ((canon, grp) for canon, grp in KNOWN_CLIENTS if canon.lower() in label_l or label_l in canon.lower()),
                            None,
                        )
                        if matched_meta:
                            canon, grp = matched_meta
                            rows_found[canon] = {
                                "category": canon,
                                "group": grp,
                                "buy_usd_mln": round(abs(nums[0]), 2),
                                "sell_usd_mln": round(abs(nums[1]), 2),
                                "net_usd_mln": round(nums[2], 2),
                            }
                        elif SECTOR_RE.search(label):
                            sector_rows[label] = round(nums[-1], 2)
                except Exception as exc:
                    print(f"[fipi_lipi] Playwright fetch warning ({url}): {exc}")
            browser.close()
    except Exception as exc:
        print(f"[fipi_lipi] Playwright runtime skipped: {exc}")
        return None

    if len(rows_found) < 4:
        return None

    client_list = list(rows_found.values())
    fipi_net = round(sum(r["net_usd_mln"] for r in client_list if r["group"] == "FIPI"), 2)
    lipi_net = round(sum(r["net_usd_mln"] for r in client_list if r["group"] == "LIPI"), 2)
    if lipi_net == 0.0 and fipi_net != 0.0:
        lipi_net = round(-fipi_net, 2)

    payload: dict[str, Any] = {
        "as_of_date": as_of_date,
        "currency": "USD_MLN",
        "data_mode": "LIVE_NCCPL_BROWSER",
        "summary": {
            "fipi_net_usd_mln": fipi_net,
            "lipi_net_usd_mln": lipi_net,
        },
        "client_breakdown": client_list,
        "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source": "NCCPL Live EOD (Browser)",
    }
    if sector_rows:
        payload["sector_fipi_net_usd_mln"] = [
            {"sector": sec, "net_usd_mln": val} for sec, val in sector_rows.items()
        ]
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh PakX NCCPL FIPI/LIPI JSON")
    parser.add_argument("--assets-dir", default="data")
    parser.add_argument("--skip-remote", action="store_true")
    parser.add_argument("--use-playwright", action="store_true", help="Fallback to Playwright if HTTP scrape yields <4 rows")
    args = parser.parse_args()

    out_path = Path(args.assets_dir) / "fipi_lipi.json"
    existing: dict[str, Any] = {}
    if out_path.exists():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    live = None if args.skip_remote else scrape_nccpl_fipi_lipi()
    if live is None and not args.skip_remote and args.use_playwright:
        live = scrape_nccpl_with_playwright()
    if live:
        prev_sum = existing.get("summary") or {}
        live["summary"].setdefault("fipi_mtd_net_usd_mln", prev_sum.get("fipi_mtd_net_usd_mln", 0.0))
        live["summary"].setdefault("fipi_ytd_net_usd_mln", prev_sum.get("fipi_ytd_net_usd_mln", 0.0))
        if not live.get("sector_fipi_net_usd_mln") and existing.get("sector_fipi_net_usd_mln"):
            live["sector_fipi_net_usd_mln"] = existing["sector_fipi_net_usd_mln"]
        atomic_write_json(out_path, live)
        print(f"Wrote {out_path} (mode={live['data_mode']}, clients={len(live['client_breakdown'])})")
    else:
        if existing:
            # Keep original updated_at_utc & as_of_date intact so watchdog accurately reports staleness
            existing["data_mode"] = "BASELINE_FALLBACK"
            existing["last_checked_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
            atomic_write_json(out_path, existing)
        print(f"Preserved {out_path} in BASELINE_FALLBACK (as_of_date={existing.get('as_of_date')})")


if __name__ == "__main__":
    main()

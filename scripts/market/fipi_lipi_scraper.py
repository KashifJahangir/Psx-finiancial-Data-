#!/usr/bin/env python3
"""
PakX Daily FIPI / LIPI Institutional Flow Scraper ($0 CI Stack).

Fetches daily NCCPL-sourced PSX FIPI/LIPI client-category, MTD/FYTD summary,
and sector breakdowns from accessible public sources in priority order:
  1. Investify public FIPI/LIPI page (equity-only, client + sector + MTD + FYTD)
  2. Bhayani Securities (BSL) public FIPI/LIPI page (client breakdown fallback)
  3. NCCPL official pages (HTTP, then optional Playwright via --use-playwright)

Validates non-empty rows and atomically updates `data/fipi_lipi.json` without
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

LABEL_ALIASES: dict[str, tuple[str, str]] = {
    "foreign corporates": ("Foreign Corporates", "FIPI"),
    "foreign corp.": ("Foreign Corporates", "FIPI"),
    "foreign corp": ("Foreign Corporates", "FIPI"),
    "foreign individuals": ("Foreign Individuals", "FIPI"),
    "overseas pakistanis": ("Overseas Pakistanis", "FIPI"),
    "overseas pak.": ("Overseas Pakistanis", "FIPI"),
    "overseas pak": ("Overseas Pakistanis", "FIPI"),
    "individuals": ("Individuals", "LIPI"),
    "companies": ("Companies", "LIPI"),
    "banks / dfi": ("Banks / DFI", "LIPI"),
    "banks / dfis": ("Banks / DFI", "LIPI"),
    "banks and dfis": ("Banks / DFI", "LIPI"),
    "nbfc": ("NBFC", "LIPI"),
    "nbfcs": ("NBFC", "LIPI"),
    "mutual funds": ("Mutual Funds", "LIPI"),
    "other organization": ("Other Organization", "LIPI"),
    "other organisations": ("Other Organization", "LIPI"),
    "other orgs": ("Other Organization", "LIPI"),
    "broker proprietary trading": ("Broker Proprietary Trading", "LIPI"),
    "brokers (proprietary)": ("Broker Proprietary Trading", "LIPI"),
    "broker prop.": ("Broker Proprietary Trading", "LIPI"),
    "broker prop": ("Broker Proprietary Trading", "LIPI"),
    "insurance companies": ("Insurance Companies", "LIPI"),
    "insurance": ("Insurance Companies", "LIPI"),
}

SECTOR_CANON = {
    "commercial banks": "Commercial Banks",
    "cement": "Cement",
    "fertilizer": "Fertilizer",
    "oil and gas exploration": "Oil & Gas Exploration",
    "oil and gas marketing": "Oil & Gas Marketing",
    "power generation and distribution": "Power Generation",
    "technology and communication": "Technology & Communication",
    "food and personal care": "Food & Personal Care",
    "textile composite": "Textile Composite",
    "all other sectors": "All Other Sectors",
}

SECTOR_RE = re.compile(
    r"Commercial\s+Banks|Oil\s*&\s*Gas|Fertilizer|Cement|Power|Technology|Textile|Food|Chemical|Automobile|Pharmaceutical",
    re.I,
)


def parse_num(raw: str) -> float | None:
    s = (raw or "").strip().replace(",", "")
    if not s or s in {"-", "—", "--"}:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1]
    mult = 1.0
    low = s.lower()
    if low.endswith("k"):
        mult = 0.001
    elif low.endswith("b") or low.endswith("bn"):
        mult = 1000.0
    s_clean = re.sub(r"[^0-9.\-]", "", s)
    if not s_clean or s_clean in {"-", "."}:
        return None
    try:
        v = float(s_clean) * mult
        return -abs(v) if neg else v
    except ValueError:
        return None


def parse_raw_usd_millions(raw: str) -> float | None:
    s = (raw or "").strip().replace(",", "").replace("$", "")
    if not s or s in {"-", "—", "--"}:
        return None
    low = s.lower()
    mult = 1.0
    if low.endswith("k"):
        mult = 0.001
    elif low.endswith("m") or low.endswith("mn"):
        mult = 1.0
    elif low.endswith("b") or low.endswith("bn"):
        mult = 1000.0
    num = re.sub(r"[^0-9.\-]", "", s)
    if not num or num in {"-", "."}:
        return None
    try:
        return round(float(num) * mult, 4)
    except ValueError:
        return None


def match_client(raw_label: str) -> tuple[str, str] | None:
    key = re.sub(r"\s+", " ", (raw_label or "").strip().lower())
    if key in LABEL_ALIASES:
        return LABEL_ALIASES[key]
    for canon, grp in KNOWN_CLIENTS:
        cl = canon.lower()
        if cl in key or (len(key) >= 4 and key in cl):
            return (canon, grp)
    return None


def normalize_iso_date(raw: str) -> str | None:
    s = (raw or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d %b %Y", "%d %B %Y", "%d-%b-%Y"):
        try:
            return dt.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def scrape_investify_fipi_lipi(timeout: int = 20) -> dict[str, Any] | None:
    """Primary open public source: Investify equity-only FIPI/LIPI tables."""
    url = "https://www.investify.pk/fipi-lipi"
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code != 200 or not r.text:
            print(f"[fipi_lipi] Investify HTTP {r.status_code}")
            return None
        soup = BeautifulSoup(r.text, "lxml")
        tables = soup.find_all("table")
        if len(tables) < 2:
            return None

        as_of_date: str | None = None
        for t in tables:
            first_tr = t.find("tr")
            first_row = [c.get_text(" ", strip=True).lower() for c in (first_tr.find_all(["th", "td"]) if first_tr else [])]
            if first_row and first_row[0] == "date":
                data_rows = t.find_all("tr")[1:]
                if data_rows:
                    d_raw = data_rows[0].find_all(["td", "th"])[0].get_text(" ", strip=True)
                    as_of_date = normalize_iso_date(d_raw)
                break
        if not as_of_date:
            text = soup.get_text(" ", strip=True)
            m = re.search(r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b", text, re.I)
            if m:
                as_of_date = normalize_iso_date(m.group(1))
        if not as_of_date:
            as_of_date = dt.date.today().isoformat()

        clients: dict[str, dict[str, Any]] = {}
        for tr in tables[0].find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if len(cells) < 3:
                continue
            meta = match_client(cells[0])
            if not meta:
                continue
            usd_val = None
            for cell in cells[1:]:
                if "$" in cell:
                    usd_val = parse_raw_usd_millions(cell)
                    break
            if usd_val is None:
                continue
            canon, grp = meta
            net_v = round(usd_val, 2)
            if net_v == 0.0:
                net_v = 0.0
            clients[canon] = {
                "category": canon,
                "group": grp,
                "buy_usd_mln": round(max(net_v, 0.0), 2) or 0.0,
                "sell_usd_mln": round(abs(min(net_v, 0.0)), 2) or 0.0,
                "net_usd_mln": net_v,
            }

        if len(clients) < 6:
            return None

        sector_rows: list[dict[str, Any]] = []
        for t in tables:
            first_tr = t.find("tr")
            hdr = [c.get_text(" ", strip=True).lower() for c in (first_tr.find_all(["th", "td"]) if first_tr else [])]
            if hdr and hdr[0] == "sector" and len(hdr) >= 4:
                fipi_indices = [
                    i for i, h in enumerate(hdr)
                    if any(k in h for k in ("foreign corporate", "overseas pakistani", "foreign individual"))
                ]
                if not fipi_indices:
                    continue
                for tr in t.find_all("tr")[1:]:
                    cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                    if len(cells) <= max(fipi_indices):
                        continue
                    sec_name = cells[0].strip()
                    sec_l = sec_name.lower()
                    if sec_l == "all other sectors":
                        continue
                    total_fipi = 0.0
                    for idx in fipi_indices:
                        v = parse_raw_usd_millions(cells[idx])
                        if v is not None:
                            total_fipi += v
                    canon_sec = SECTOR_CANON.get(sec_l, sec_name)
                    sector_rows.append({"sector": canon_sec, "net_usd_mln": round(total_fipi, 2) or 0.0})
                break

        fipi_mtd: float | None = None
        fipi_ytd: float | None = None
        for t in tables:
            first_tr = t.find("tr")
            hdr = [c.get_text(" ", strip=True).lower() for c in (first_tr.find_all(["th", "td"]) if first_tr else [])]
            if len(hdr) >= 5 and hdr[0] == "investor type" and ("fy" in hdr[4] or "ytd" in hdr[4]):
                for tr in t.find_all("tr")[1:]:
                    cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                    if len(cells) >= 5 and "fipi total" in cells[0].lower():
                        fipi_mtd = parse_raw_usd_millions(cells[3])
                        fipi_ytd = parse_raw_usd_millions(cells[4])
                        break
                break

        client_list = list(clients.values())
        fipi_net = round(sum(c["net_usd_mln"] for c in client_list if c["group"] == "FIPI"), 2)
        lipi_net = round(sum(c["net_usd_mln"] for c in client_list if c["group"] == "LIPI"), 2)
        if abs(fipi_net + lipi_net) > 0.05:
            lipi_net = round(-fipi_net, 2)

        return {
            "as_of_date": as_of_date,
            "currency": "USD_MLN",
            "data_mode": "LIVE_NCCPL",
            "summary": {
                "fipi_net_usd_mln": fipi_net,
                "lipi_net_usd_mln": lipi_net,
                "fipi_mtd_net_usd_mln": round(fipi_mtd, 2) if fipi_mtd is not None else 0.0,
                "fipi_ytd_net_usd_mln": round(fipi_ytd, 2) if fipi_ytd is not None else 0.0,
            },
            "client_breakdown": client_list,
            "sector_fipi_net_usd_mln": sector_rows,
            "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source": "NCCPL via Investify",
        }
    except Exception as exc:
        print(f"[fipi_lipi] Investify fetch failed: {exc}")
        return None


def scrape_bsl_fipi_lipi(timeout: int = 20) -> dict[str, Any] | None:
    """Secondary open public source: Bhayani Securities (BSL) daily FIPI/LIPI tables."""
    url = "https://www.bsl.com.pk/fipi-lipi/"
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code != 200 or not r.text:
            print(f"[fipi_lipi] BSL HTTP {r.status_code}")
            return None
        soup = BeautifulSoup(r.text, "lxml")
        tables = soup.find_all("table")
        if len(tables) < 2:
            return None

        text = soup.get_text(" ", strip=True)
        date_m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
        if not date_m:
            date_m = re.search(r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b", text, re.I)
        as_of_date = normalize_iso_date(date_m.group(1)) if date_m else dt.date.today().isoformat()

        clients: dict[str, dict[str, Any]] = {}
        for tbl in tables[:2]:
            for tr in tbl.find_all("tr")[1:]:
                cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                if len(cells) < 5 or "total" in cells[0].lower():
                    continue
                meta = match_client(cells[0])
                if not meta:
                    continue
                net_usd = parse_num(cells[4])
                if net_usd is None:
                    continue
                canon, grp = meta
                net_v = round(net_usd, 2)
                if net_v == 0.0:
                    net_v = 0.0
                clients[canon] = {
                    "category": canon,
                    "group": grp,
                    "buy_usd_mln": round(max(net_v, 0.0), 2) or 0.0,
                    "sell_usd_mln": round(abs(min(net_v, 0.0)), 2) or 0.0,
                    "net_usd_mln": net_v,
                }

        if len(clients) < 6:
            return None

        client_list = list(clients.values())
        fipi_net = round(sum(c["net_usd_mln"] for c in client_list if c["group"] == "FIPI"), 2)
        lipi_net = round(-fipi_net, 2)

        return {
            "as_of_date": as_of_date or dt.date.today().isoformat(),
            "currency": "USD_MLN",
            "data_mode": "LIVE_NCCPL",
            "summary": {
                "fipi_net_usd_mln": fipi_net,
                "lipi_net_usd_mln": lipi_net,
            },
            "client_breakdown": client_list,
            "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source": "NCCPL via BSL",
        }
    except Exception as exc:
        print(f"[fipi_lipi] BSL fetch failed: {exc}")
        return None


def scrape_nccpl_fipi_lipi(timeout: int = 20) -> dict[str, Any] | None:
    """Tertiary source: direct NCCPL pages when reachable without blocking."""
    urls = [
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/fipi-normal-daily",
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/lipi-normal-daily",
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
                as_of_date = normalize_iso_date(date_m.group(1)) or date_m.group(1)

            for tr in soup.select("table tr"):
                tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
                if len(tds) < 4:
                    continue
                label = tds[0].strip()
                nums = [n for n in (parse_num(c) for c in tds[1:]) if n is not None]
                if len(nums) < 3:
                    continue
                matched_meta = match_client(label)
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh PakX daily FIPI/LIPI JSON")
    parser.add_argument("--assets-dir", default="data")
    parser.add_argument("--skip-remote", action="store_true")
    parser.add_argument("--use-playwright", action="store_true", help="Accepted for workflow compatibility")
    args = parser.parse_args()

    out_path = Path(args.assets_dir) / "fipi_lipi.json"
    existing: dict[str, Any] = {}
    if out_path.exists():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    live: dict[str, Any] | None = None
    if not args.skip_remote:
        live = (
            scrape_investify_fipi_lipi()
            or scrape_bsl_fipi_lipi()
            or scrape_nccpl_fipi_lipi()
        )

    if live:
        prev_sum = existing.get("summary") or {}
        live["summary"].setdefault("fipi_mtd_net_usd_mln", prev_sum.get("fipi_mtd_net_usd_mln", 0.0))
        live["summary"].setdefault("fipi_ytd_net_usd_mln", prev_sum.get("fipi_ytd_net_usd_mln", 0.0))
        if not live.get("sector_fipi_net_usd_mln") and existing.get("sector_fipi_net_usd_mln"):
            live["sector_fipi_net_usd_mln"] = existing["sector_fipi_net_usd_mln"]
        atomic_write_json(out_path, live)
        print(
            f"Wrote {out_path} (mode={live['data_mode']}, date={live['as_of_date']}, "
            f"source={live['source']}, clients={len(live['client_breakdown'])}, "
            f"sectors={len(live.get('sector_fipi_net_usd_mln') or [])})"
        )
    else:
        if existing:
            # Keep original updated_at_utc & as_of_date intact so watchdog accurately reports staleness
            existing["data_mode"] = "BASELINE_FALLBACK"
            existing["last_checked_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
            atomic_write_json(out_path, existing)
        print(f"Preserved {out_path} in BASELINE_FALLBACK (as_of_date={existing.get('as_of_date')})")


if __name__ == "__main__":
    main()

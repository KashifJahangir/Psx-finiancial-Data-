#!/usr/bin/env python3
"""
PakX PACRA & VIS Credit Ratings Scraper ($0 CI Stack).

Fetches public entity credit ratings from PACRA & VIS rating directories,
matches them cleanly against PSX listed issuers in PSX_All_Fundamentals.json,
merges verified baseline ratings, and writes `data/credit_ratings.json`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone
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
    "Accept-Language": "en-US,en;q=0.9",
}

BASELINE_RATINGS: dict[str, dict[str, str]] = {
    "MEBL": {"agency": "VIS", "long_term": "AAA", "short_term": "A-1+", "outlook": "Stable"},
    "HBL": {"agency": "VIS", "long_term": "AAA", "short_term": "A-1+", "outlook": "Stable"},
    "UBL": {"agency": "VIS", "long_term": "AAA", "short_term": "A-1+", "outlook": "Stable"},
    "MCB": {"agency": "PACRA", "long_term": "AAA", "short_term": "A1+", "outlook": "Stable"},
    "NBP": {"agency": "PACRA / VIS", "long_term": "AAA", "short_term": "A1+", "outlook": "Stable"},
    "ABL": {"agency": "PACRA", "long_term": "AAA", "short_term": "A1+", "outlook": "Stable"},
    "BAHL": {"agency": "PACRA", "long_term": "AAA", "short_term": "A1+", "outlook": "Stable"},
    "BAFL": {"agency": "PACRA", "long_term": "AAA", "short_term": "A1+", "outlook": "Stable"},
    "AKBL": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "FABL": {"agency": "PACRA / VIS", "long_term": "AA", "short_term": "A1+", "outlook": "Stable"},
    "BOP": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "HMB": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "SNBL": {"agency": "PACRA", "long_term": "AA-", "short_term": "A1+", "outlook": "Stable"},
    "JSBL": {"agency": "PACRA", "long_term": "AA", "short_term": "A1+", "outlook": "Stable"},
    "BIPL": {"agency": "PACRA", "long_term": "AA-", "short_term": "A1+", "outlook": "Stable"},
    "ENGROH": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "ENGRO": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "FFC": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "EFERT": {"agency": "PACRA", "long_term": "AA", "short_term": "A1+", "outlook": "Stable"},
    "FATIMA": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "HUBC": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "LUCK": {"agency": "VIS", "long_term": "AA+", "short_term": "A-1+", "outlook": "Stable"},
    "BWCL": {"agency": "VIS", "long_term": "AA", "short_term": "A-1+", "outlook": "Stable"},
    "FCCL": {"agency": "PACRA", "long_term": "AA-", "short_term": "A1+", "outlook": "Stable"},
    "CHCC": {"agency": "VIS", "long_term": "AA-", "short_term": "A-1+", "outlook": "Stable"},
    "MLCF": {"agency": "PACRA", "long_term": "A+", "short_term": "A1", "outlook": "Stable"},
    "DGKC": {"agency": "PACRA", "long_term": "AA-", "short_term": "A1+", "outlook": "Stable"},
    "PSO": {"agency": "VIS", "long_term": "AA+", "short_term": "A-1+", "outlook": "Stable"},
    "OGDC": {"agency": "VIS", "long_term": "AAA", "short_term": "A-1+", "outlook": "Stable"},
    "PPL": {"agency": "VIS", "long_term": "AA+", "short_term": "A-1+", "outlook": "Stable"},
    "MARI": {"agency": "VIS", "long_term": "AA+", "short_term": "A-1+", "outlook": "Stable"},
    "KEL": {"agency": "VIS / PACRA", "long_term": "AA", "short_term": "A-1", "outlook": "Stable"},
    "SYS": {"agency": "VIS", "long_term": "AA", "short_term": "A-1+", "outlook": "Positive"},
    "ISL": {"agency": "PACRA", "long_term": "A+", "short_term": "A1", "outlook": "Stable"},
    "INIL": {"agency": "PACRA", "long_term": "AA-", "short_term": "A1+", "outlook": "Stable"},
    "MUGHAL": {"agency": "VIS", "long_term": "A+", "short_term": "A-1", "outlook": "Stable"},
    "ILP": {"agency": "VIS", "long_term": "AA-", "short_term": "A-1+", "outlook": "Stable"},
    "NML": {"agency": "PACRA", "long_term": "AA", "short_term": "A1+", "outlook": "Stable"},
    "PKGS": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
    "EPCL": {"agency": "PACRA", "long_term": "AA", "short_term": "A1+", "outlook": "Stable"},
    "SEARL": {"agency": "VIS", "long_term": "AA-", "short_term": "A-1", "outlook": "Stable"},
    "AIRLINK": {"agency": "PACRA", "long_term": "A+", "short_term": "A1", "outlook": "Stable"},
    "PAEL": {"agency": "PACRA", "long_term": "A+", "short_term": "A1", "outlook": "Stable"},
    "SAZEW": {"agency": "PACRA", "long_term": "A+", "short_term": "A1", "outlook": "Positive"},
    "ATRL": {"agency": "PACRA", "long_term": "AA", "short_term": "A1+", "outlook": "Stable"},
    "APL": {"agency": "PACRA", "long_term": "AA+", "short_term": "A1+", "outlook": "Stable"},
}

RATING_RE = re.compile(r"\b(AAA|AA\+|AA-|AA|A\+|A-|A|BBB\+|BBB-|BBB|BB\+|BB-|BB|B\+|B-|B|CCC|CC|C|D)\b")
SHORT_TERM_RE = re.compile(r"\b(A-?1\+|A-?1|A-?2|A-?3|B|C)\b")
OUTLOOK_RE = re.compile(r"\b(Stable|Positive|Negative|Developing|Rating\s+Watch)\b", re.I)


def normalize_name(raw: str) -> str:
    s = re.sub(r"\b(limited|ltd\.?|pakistan|company|co\.?|corp\.?|corporation|the|of)\b", "", (raw or "").lower())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def rating_tier_score(lt: str) -> int:
    order = {
        "AAA": 100, "AA+": 94, "AA": 88, "AA-": 82,
        "A+": 76, "A": 70, "A-": 64,
        "BBB+": 58, "BBB": 52, "BBB-": 46,
        "BB+": 40, "BB": 35, "BB-": 30,
    }
    return order.get((lt or "").upper(), 50)


def load_psx_name_map(fundamentals_path: Path) -> dict[str, tuple[str, str]]:
    if not fundamentals_path.exists():
        return {}
    raw = json.loads(fundamentals_path.read_text(encoding="utf-8"))
    stocks = raw["stocks"] if isinstance(raw, dict) and isinstance(raw.get("stocks"), list) else (raw if isinstance(raw, list) else [])
    name_map: dict[str, tuple[str, str]] = {}
    for rec in stocks:
        if not isinstance(rec, dict):
            continue
        sym = str(rec.get("symbol") or "").upper()
        name = str(rec.get("name") or "")
        norm = normalize_name(name)
        if sym and len(norm) >= 4:
            name_map[norm] = (sym, name)
    return name_map


def scrape_agency_tables(name_map: dict[str, tuple[str, str]], timeout: int = 18) -> dict[str, dict[str, Any]]:
    live: dict[str, dict[str, Any]] = {}
    sources = [
        ("PACRA", "https://www.pacra.com/ratings/entity"),
        ("VIS", "https://docs.vis.com.pk/RatingList.aspx"),
    ]
    for agency, url in sources:
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout, verify=False)
            if r.status_code != 200 or not r.text:
                print(f"[credit_ratings] {agency} returned HTTP {r.status_code}")
                continue
            soup = BeautifulSoup(r.text, "lxml")
            for tr in soup.select("table tr"):
                cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
                if len(cells) < 3:
                    continue
                row_txt = " ".join(cells)
                lt_m = RATING_RE.search(row_txt)
                if not lt_m:
                    continue
                norm_entity = normalize_name(cells[0])
                matched = name_map.get(norm_entity)
                if not matched:
                    continue
                sym, comp_name = matched
                st_m = SHORT_TERM_RE.search(row_txt)
                out_m = OUTLOOK_RE.search(row_txt)
                lt = lt_m.group(1)
                live[sym] = {
                    "symbol": sym,
                    "company_name": comp_name,
                    "agency": agency,
                    "long_term": lt,
                    "short_term": st_m.group(1) if st_m else None,
                    "outlook": out_m.group(1).title() if out_m else "Stable",
                    "grade_score": rating_tier_score(lt),
                    "source": f"{agency} Live",
                }
        except Exception as exc:
            print(f"[credit_ratings] {agency} scrape skipped: {exc}")
    return live


def main() -> None:
    parser = argparse.ArgumentParser(description="Build PSX PACRA & VIS credit ratings JSON")
    parser.add_argument("--fundamentals", default="PSX_All_Fundamentals.json")
    parser.add_argument("--output", default="data/credit_ratings.json")
    parser.add_argument("--skip-remote", action="store_true")
    args = parser.parse_args()

    fund_path = Path(args.fundamentals)
    name_map = load_psx_name_map(fund_path)
    sym_to_name = {sym: name for _, (sym, name) in name_map.items()}

    ratings: dict[str, dict[str, Any]] = {}
    for sym, meta in BASELINE_RATINGS.items():
        lt = meta["long_term"]
        ratings[sym] = {
            "symbol": sym,
            "company_name": sym_to_name.get(sym, sym),
            "agency": meta["agency"],
            "long_term": lt,
            "short_term": meta["short_term"],
            "outlook": meta["outlook"],
            "grade_score": rating_tier_score(lt),
            "source": f"{meta['agency']} Verified Baseline",
        }

    live_hits = {} if args.skip_remote else scrape_agency_tables(name_map)
    for sym, rec in live_hits.items():
        ratings[sym] = rec

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_mode": "LIVE_MERGED" if live_hits else "VERIFIED_BASELINE",
        "live_scraped_count": len(live_hits),
        "total_rated_issuers": len(ratings),
        "ratings": dict(sorted(ratings.items())),
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out_path)
    print(f"Wrote {out_path} (total={len(ratings)}, live={len(live_hits)})")


if __name__ == "__main__":
    main()

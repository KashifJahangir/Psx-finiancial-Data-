#!/usr/bin/env python3
"""
Cleaner for output/psx_corporate_graph.json (v1.3)
- Pulls official PSX {symbol: company_name} directory from dps.psx.com.pk/market-watch
- Fixes wrong/cross-linked PSX symbols (e.g., AICL->ATIL for Atlas Insurance, AGL->GAL for Ghandhara Auto)
- Excludes sector words from token matching so unrelated companies never cross-link
- Strips whitespace, fixes hallucinated names, removes non-operational suppliers,
  removes employee/mutual funds from associates, and removes rating agencies from competitors
"""

import csv
import json
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

import requests
from bs4 import BeautifulSoup

DPS_MARKET_WATCH = "https://dps.psx.com.pk/market-watch"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
}

STOPWORDS = {
    "limited", "ltd", "private", "pvt", "company", "co", "pakistan", "pak",
    "the", "and", "of", "for", "in", "group", "holdings", "holding",
    "industries", "industry", "mills", "corporation", "corp", "services",
    "enterprises", "international", "management", "guarantee", "inc", "llc",
    # Sector words that must never be enough to match two different companies
    "insurance", "general", "life", "assurance", "cement", "bank", "banking",
    "sugar", "textile", "spinning", "weaving", "power", "energy", "oil", "gas",
    "petroleum", "refinery", "fertilizer", "fertilizers", "chemical", "chemicals",
    "pharmaceutical", "pharmaceuticals", "motors", "motor", "automobiles",
    "automobile", "tyre", "rubber", "glass", "steel", "steels", "packaging",
    "securities", "capital", "modaraba", "leasing", "foods", "food",
}

KNOWN_NAME_OVERRIDES = {
    "pakistan international airlines": (None, False),
    "united brands": ("UBDL", True),
    "agritech": ("AGL", True),
    "kohinoor energy": ("KOHE", True),
    "nishat packaging": (None, False),
    "attock gen": (None, False),
    "attock refinery": ("ATRL", True),
    "oil & gas development": ("OGDC", True),
    "oil and gas development": ("OGDC", True),
    "the searle company": ("SEARL", True),
    "searle company": ("SEARL", True),
    "gul ahmed textile": ("GATM", True),
    "lal pir power": ("LPL", True),
    "lalpir power": ("LPL", True),
    "gadoon textile": ("GADT", True),
    "javedan corporation": ("JVDC", True),
    "pakistan telecommunication": ("PTC", True),
    "jubilee life insurance": ("JLICL", True),
    "century insurance": ("CENI", True),
    "al-noor sugar": ("ALNRS", True),
    "mehran sugar": ("MRNS", True),
    "shahmurad sugar": ("SHSML", True),
    "kohinoor power": ("KOHP", True),
    "premier sugar": ("PMRS", True),
    "engro corporation": (None, False),
    "dawood hercules": ("ENGROH", True),
    "fauji fertilizer bin qasim": ("FFC", True),
    "atlas insurance": ("ATIL", True),
    "ghandhara automobiles": ("GAL", True),
    "ghandhara industries": ("GHNI", True),
    "ghandhara tyre": ("GTYR", True),
    "universal insurance": ("UVIC", True),
    "janana de malucho": ("JDMT", True),
    "gammon pakistan": ("GAMON", True),
    "lucky cement": ("LUCK", True),
    "cherat packaging": ("CPPL", True),
    "mirpurkhas sugar": ("MIRKS", True),
    "glaxosmithkline pakistan": ("GLAXO", True),
    "baluchistan glass": ("BGL", True),
    "sanofi-aventis": ("HPL", True),
}

NAME_TYPO_FIXES = {
    "dany pak cement limited": "D.G. Khan Cement Company Limited",
    "waves singer pakistan limited": "Waves Corporation Limited",
}

NON_OPERATIONAL_SUPPLIER_PATTERNS = [
    r"chartered\s+accountant",
    r"credit\s+rating\s+agency",
    r"credit\s+rating\s+company",
    r"lloyd.?s\s+register",
    r"state\s+bank\s+of\s+pakistan",
    r"\b(?:audit|external\s+audit|rating)\s+services\b",
]

EMPLOYEE_FUND_PATTERNS = [
    r"provident\s+fund",
    r"gratuity\s+fund",
    r"pension\s+fund",
    r"staff\s+fund",
    r"workers.?\s+profit",
]


def tokenize(name: str) -> set:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return {w for w in words if len(w) >= 3 and w not in STOPWORDS}


def fetch_official_psx_directory() -> Dict[str, str]:
    """Returns {SYMBOL: Official Company Name} from dps.psx.com.pk/market-watch."""
    directory: Dict[str, str] = {}
    try:
        resp = requests.get(DPS_MARKET_WATCH, headers=HTTP_HEADERS, timeout=(10, 25))
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tr in soup.select("table tbody tr"):
            a = tr.select_one('a[href*="/company/"]')
            if not a:
                continue
            m = re.search(r"/company/([A-Za-z0-9]+)", a.get("href", ""))
            if not m:
                continue
            sym = m.group(1).upper()
            title = (a.get("data-tippy") or a.get("title") or "").strip()
            if not title:
                tds = tr.find_all("td")
                if len(tds) > 1:
                    title = tds[0].get_text(" ", strip=True)
            directory[sym] = title or sym
        print(f"Loaded {len(directory)} official PSX symbols from market-watch.")
    except Exception as e:
        print(f"[WARN] Could not fetch market-watch ({e}). Using built-in overrides only.")
    return directory


def validate_symbol(
    name: str,
    raw_symbol: Optional[str],
    official_dir: Dict[str, str],
) -> Tuple[Optional[str], bool]:
    """Returns (validated_psx_symbol, is_listed)."""
    clean_name = (name or "").strip()
    lower = clean_name.lower()

    for key_sub, (ov_sym, ov_listed) in KNOWN_NAME_OVERRIDES.items():
        if key_sub in lower:
            return ov_sym, ov_listed

    sym = (raw_symbol or "").strip().upper() or None
    if not sym or not official_dir:
        return sym, bool(sym)

    if sym in official_dir:
        off_name = official_dir[sym]
        if off_name == sym:
            return sym, True
        name_toks = tokenize(clean_name)
        off_toks = tokenize(off_name)
        if name_toks and off_toks and (name_toks & off_toks):
            return sym, True

    name_toks = tokenize(clean_name)
    if len(name_toks) >= 2:
        best_sym = None
        best_overlap = 0
        for cand_sym, off_name in official_dir.items():
            overlap = len(name_toks & tokenize(off_name))
            if overlap >= 2 and overlap > best_overlap:
                best_overlap = overlap
                best_sym = cand_sym
        if best_sym:
            return best_sym, True

    return None, False


def is_noise_supplier(name: str, item_or_service: str, sector: str) -> bool:
    combined = f"{name} {item_or_service}".lower()
    for pat in NON_OPERATIONAL_SUPPLIER_PATTERNS:
        if re.search(pat, combined):
            return True
    if "bank" not in (sector or "").lower():
        if "bank" in name.lower() and any(
            kw in item_or_service.lower()
            for kw in ("banking", "loan", "financing", "musharakah", "credit", "deposit", "borrowing")
        ):
            return True
    return False


def is_employee_fund(name: str, activity: str) -> bool:
    combined = f"{name} {activity}".lower()
    return any(re.search(pat, combined) for pat in EMPLOYEE_FUND_PATTERNS)


def clean_company_data(data: dict, official_dir: Dict[str, str]) -> dict:
    if not isinstance(data, dict):
        return data

    sector = (data.get("sector") or "").strip()
    parent = (data.get("parent_company") or "").strip() or None
    data["parent_company"] = parent

    if data.get("parent_ownership_pct") is not None and data["parent_ownership_pct"] < 20.0:
        data["parent_company"] = None
        data["parent_ownership_pct"] = None
        parent = None

    own_sym = (data.get("symbol") or "").upper()

    # Clean Subsidiaries
    seen_subs = set()
    clean_subs = []
    for sub in data.get("subsidiaries") or []:
        sub["name"] = (sub.get("name") or "").strip()
        if not sub["name"] or sub["name"].lower() in seen_subs:
            continue
        seen_subs.add(sub["name"].lower())
        sym, listed = validate_symbol(sub["name"], sub.get("psx_symbol"), official_dir)
        sub["psx_symbol"] = sym
        sub["is_listed"] = listed
        clean_subs.append(sub)
    data["subsidiaries"] = clean_subs

    # Clean Associates (remove parent duplicates, employee funds & bank mutual funds)
    seen_assoc = set()
    clean_assoc = []
    is_bank = "bank" in sector.lower()
    for assoc in data.get("associates") or []:
        assoc["name"] = (assoc.get("name") or "").strip()
        activity = (assoc.get("business_activity") or "").strip()
        low = assoc["name"].lower()
        if not assoc["name"] or low in seen_assoc:
            continue
        if parent and low == parent.lower():
            continue
        if is_employee_fund(assoc["name"], activity):
            continue
        if is_bank and ("fund" in low or "mutual fund" in activity.lower()):
            continue
        seen_assoc.add(low)
        sym, listed = validate_symbol(assoc["name"], assoc.get("psx_symbol"), official_dir)
        assoc["psx_symbol"] = sym
        assoc["is_listed"] = listed
        clean_assoc.append(assoc)
    data["associates"] = clean_assoc

    # Clean Suppliers
    seen_sup = set()
    clean_sup = []
    for sup in data.get("suppliers") or []:
        sup["name"] = (sup.get("name") or "").strip()
        item = (sup.get("item_or_service") or "").strip()
        if not sup["name"] or sup["name"].lower() in seen_sup:
            continue
        if is_noise_supplier(sup["name"], item, sector):
            continue
        seen_sup.add(sup["name"].lower())
        sym, _ = validate_symbol(sup["name"], sup.get("psx_symbol"), official_dir)
        sup["psx_symbol"] = sym
        clean_sup.append(sup)
    data["suppliers"] = clean_sup

    # Clean Customers
    seen_cust = set()
    clean_cust = []
    for cust in data.get("customers") or []:
        cust["name"] = (cust.get("name") or "").strip()
        if not cust["name"] or cust["name"].lower() in seen_cust:
            continue
        seen_cust.add(cust["name"].lower())
        sym, _ = validate_symbol(cust["name"], cust.get("psx_symbol"), official_dir)
        cust["psx_symbol"] = sym
        clean_cust.append(cust)
    data["customers"] = clean_cust

    # Clean Competitors (remove credit rating agencies & self-references)
    seen_comp = set()
    clean_comp = []
    for comp in data.get("competitors") or []:
        raw_name = (comp.get("name") or "").strip()
        fixed_name = NAME_TYPO_FIXES.get(raw_name.lower(), raw_name)
        comp["name"] = fixed_name
        low = fixed_name.lower()
        if not fixed_name or low in seen_comp:
            continue
        if "credit rating" in low or "credit rating" in (comp.get("reason") or "").lower():
            continue
        sym, _ = validate_symbol(fixed_name, comp.get("psx_symbol"), official_dir)
        if sym == own_sym:
            continue
        seen_comp.add(low)
        comp["psx_symbol"] = sym
        clean_comp.append(comp)
    data["competitors"] = clean_comp

    return data


def main():
    db_path = Path("output/psx_corporate_graph.json")
    csv_path = Path("output/corporate_graph_summary.csv")
    if not db_path.exists():
        print(f"File not found: {db_path}")
        return

    official_dir = fetch_official_psx_directory()
    wrapper = json.loads(db_path.read_text(encoding="utf-8"))
    stocks = wrapper.get("stocks", {})

    cleaned_count = 0
    for sym, entry in stocks.items():
        if entry.get("status") == "completed" and entry.get("data"):
            entry["data"] = clean_company_data(entry["data"], official_dir)
            cleaned_count += 1

    db_path.write_text(json.dumps(wrapper, indent=2), encoding="utf-8")

    fields = [
        "symbol", "status", "period_label", "sector", "parent_company",
        "subsidiaries_count", "associates_count", "suppliers_count",
        "customers_count", "competitors_count", "pdf_url", "updated_at",
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for sym in sorted(stocks.keys()):
            entry = stocks[sym]
            d = entry.get("data") or {}
            meta = entry.get("psx_report_meta") or {}
            writer.writerow({
                "symbol": sym,
                "status": entry.get("status", ""),
                "period_label": d.get("period_label", ""),
                "sector": d.get("sector", ""),
                "parent_company": d.get("parent_company") or "",
                "subsidiaries_count": len(d.get("subsidiaries") or []),
                "associates_count": len(d.get("associates") or []),
                "suppliers_count": len(d.get("suppliers") or []),
                "customers_count": len(d.get("customers") or []),
                "competitors_count": len(d.get("competitors") or []),
                "pdf_url": meta.get("pdf_url", ""),
                "updated_at": entry.get("updated_at", ""),
            })

    print(f"Cleaned {cleaned_count} completed companies in {db_path} and updated {csv_path}.")


if __name__ == "__main__":
    main()

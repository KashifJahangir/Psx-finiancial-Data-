#!/usr/bin/env python3
"""
PSX Corporate Graph Cleaner & Ticker Validator (v2.2)
- Keeps BOTH financials.psx.com.pk dropdown names AND JSON company_name aliases per symbol
- Validates tickers via exact normalized overrides + Jaccard similarity (>= 0.60)
- Only matches bare ticker names when ALL-CAPS (prevents UK brand "Next" -> NEXT)
- Preserves Pakistani "Co. Ltd." public companies while blocking foreign "Co., Ltd." / Pvt / LLC / FZE
- Zero Gemini API calls required.
"""

import csv
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

FIN_BASE = "https://financials.psx.com.pk"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
}

LEGAL_SUFFIXES = {
    "limited", "ltd", "private", "pvt", "company", "co", "the", "and", "of",
    "for", "in", "pakistan", "pak", "corp", "corporation", "inc", "llc",
}

# Private or foreign legal suffixes -> NEVER listed on PSX
# Note: requires comma in "Co., Ltd" so Pakistani "Co. Ltd." public companies are NOT blocked
PRIVATE_OR_FOREIGN_RE = re.compile(
    r"(?:\(\s*(?:private|pvt\.?)\s*\)|\bpvt\.?\s+ltd|\bprivate\s+limited\b|"
    r"\bllc\b|\bfze\b|\bfzco\b|\bdmcc\b|\bb\.v\.?\b|\bgmbh\b|\bs\.a\.l\.?\b|"
    r"\bs\.a\.?\b|\bpte\.?\b|\bpty\.?\b|\binc\.?\b|\bplc\b|\bkgaa\b|\ba/s\b|"
    r"\bw\.l\.l\.?\b|\bco\.,\s*ltd\b|\b-\s*aop\b)",
    re.IGNORECASE,
)

EXACT_NAME_OVERRIDES: Dict[str, Tuple[Optional[str], bool]] = {
    "sngpl": ("SNGP", True),
    "sui northern gas pipelines": ("SNGP", True),
    "sui northern gas pipeline": ("SNGP", True),
    "ssgc": ("SSGC", True),
    "sui southern gas": ("SSGC", True),
    "sui gas": ("SSGC", True),
    "pakistan international airlines": (None, False),
    "united brands": ("UBDL", True),
    "agritech": ("AGL", True),
    "kohinoor energy": ("KOHE", True),
    "kohinoor power": ("KOHP", True),
    "nishat packaging": (None, False),
    "attock gen": (None, False),
    "attock oil": (None, False),
    "attock refinery": ("ATRL", True),
    "national refinery": ("NRL", True),
    "pakistan refinery": ("PRL", True),
    "pakistan petroleum": ("PPL", True),
    "oil gas development": ("OGDC", True),
    "mari energies": ("MARI", True),
    "mari petroleum": ("MARI", True),
    "searle": ("SEARL", True),
    "gul ahmed textile mills": ("GATM", True),
    "gatron industries": ("GATI", True),
    "lal pir power": ("LPL", True),
    "lalpir power": ("LPL", True),
    "gadoon textile mills": ("GADT", True),
    "javedan": ("JVDC", True),
    "pakistan telecommunication": ("PTC", True),
    "jubilee life insurance": ("JLICL", True),
    "jubilee general insurance": ("JGICL", True),
    "century insurance": ("CENI", True),
    "al noor sugar mills": ("ALNRS", True),
    "al abbas sugar mills": ("AABS", True),
    "mehran sugar mills": ("MRNS", True),
    "shahmurad sugar mills": ("SHSML", True),
    "shahtaj sugar mills": ("SHJS", True),
    "faran sugar mills": ("FRSM", True),
    "premier sugar mills distillery": ("PMRS", True),
    "mirpurkhas sugar mills": ("MIRKS", True),
    "engro": (None, False),
    "engro fertilizer": ("EFERT", True),
    "engro fertilizers": ("EFERT", True),
    "dawood hercules": ("ENGROH", True),
    "engro holdings": ("ENGROH", True),
    "dawood lawrencepur": ("DLL", True),
    "dawood lawrencepur mills": ("DLL", True),
    "fauji fertilizer bin qasim": ("FFC", True),
    "atlas insurance": ("ATIL", True),
    "atlas battery": ("ATBA", True),
    "adamjee insurance": ("AICL", True),
    "adamjee life assurance": ("ALIFE", True),
    "ghandhara automobiles": ("GAL", True),
    "ghandhara industries": ("GHNI", True),
    "ghandhara tyre rubber": ("GTYR", True),
    "general tyre rubber": ("GTYR", True),
    "universal insurance": ("UVIC", True),
    "janana de malucho textile mills": ("JDMT", True),
    "gammon": ("GAMON", True),
    "lucky cement": ("LUCK", True),
    "cherat packaging": ("CPPL", True),
    "century paper board mills": ("CEPB", True),
    "colgate palmolive": ("COLG", True),
    "citi pharma": ("CPHL", True),
    "glaxosmithkline": ("GLAXO", True),
    "haleon": ("HALEON", True),
    "baluchistan glass": ("BGL", True),
    "balochistan glass": ("BGL", True),
    "tariq glass industries": ("TGL", True),
    "tariq glass": ("TGL", True),
    "ghani glass": ("GHGL", True),
    "ghani global holdings": ("GGL", True),
    "ghani value glass": ("GVGL", True),
    "ghani chemworld": ("GCWL", True),
    "ghani chem world": ("GCWL", True),
    "ghani chemical industries": ("GCIL", True),
    "ghani global glass": ("GGGL", True),
    "sanofi aventis": ("HPL", True),
    "hoechst": ("HPL", True),
    "frieslandcampina engro": ("FCEPL", True),
    "engro foods": ("FCEPL", True),
    "shezan international": ("SHEZ", True),
    "at tahur": ("PREMA", True),
    "mitchell s fruit farms": ("MFFL", True),
    "mitchels fruit farms": ("MFFL", True),
    "power cement": ("POWER", True),
    "tri pack films": ("TRIPF", True),
    "blessed textiles": ("BTL", True),
    "bhanero textile mills": ("BHAT", True),
    "bhanero textiles": ("BHAT", True),
    "bhanero textiles mills": ("BHAT", True),
    "faisal spinning mills": ("FASM", True),
    "nishat chunian": ("NCL", True),
    "nishat chunian power": ("NCPL", True),
    "pakistan oxygen": ("PAKOXY", True),
    "ecopack": ("ECOP", True),
    "agha steel industries": ("AGHA", True),
    "amreli steels": ("ASTL", True),
    "aisha steel mills": ("ASL", True),
    "siddiqsons tinplate": ("STPL", True),
    "siddiqsons tin plate": ("STPL", True),
    "waves": ("WAVES", True),
    "fazal cloth mills": ("FZCM", True),
    "crescent jute products": ("CJPL", True),
    "premier insurance": ("PINL", True),
    "merit packaging": ("MERIT", True),
    "gharibwal cement": ("GWLC", True),
    "nagina cotton mills": ("NAGC", True),
    "ellcot spinning mills": ("ELSM", True),
    "prosperity weaving mills": ("PRWM", True),
    "shabbir tiles ceramics": ("STCL", True),
    "shabbir tile ceramics": ("STCL", True),
    "systems": ("SYS", True),
    "national foods": ("NATF", True),
    "international steels": ("ISL", True),
    "international steel": ("ISL", True),
    "international industries": ("INIL", True),
    "pakistan cables": ("PCAL", True),
    "united bank": ("UBL", True),
    "national bank": ("NBP", True),
    "habib bank": ("HBL", True),
    "habib bank hbl": ("HBL", True),
    "mcb bank": ("MCB", True),
    "allied bank": ("ABL", True),
    "meezan bank": ("MEBL", True),
    "bank alfalah": ("BAFL", True),
    "bank al habib": ("BAHL", True),
    "bankislami": ("BIPL", True),
    "bank islami": ("BIPL", True),
    "js bank": ("JSBL", True),
    "js global capital": ("JSGCL", True),
    "js investments": ("JSIL", True),
    "jahangir siddiqui": ("JSCL", True),
    "united insurance": ("UNIC", True),
    "askari life assurance": ("ALAC", True),
    "al baraka bank": (None, False),
    "taurus securities": (None, False),
    "fuchs": (None, False),
    "ahmed fine textile mills": (None, False),
    "sitara chemical industries": ("SITC", True),
    "ittehad chemicals": ("ICL", True),
    "berger paints": ("BERG", True),
    "ici": ("LCI", True),
    "supernet": ("GEMSPNL", True),
    "nets international communication": ("GEMNETS", True),
    "treet battery": ("TBL", True),
    "bolan castings": ("BCL", True),
    "first habib modaraba": ("FHAM", True),
    "first punjab modaraba": ("FPJM", True),
    "first prudential modaraba": ("FPRM", True),
    "modaraba al mali": ("MODAM", True),
    "b f modaraba": ("BFMOD", True),
    "bf modaraba": ("BFMOD", True),
    "brr guardian modaraba": ("BRRG", True),
    "first paramount modaraba": ("FPM", True),
    "efu life assurance": ("EFUL", True),
    "efu general insurance": ("EFUG", True),
    "igi holdings": ("IGIHL", True),
    "igi life insurance": ("IGIL", True),
    "shakarganj": ("SML", True),
    "al meezan investment management": (None, False),
    "central depository": (None, False),
    "pakistan credit rating agency": ("GEMPACRA", True),
    "dic": (None, False),
    "salfi textile mills": ("SALT", True),
    "tata textile mills": ("TATM", True),
    "sunrays textile mills": ("SUTM", True),
    "shams textile mills": ("STM", True),
    "shahzad textile mills": ("SZTM", True),
    "suraj cotton mills": ("SURC", True),
    "reliance weaving mills": ("REWM", True),
    "lse capital": ("LSECL", True),
    "lse ventures": ("LSEVL", True),
    "lse financial services": ("LSEFSL", True),
    "mughal energy": ("GEMMEL", True),
    "tpl trakker": ("TPLT", True),
    "topline securities": (None, False),
    "akd securities": ("AKDSL", True),
    "agriautos industries": ("AGIL", True),
    "agriauto industries": ("AGIL", True),
    "safe mix concrete": ("SMCPL", True),
    "safemix concrete": ("SMCPL", True),
    "tri star power": ("TSPL", True),
}

NAME_TYPO_FIXES = {
    "dany pak cement limited": "D.G. Khan Cement Company Limited",
    "dany gadoon limited": "D.G. Khan Cement Company Limited",
    "waves singer pakistan limited": "Waves Corporation Limited",
    "feroze18m mills limited": "Feroze1888 Mills Limited",
    "feroze18m holdings limited": "Feroze1888 Mills Limited",
    "netsol": "NetSol Technologies Limited",
}

NON_OPERATIONAL_SUPPLIER_PATTERNS = [
    r"chartered\s+accountant",
    r"credit\s+rating\s+agency",
    r"credit\s+rating\s+company",
    r"lloyd.?s\s+register",
    r"state\s+bank\s+of\s+pakistan",
    r"\b(?:audit|external\s+audit|rating)\s+services\b",
    r"short[- ]?term\s+(?:running\s+)?financ",
    r"running\s+finance",
    r"term\s+finance",
    r"bank\s+balances?",
    r"bank\s+guarantees?",
    r"istisna|tijarah|salam-?cum-?wakala|musharakah",
    r"\bloans?\s+and\s+(?:advances|financing)\b",
    r"lender\s*/\s*financing",
]

EMPLOYEE_FUND_PATTERNS = [
    r"provident\s+fund",
    r"gratuity\s+fund",
    r"pension\s+fund",
    r"staff\s+fund",
    r"workers.?\s+profit",
    r"empowerment\s+trust",
]

PLACEHOLDER_COMPETITOR_NAME_PATTERNS = [
    r"sector\s+peers?$",
    r"\blimited\s+peer$",
    r"credit\s+rating",
    r"competitors\s+in\b",
]


def has_garbled_unicode(text: str) -> bool:
    return any(0xE000 <= ord(ch) <= 0xF8FF for ch in (text or ""))


def core_tokens(name: str) -> set:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return {w for w in words if len(w) >= 2 and w not in LEGAL_SUFFIXES}


def normalized_key(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    filtered = [w for w in words if w not in LEGAL_SUFFIXES]
    return " ".join(filtered)


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def build_official_psx_directory(stocks: Dict[str, dict]) -> Dict[str, List[str]]:
    """Stores BOTH JSON company_name AND financials.psx.com.pk dropdown name per symbol."""
    directory: Dict[str, List[str]] = {}

    def add_alias(sym: str, label: str):
        sym = sym.upper().strip()
        label = label.strip()
        if not sym or not label:
            return
        lst = directory.setdefault(sym, [])
        if label not in lst:
            lst.append(label)

    for sym, entry in stocks.items():
        d = entry.get("data")
        if isinstance(d, dict) and d.get("company_name"):
            add_alias(sym, d["company_name"])

    try:
        resp = requests.get(f"{FIN_BASE}/", headers=HTTP_HEADERS, timeout=(10, 25))
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        sym_re = re.compile(r"^[A-Z0-9]{2,12}$")
        added = 0
        for opt in soup.select("#country option, select option"):
            val = (opt.get("value") or "").strip().upper()
            label = opt.get_text(" ", strip=True)
            if sym_re.match(val) and label and label.upper() != val:
                clean_label = re.sub(rf"\s*\({re.escape(val)}\)\s*$", "", label, flags=re.I)
                clean_label = re.sub(rf"^{re.escape(val)}\s*[-–—:]\s*", "", clean_label, flags=re.I).strip()
                if clean_label:
                    add_alias(val, clean_label)
                    added += 1
        print(f"Loaded {len(directory)} official PSX symbols ({added} dropdown labels).")
    except Exception as e:
        print(f"[WARN] Could not fetch financials.psx.com.pk ({e}). Using {len(directory)} symbols from JSON.")

    return directory


def validate_symbol(
    name: str,
    raw_symbol: Optional[str],
    official_dir: Dict[str, List[str]],
    dir_tokens: Dict[str, List[set]],
) -> Tuple[Optional[str], bool]:
    clean_name = (name or "").strip()

    if PRIVATE_OR_FOREIGN_RE.search(clean_name):
        return None, False

    norm = normalized_key(clean_name)
    if norm in EXACT_NAME_OVERRIDES:
        return EXACT_NAME_OVERRIDES[norm]

    # Only match bare ticker names if ALL-CAPS (e.g., "NML", "BOK", NOT "Next")
    if clean_name.isupper() and clean_name in official_dir:
        return clean_name, True

    sym = (raw_symbol or "").strip().upper() or None
    name_toks = core_tokens(clean_name)

    if sym and sym in dir_tokens:
        if any(jaccard(name_toks, off_toks) >= 0.60 for off_toks in dir_tokens[sym]):
            return sym, True

    if name_toks:
        best_sym = None
        best_score = 0.0
        for cand_sym, toks_list in dir_tokens.items():
            for off_toks in toks_list:
                score = jaccard(name_toks, off_toks)
                if score >= 0.70 and score > best_score:
                    best_score = score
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
            for kw in ("banking", "loan", "financing", "finance", "credit", "deposit", "borrowing", "balance", "guarantee")
        ):
            return True
    return False


def is_employee_fund(name: str, activity: str) -> bool:
    combined = f"{name} {activity}".lower()
    return any(re.search(pat, combined) for pat in EMPLOYEE_FUND_PATTERNS)


def is_mutual_fund_associate(name: str, activity: str, sector: str) -> bool:
    sec_low = (sector or "").lower()
    if any(k in sec_low for k in ("bank", "asset management", "investment", "financial")):
        low = f"{name} {activity}".lower()
        if any(k in low for k in (
            "mutual fund", "income fund", "equity fund", "cash fund", "money market fund",
            "islamic fund", "gold fund", "allocation fund", "index fund", "exchange traded",
            "unit trust", "collective investment", "securities fund", "motion picture fund",
        )):
            return True
    return False


def clean_company_data(
    data: dict,
    official_dir: Dict[str, List[str]],
    dir_tokens: Dict[str, List[set]],
    stats: dict,
) -> dict:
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

    def track_sym_change(old_sym, new_sym):
        if (old_sym or None) != (new_sym or None):
            stats["tickers_fixed"] += 1

    # 1. Subsidiaries
    seen = set()
    clean_subs = []
    for sub in data.get("subsidiaries") or []:
        name = (sub.get("name") or "").strip()
        if not name or has_garbled_unicode(name) or name.lower() in seen:
            if has_garbled_unicode(name):
                stats["garbled_removed"] += 1
            continue
        seen.add(name.lower())
        sub["name"] = name
        old_sym = sub.get("psx_symbol")
        sym, listed = validate_symbol(name, old_sym, official_dir, dir_tokens)
        if sym == own_sym:
            sym, listed = None, False
        track_sym_change(old_sym, sym)
        sub["psx_symbol"] = sym
        sub["is_listed"] = listed
        clean_subs.append(sub)
    data["subsidiaries"] = clean_subs

    # 2. Associates
    seen = set()
    clean_assoc = []
    for assoc in data.get("associates") or []:
        name = (assoc.get("name") or "").strip()
        activity = (assoc.get("business_activity") or "").strip()
        low = name.lower()
        if not name or has_garbled_unicode(name) or low in seen:
            continue
        if parent and low == parent.lower():
            stats["assoc_removed"] += 1
            continue
        if is_employee_fund(name, activity) or is_mutual_fund_associate(name, activity, sector):
            stats["assoc_removed"] += 1
            continue
        seen.add(low)
        assoc["name"] = name
        old_sym = assoc.get("psx_symbol")
        sym, listed = validate_symbol(name, old_sym, official_dir, dir_tokens)
        if sym == own_sym:
            sym, listed = None, False
        track_sym_change(old_sym, sym)
        assoc["psx_symbol"] = sym
        assoc["is_listed"] = listed
        clean_assoc.append(assoc)
    data["associates"] = clean_assoc

    # 3. Suppliers
    seen = set()
    clean_sup = []
    for sup in data.get("suppliers") or []:
        name = (sup.get("name") or "").strip()
        item = (sup.get("item_or_service") or "").strip()
        if not name or has_garbled_unicode(name) or name.lower() in seen:
            continue
        if is_noise_supplier(name, item, sector):
            stats["suppliers_removed"] += 1
            continue
        seen.add(name.lower())
        sup["name"] = name
        old_sym = sup.get("psx_symbol")
        sym, _ = validate_symbol(name, old_sym, official_dir, dir_tokens)
        if sym == own_sym:
            sym = None
        track_sym_change(old_sym, sym)
        sup["psx_symbol"] = sym
        clean_sup.append(sup)
    data["suppliers"] = clean_sup

    # 4. Customers
    seen = set()
    clean_cust = []
    for cust in data.get("customers") or []:
        name = (cust.get("name") or "").strip()
        if not name or has_garbled_unicode(name) or name.lower() in seen:
            continue
        if "state bank of pakistan" in name.lower():
            continue
        seen.add(name.lower())
        cust["name"] = name
        old_sym = cust.get("psx_symbol")
        sym, _ = validate_symbol(name, old_sym, official_dir, dir_tokens)
        if sym == own_sym:
            sym = None
        track_sym_change(old_sym, sym)
        cust["psx_symbol"] = sym
        clean_cust.append(cust)
    data["customers"] = clean_cust

    # 5. Competitors
    seen = set()
    clean_comp = []
    for comp in data.get("competitors") or []:
        raw_name = (comp.get("name") or "").strip()
        fixed_name = NAME_TYPO_FIXES.get(raw_name.lower(), raw_name)
        low = fixed_name.lower()
        if not fixed_name or has_garbled_unicode(fixed_name) or low in seen:
            continue
        if any(re.search(p, low) for p in PLACEHOLDER_COMPETITOR_NAME_PATTERNS):
            stats["competitors_removed"] += 1
            continue
        old_sym = comp.get("psx_symbol")
        sym, _ = validate_symbol(fixed_name, old_sym, official_dir, dir_tokens)
        if sym == own_sym:
            stats["competitors_removed"] += 1
            continue
        track_sym_change(old_sym, sym)
        seen.add(low)
        comp["name"] = fixed_name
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

    wrapper = json.loads(db_path.read_text(encoding="utf-8"))
    stocks = wrapper.get("stocks", {})
    official_dir = build_official_psx_directory(stocks)
    dir_tokens = {
        sym: [core_tokens(alias) for alias in aliases]
        for sym, aliases in official_dir.items()
    }

    stats = {
        "companies_cleaned": 0,
        "tickers_fixed": 0,
        "suppliers_removed": 0,
        "assoc_removed": 0,
        "competitors_removed": 0,
        "garbled_removed": 0,
    }

    for sym, entry in stocks.items():
        if entry.get("status") == "completed" and entry.get("data"):
            entry["data"] = clean_company_data(entry["data"], official_dir, dir_tokens, stats)
            stats["companies_cleaned"] += 1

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

    print("\n=== CLEAN REPORT (v2.2) ===")
    for k, v in stats.items():
        print(f"  {k}: {v}")
    print(f"Saved cleaned DB -> {db_path}")


if __name__ == "__main__":
    main()

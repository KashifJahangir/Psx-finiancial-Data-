import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

try:
    import pymupdf as fitz
except ImportError:
    import fitz

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

# Comprehensive PSX listed directory so listed_symbol resolves accurately for subsidiaries & associates
BUILTIN_PSX_NAMES = {
    "ABL": "Allied Bank Limited",
    "ABOT": "Abbott Laboratories (Pakistan) Limited",
    "ACPL": "Attock Cement Pakistan Limited",
    "AGHA": "Agha Steel Industries Limited",
    "AGP": "AGP Limited",
    "AGTL": "Al-Ghazi Tractors Limited",
    "AHCL": "Arif Habib Corporation Limited",
    "AHL": "Arif Habib Limited",
    "AICL": "Adamjee Insurance Company Limited",
    "AIRLINK": "Air Link Communication Limited",
    "AKBL": "Askari Bank Limited",
    "APL": "Attock Petroleum Limited",
    "ASML": "Aisha Steel Mills Limited",
    "ASTL": "Amreli Steels Limited",
    "ATLH": "Atlas Honda Limited",
    "ATRL": "Attock Refinery Limited",
    "AVN": "Avanceon Limited",
    "BAFL": "Bank Alfalah Limited",
    "BAHL": "Bank AL Habib Limited",
    "BCL": "Bolan Castings Limited",
    "BFBIO": "BF Biosciences Limited",
    "BGL": "Balochistan Glass Limited",
    "BML": "Bank Makramah Limited",
    "BNWM": "Bannu Woollen Mills Limited",
    "BOP": "The Bank of Punjab",
    "BWCL": "Bestway Cement Limited",
    "CHCC": "Cherat Cement Company Limited",
    "CNERGY": "Cnergyico PK Limited",
    "COLG": "Colgate-Palmolive (Pakistan) Limited",
    "CPHL": "Citi Pharma Limited",
    "CSAP": "Crescent Steel & Allied Products Limited",
    "DCR": "Dolmen City REIT",
    "DGKC": "D.G. Khan Cement Company Limited",
    "EFERT": "Engro Fertilizers Limited",
    "EFUG": "EFU General Insurance Limited",
    "EFUL": "EFU Life Assurance Limited",
    "ENGROH": "Engro Holdings Limited",
    "EPCL": "Engro Polymer & Chemicals Limited",
    "EPQL": "Engro Powergen Qadirpur Limited",
    "FABL": "Faysal Bank Limited",
    "FATIMA": "Fatima Fertilizer Company Limited",
    "FCCL": "Fauji Cement Company Limited",
    "FEROZ": "Ferozsons Laboratories Limited",
    "FFC": "Fauji Fertilizer Company Limited",
    "FFL": "Fauji Foods Limited",
    "FHAM": "First Habib Modaraba",
    "GADT": "Gadoon Textile Mills Limited",
    "GAL": "Ghandhara Automobiles Limited",
    "GATM": "Gul Ahmed Textile Mills Limited",
    "GHGL": "Ghani Glass Limited",
    "GHNI": "Ghandhara Industries Limited",
    "GLAXO": "GlaxoSmithKline Pakistan Limited",
    "HALEON": "Haleon Pakistan Limited",
    "HBL": "Habib Bank Limited",
    "HCAR": "Honda Atlas Cars (Pakistan) Limited",
    "HGFA": "HBL Growth Fund",
    "HINOON": "Highnoon Laboratories Limited",
    "HMB": "Habib Metropolitan Bank Limited",
    "HUBC": "The Hub Power Company Limited",
    "IBFL": "Ibrahim Fibres Limited",
    "IBLHL": "IBL HealthCare Limited",
    "IGIHL": "IGI Holdings Limited",
    "IGIL": "IGI Life Insurance Limited",
    "ILP": "Interloop Limited",
    "INDU": "Indus Motor Company Limited",
    "INIL": "International Industries Limited",
    "ISL": "International Steels Limited",
    "JDWS": "JDW Sugar Mills Limited",
    "JLICL": "Jubilee Life Insurance Company Limited",
    "JVDC": "Javedan Corporation Limited",
    "KAPCO": "Kot Addu Power Company Limited",
    "KEL": "K-Electric Limited",
    "KOHC": "Kohat Cement Company Limited",
    "KTML": "Kohinoor Textile Mills Limited",
    "LCI": "Lucky Core Industries Limited",
    "LUCK": "Lucky Cement Limited",
    "MACFL": "Macpac Films Limited",
    "MARI": "Mari Energies Limited",
    "MCB": "MCB Bank Limited",
    "MEBL": "Meezan Bank Limited",
    "MLCF": "Maple Leaf Cement Factory Limited",
    "MTL": "Millat Tractors Limited",
    "MUGHAL": "Mughal Iron & Steel Industries Limited",
    "MUREB": "Murree Brewery Company Limited",
    "NATF": "National Foods Limited",
    "NBP": "National Bank of Pakistan",
    "NCL": "Nishat (Chunian) Limited",
    "NCPL": "Nishat Chunian Power Limited",
    "NESTLE": "Nestle Pakistan Limited",
    "NETSOL": "NetSol Technologies Limited",
    "NML": "Nishat Mills Limited",
    "NPL": "Nishat Power Limited",
    "NRL": "National Refinery Limited",
    "OGDC": "Oil & Gas Development Company Limited",
    "PAEL": "Pak Elektron Limited",
    "PAKRI": "Pakistan Reinsurance Company Limited",
    "PAKT": "Pakistan Tobacco Company Limited",
    "PCAL": "Pakistan Cables Limited",
    "PGLC": "Pak-Gulf Leasing Company Limited",
    "PIBTL": "Pakistan International Bulk Terminal Limited",
    "PICT": "Pakistan International Container Terminal Limited",
    "PIOC": "Pioneer Cement Limited",
    "PKGS": "Packages Limited",
    "PNSC": "Pakistan National Shipping Corporation",
    "POL": "Pakistan Oilfields Limited",
    "POWER": "Power Cement Limited",
    "PPL": "Pakistan Petroleum Limited",
    "PRL": "Pakistan Refinery Limited",
    "PSEL": "Pakistan Services Limited",
    "PSO": "Pakistan State Oil Company Limited",
    "PSX": "Pakistan Stock Exchange Limited",
    "PTC": "Pakistan Telecommunication Company Limited",
    "SAZEW": "Sazgar Engineering Works Limited",
    "SCBPL": "Standard Chartered Bank (Pakistan) Limited",
    "SEARL": "The Searle Company Limited",
    "SHFA": "Shifa International Hospitals Limited",
    "SMCL": "Safe Mix Concrete Limited",
    "SNGP": "Sui Northern Gas Pipelines Limited",
    "SPEL": "Synthetic Products Enterprises Limited",
    "SRVI": "Service Industries Limited",
    "SSGC": "Sui Southern Gas Company Limited",
    "SSOM": "S.S. Oil Mills Limited",
    "STCL": "Shabbir Tiles & Ceramics Limited",
    "SYS": "Systems Limited",
    "TGL": "Tariq Glass Industries Limited",
    "THALL": "Thal Limited",
    "TPL": "TPL Corp Limited",
    "TPLI": "TPL Insurance Limited",
    "TPLP": "TPL Properties Limited",
    "TPLRF1": "TPL REIT Fund I",
    "TPLT": "TPL Trakker Limited",
    "TRG": "TRG Pakistan Limited",
    "TRIBL": "Tri-Pack Films Limited",
    "UBL": "United Bank Limited",
    "UNITY": "Unity Foods Limited",
    "UPFL": "Unilever Pakistan Foods Limited",
    "YOUW": "Yousaf Weaving Mills Limited",
}

ENTITY_SUFFIX_PATTERN = (
    r"(?:\(Private\)\s+Limited|\(Pvt\.?\)\s+Limited|\(Pvt\.?\)\s+Ltd\.?|"
    r"\(SMC-Private\)\s+Limited|Limited|Ltd\.?|Corporation|Corp\.?|"
    r"Company|Co\.?|Holdings?|Industries|Bank|Modaraba|Fund|REIT|"
    r"Enterprises|Ventures|Energy|Power|Generation|Cement|Textiles?|Mills|"
    r"Chemicals?|Pharma(?:ceuticals)?|Insurance|Technologies|Systems|"
    r"Telecom(?:munications)?|Logistics|Properties|Developers|Foods|"
    r"Motors|Automobiles|Steel|Refinery|Petroleum|Fertilizers?|Securities|"
    r"Asset\s+Management|Microfinance|Leasing|Exchange|Coal|Mining|"
    r"Transmission|Services|Solutions|PLC|LLC|Inc\.?|GmbH|DMCC|FZCO|FZE|B\.V\.)"
)

ENTITY_SUFFIX_RE = re.compile(rf"\b{ENTITY_SUFFIX_PATTERN}\b", re.I)

# Trims trailing descriptions after the legal corporate suffix
TRIM_AFTER_SUFFIX_RE = re.compile(
    rf"^(.+?\b{ENTITY_SUFFIX_PATTERN})(?:\s*\([A-Z0-9&\-]{{2,12}}\))?(?:[\s,\-\–\—\.\:\(\/].*)?$",
    re.I,
)

NOISE_WORDS = {
    "total", "sub-total", "subtotal", "balance", "balances", "carrying", "cost",
    "rupees", "pkr", "usd", "assets", "liabilities", "equity", "shareholding",
    "percentage", "holding", "effective", "direct", "indirect", "note", "notes",
    "annexure", "schedule", "particulars", "description", "country", "incorporation",
    "nature", "business", "principal", "activity", "status", "audited", "unaudited",
    "march", "june", "september", "december", "january", "february", "april", "may",
    "july", "august", "october", "november", "page", "report", "annual", "financial",
    "statements", "consolidated", "unconsolidated", "separate", "group", "parent",
    "subsidiary", "subsidiaries", "associate", "associates", "associated",
    "undertaking", "undertakings", "joint", "venture", "investment", "investments",
    "shares", "ordinary", "voting", "interest", "ownership", "control", "board",
    "directors", "auditors", "chartered", "accountants", "pakistan", "karachi",
    "lahore", "islamabad", "peshawar", "rawalpindi", "faisalabad", "multan",
    "impairment", "provision", "dividend", "profit", "loss", "capital", "paid",
    "cdc", "trustee", "mutual", "nit", "shareholders", "category", "categories",
    "kibor", "markup", "mark-up", "revenue", "turnover", "capacity", "utilisation",
    "utilization", "borrowing", "loan", "facility", "deposit", "receivable", "payable",
}

BANNED_PAGE_PHRASES = (
    "pattern of shareholding",
    "categories of shareholders",
    "cdc - trustee",
    "dccl - trustee",
    "mcbfsl - trustee",
    "shareholders holding five percent",
    "shareholders holding 5%",
    "shareholders holding 10%",
    "key operating and financial data",
    "financial highlights",
    "horizontal analysis",
    "vertical analysis",
    "statement of value addition",
)


def normalize_name(name: str) -> str:
    name = name.lower()
    name = re.sub(r"\(.*?\)", " ", name)
    for token in [
        "limited", "ltd.", "ltd", "private", "pvt.", "pvt", "(pvt)",
        "corporation", "corp.", "corp", "company", "co.", "the ",
        "&", "and", ".", ",", "-", "/"
    ]:
        name = name.replace(token, " ")
    return re.sub(r"\s+", " ", name).strip()


def fetch_all_psx_symbols() -> tuple[dict, dict]:
    symbol_to_name = dict(BUILTIN_PSX_NAMES)
    norm_to_symbol = {normalize_name(v): k for k, v in symbol_to_name.items() if len(normalize_name(v)) >= 4}

    try:
        resp = SESSION.get(
            "https://dps.psx.com.pk/symbols",
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            timeout=20,
            verify=False,
        )
        if resp.status_code == 200 and resp.text.strip().startswith("["):
            for item in resp.json():
                if item.get("isDebt"):
                    continue
                sym = item.get("symbol", "").strip().upper()
                comp_name = item.get("name", "").strip()
                if sym and comp_name and "-" not in sym:
                    symbol_to_name.setdefault(sym, comp_name)
                    norm = normalize_name(comp_name)
                    if len(norm) >= 4:
                        norm_to_symbol[norm] = sym
    except Exception:
        pass

    return norm_to_symbol, symbol_to_name


def fetch_kse100_constituents(norm_to_symbol: dict, symbol_to_name: dict) -> list[dict]:
    constituents = []
    seen = set()

    for url in ["https://dps.psx.com.pk/indices/KSE100", "https://dps.psx.com.pk/indices"]:
        try:
            resp = SESSION.get(url, timeout=25, verify=False)
            soup = BeautifulSoup(resp.text, "lxml")

            for row in soup.select("table tr"):
                cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
                if len(cols) >= 2:
                    sym = cols[0].strip().upper()
                    name = cols[1].strip()
                    if re.fullmatch(r"[A-Z0-9]{2,12}", sym) and sym not in {"SYMBOL", "INDEX", "KSE100"}:
                        if sym not in seen and len(name) >= 4:
                            seen.add(sym)
                            clean_comp = symbol_to_name.get(sym, name)
                            symbol_to_name.setdefault(sym, clean_comp)
                            norm = normalize_name(clean_comp)
                            if len(norm) >= 4:
                                norm_to_symbol.setdefault(norm, sym)
                            constituents.append({
                                "symbol": sym,
                                "company_name": clean_comp,
                            })
            if len(constituents) >= 90:
                break
        except Exception as e:
            print(f"[WARN] Failed fetching KSE-100 from {url}: {e}")

    return constituents[:100]


def extract_year_from_text(text: str) -> int:
    years = [int(y) for y in re.findall(r"\b(202[0-9])\b", text)]
    return max(years) if years else 0


def parse_report_links_from_html(html: str, base_url: str, strict_annual_word: bool = True) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    found = []

    interim_pattern = re.compile(
        r"\b(?:Quarterly|Quarter|Half[\s\-]?Yearly|Half[\s\-]?Year|Interim|"
        r"1Q|2Q|3Q|Q1|Q2|Q3|HY|9M|6M|3M|First\s+Quarter|Second\s+Quarter|Third\s+Quarter)\b",
        re.I,
    )

    for row in soup.select("table tr"):
        row_text = re.sub(r"\s+", " ", row.get_text(" ", strip=True))
        if not row_text or interim_pattern.search(row_text):
            continue

        if strict_annual_word and not re.search(r"\bAnnual\b", row_text, re.I):
            continue

        for a in row.find_all("a", href=True):
            href = a["href"].strip()
            if "DownloadPDF.php" in href or "/download/document/" in href or ".pdf" in href.lower():
                full_url = urljoin(base_url, href)
                year = extract_year_from_text(row_text)
                found.append({
                    "url": full_url,
                    "label": row_text[:120],
                    "year": year,
                })

    dedup = {}
    for item in found:
        dedup.setdefault(item["url"], item)
    return sorted(dedup.values(), key=lambda x: x["year"], reverse=True)


def build_financials_portal_index() -> dict[str, list[dict]]:
    """
    Pre-indexes Annual Report PDFs from financials.psx.com.pk across 2026 & 2025
    so December-31 year-end companies (ENGROH, EFERT, FFC, HBL, UBL, etc.) are covered.
    """
    index: dict[str, list[dict]] = {}
    for year in [2026, 2025]:
        for payload in [{"year": str(year), "report_type": "Annual"}, None]:
            try:
                if payload:
                    resp = SESSION.post("https://financials.psx.com.pk/", data=payload, timeout=30, verify=False)
                else:
                    resp = SESSION.get("https://financials.psx.com.pk/", timeout=30, verify=False)
                if resp.status_code != 200:
                    continue

                soup = BeautifulSoup(resp.text, "lxml")
                for row in soup.select("table tr"):
                    row_txt = re.sub(r"\s+", " ", row.get_text(" ", strip=True))
                    if not row_txt or re.search(r"\b(?:Quarterly|Half|1Q|2Q|3Q|9M|6M|3M)\b", row_txt, re.I):
                        continue

                    # Look for "(SYMBOL)" or standalone ticker in first two cells
                    sym_match = re.search(r"\(([A-Z0-9]{2,12})\)", row_txt)
                    sym = sym_match.group(1) if sym_match else ""
                    if not sym:
                        cells = [c.get_text(" ", strip=True).upper() for c in row.find_all("td")[:2]]
                        for c in cells:
                            if re.fullmatch(r"[A-Z0-9]{2,12}", c) and not c.isdigit():
                                sym = c
                                break
                    if not sym:
                        continue

                    for a in row.find_all("a", href=True):
                        href = a["href"].strip()
                        if "DownloadPDF.php" in href or ".pdf" in href.lower():
                            full_url = urljoin("https://financials.psx.com.pk/", href)
                            index.setdefault(sym, []).append({
                                "url": full_url,
                                "label": row_txt[:120],
                                "year": extract_year_from_text(row_txt) or year,
                            })
            except Exception:
                pass

    for sym, items in index.items():
        dedup = {}
        for it in items:
            dedup.setdefault(it["url"], it)
        index[sym] = sorted(dedup.values(), key=lambda x: x["year"], reverse=True)
    return index


def fetch_company_annual_pdfs(symbol: str, portal_index: dict[str, list[dict]]) -> list[dict]:
    company_urls = [
        f"https://dps.psx.com.pk/company/{symbol}",
        f"https://dps.psx.com.pk/company/reports/{symbol}",
    ]

    for url in company_urls:
        try:
            resp = SESSION.get(url, timeout=25, verify=False)
            if resp.status_code != 200:
                continue

            reports = parse_report_links_from_html(resp.text, url, strict_annual_word=True)
            if reports:
                return reports

            reports = parse_report_links_from_html(resp.text, url, strict_annual_word=False)
            if reports:
                return reports
        except Exception:
            pass

    if portal_index.get(symbol):
        return portal_index[symbol]

    # Fallback: PSX Announcements endpoint (without restrictive query so "Transmission of Annual Report" matches)
    try:
        resp = SESSION.post(
            "https://dps.psx.com.pk/announcements",
            data={"type": "C", "symbol": symbol, "query": "", "count": "40", "offset": "0"},
            headers={"X-Requested-With": "XMLHttpRequest"},
            timeout=25,
            verify=False,
        )
        if resp.status_code == 200 and resp.text.strip():
            reports = parse_report_links_from_html(
                resp.text, "https://dps.psx.com.pk/announcements", strict_annual_word=True
            )
            if reports:
                return reports
    except Exception:
        pass

    return []


def clean_entity_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw).strip(" :-–—•*·|0123456789.)(")
    # Remove leading bullet/numbering/table category prefixes
    name = re.sub(
        r"^(?:[ivx]+|[a-z]|\d+)\s*[\)\.\-:]\s*",
        "",
        name,
        flags=re.I,
    ).strip()
    name = re.sub(
        r"^(?:Subsidiaries|Subsidiary|Associates|Associated\s+Companies|Joint\s+Ventures|"
        r"Unlisted\s+Companies|Listed\s+Companies|Direct|Indirect|Note\s+\d+(?:\s+\d+)*|"
        r"Holding\s+Company|Parent\s+Company|Group\s+Structure|Company)\s*[\-\:\–]?\s*",
        "",
        name,
        flags=re.I,
    ).strip()

    # Trim any trailing descriptions after the legal corporate suffix
    trim_match = TRIM_AFTER_SUFFIX_RE.match(name)
    if trim_match:
        name = trim_match.group(1).strip()

    return name.strip(" ,;:-–—•*·|")


def is_valid_entity_name(name: str, parent_name: str) -> bool:
    if len(name) < 6 or len(name) > 85:
        return False
    if normalize_name(name) == normalize_name(parent_name):
        return False

    # Reject prose sentences, dates, financial line items, and mutual fund trustees
    if re.match(
        r"^(?:The\s+|This\s+|During\s+|As\s+at\s+|On\s+|In\s+|For\s+|Note\s+|Total|Subtotal|"
        r"Average|Cash|Bank|Revenue|Turnover|Cement|Energy|Purchase|Dividend|Borrowing|"
        r"CDC|MCBFSL|DCCL|Trustee|Central\s+Depository|National\s+Investment\s+Trust|"
        r"Share\s*holders?|Unit\s*holders?|Certificate\s*holders?|Insurance\s+Companies|"
        r"Modarabas|Financial\s+Institutions|Foreign\s+Corporate|General\s+Public)\b",
        name,
        re.I,
    ):
        return False

    if re.search(r"\b(?:Rs\.?|PKR|USD|KIBOR|million|billion|percentage|shareholding|note\s+\d)\b", name, re.I):
        return False

    # Reject if > 2 digits inside the company name (e.g. share counts or dates)
    if len(re.findall(r"\d", name)) > 2:
        return False

    words = [w.lower() for w in re.findall(r"[A-Za-z]+", name)]
    if len(words) < 2 or len(words) > 10:
        return False
    if sum(1 for w in words if w in NOISE_WORDS) > len(words) * 0.40:
        return False

    return bool(ENTITY_SUFFIX_RE.search(name))


def is_upstream_parent_context(context: str, entity_name: str, parent_name: str) -> bool:
    """Returns True if the text describes <entity_name> as the PARENT/HOLDING owner of <parent_name>."""
    esc_ent = re.escape(entity_name.split()[0])
    esc_par = re.escape(parent_name.split()[0])
    patterns = [
        rf"{esc_par}.{{0,80}}\bsubsidiary\s+of\b.{{0,60}}{esc_ent}",
        rf"{esc_ent}.{{0,60}}\b(?:is\s+the\s+|ultimate\s+)?(?:holding|parent)\s+(?:company|bank)\b",
        rf"\b(?:holding|parent)\s+(?:company|bank)\b.{{0,40}}{esc_ent}",
        rf"{esc_ent}.{{0,50}}\bowns\s+and\s+controls\b",
        r"\bgovernment\s+of\s+pakistan\b",
    ]
    return any(re.search(p, context, re.I) for p in patterns)


def resolve_listed_ticker(entity_name: str, norm_to_symbol: dict) -> str | None:
    norm = normalize_name(entity_name)
    if not norm:
        return None
    if norm in norm_to_symbol:
        return norm_to_symbol[norm]
    for known_norm, sym in norm_to_symbol.items():
        if len(known_norm) >= 8 and (norm == known_norm or norm.startswith(known_norm + " ")):
            return sym
    return None


def classify_relationship(holding_pct: float, context_snippet: str) -> str:
    if re.search(r"\bjoint\s+venture\b", context_snippet, re.I):
        return "Joint Venture"
    if holding_pct > 50.0 or re.search(r"\bsubsidiar(?:y|ies)\b|\bwholly[\s\-]owned\b", context_snippet, re.I):
        return "Subsidiary"
    return "Associate"


def parse_pct_cell(cell_text: str, allow_bare_number: bool) -> float | None:
    txt = cell_text.strip()
    m = re.fullmatch(r"(\d{1,3}(?:\.\d{1,4})?)\s*%", txt)
    if m:
        val = float(m.group(1))
        return val if 0.0 < val <= 100.0 else None
    if allow_bare_number:
        m2 = re.fullmatch(r"(100(?:\.0{1,4})?|[1-9]?\d\.\d{1,4}|[1-9]\d)", txt)
        if m2:
            val = float(m2.group(1))
            return val if 0.0 < val <= 100.0 else None
    return None


def extract_from_tables(
    page,
    page_text: str,
    parent_symbol: str,
    parent_name: str,
    norm_to_symbol: dict,
) -> list[dict]:
    """Uses PyMuPDF structured table detection to extract multi-column subsidiary/associate tables."""
    results = []
    try:
        tables = page.find_tables()
    except Exception:
        return []

    for tab in tables:
        rows = tab.extract()
        if not rows or len(rows) < 2:
            continue

        # Check top 3 rows for percentage column headers
        header_text = " ".join(
            str(c or "") for r in rows[:3] for c in r
        ).lower()
        pct_col_indices = set()
        for r in rows[:3]:
            for col_i, cell in enumerate(r):
                c_low = str(cell or "").lower()
                if any(k in c_low for k in ("%", "holding", "shareholding", "ownership", "interest", "equity")):
                    pct_col_indices.add(col_i)

        allow_bare_in_table = bool(pct_col_indices) or ("%" in header_text)

        for row in rows[1:]:
            cells = [re.sub(r"\s+", " ", str(c or "")).strip() for c in row]
            if not any(cells):
                continue

            row_joined = " | ".join(cells)
            if is_upstream_parent_context(row_joined, row_joined, parent_name):
                continue

            entity_candidate = ""
            pct_candidate = None

            for col_i, cell in enumerate(cells):
                if not cell:
                    continue
                if not entity_candidate:
                    cleaned = clean_entity_name(cell)
                    if is_valid_entity_name(cleaned, parent_name):
                        entity_candidate = cleaned
                        continue

                allow_bare = allow_bare_in_table and (not pct_col_indices or col_i in pct_col_indices)
                val = parse_pct_cell(cell, allow_bare_number=allow_bare)
                if val is not None and pct_candidate is None:
                    pct_candidate = val

            if entity_candidate and pct_candidate is not None:
                if is_upstream_parent_context(row_joined + " " + page_text[:600], entity_candidate, parent_name):
                    continue
                listed_sym = resolve_listed_ticker(entity_candidate, norm_to_symbol)
                if listed_sym == parent_symbol:
                    continue

                results.append({
                    "name": entity_candidate,
                    "listed_symbol": listed_sym,
                    "relationship": classify_relationship(pct_candidate, row_joined + " " + page_text[:400]),
                    "holding_pct": round(pct_candidate, 2),
                })

    return results


def extract_from_text_blocks(
    page_text: str,
    parent_symbol: str,
    parent_name: str,
    norm_to_symbol: dict,
) -> list[dict]:
    """Fallback text-window parser for narrative disclosures & borderless PDF tables."""
    results = []

    section_triggers = list(
        re.finditer(
            r"(?:subsidiar(?:y|ies)|associated\s+(?:compan(?:y|ies)|undertakings?)|"
            r"effective\s+holding|percentage\s+of\s+holding|long[\s\-]term\s+investments|"
            r"ownership\s+interest|voting\s+interest)",
            page_text,
            re.I,
        )
    )
    if not section_triggers:
        return []

    windows = []
    for m in section_triggers:
        start = max(0, m.start() - 200)
        end = min(len(page_text), m.end() + 2200)
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))

    for start, end in windows:
        block = page_text[start:end]

        # Line-by-line / inline entity + percentage
        matches_with_pct = re.finditer(
            r"([A-Z][A-Za-z0-9\s\(\)\.\-&',]{5,85}?)"
            r"(?:\s+(?:Pakistan|UAE|U\.A\.E\.|UK|U\.K\.|USA|U\.S\.A\.|Zurich|Switzerland|Mauritius|Netherlands|Singapore|Bahrain|Oman|Saudi Arabia|Subsidiary|Associate|Unquoted|Quoted))?"
            r"\s+(\d{1,3}(?:\.\d{1,4})?)\s*%",
            block,
        )
        for m in matches_with_pct:
            raw_entity = clean_entity_name(m.group(1))
            pct = float(m.group(2))
            if pct <= 0.0 or pct > 100.0 or not is_valid_entity_name(raw_entity, parent_name):
                continue

            ctx = block[max(0, m.start() - 140): min(len(block), m.end() + 140)]
            if is_upstream_parent_context(ctx, raw_entity, parent_name):
                continue

            listed_sym = resolve_listed_ticker(raw_entity, norm_to_symbol)
            if listed_sym == parent_symbol:
                continue

            results.append({
                "name": raw_entity,
                "listed_symbol": listed_sym,
                "relationship": classify_relationship(pct, ctx),
                "holding_pct": round(pct, 2),
            })

        # Wholly-owned narrative disclosure
        narrative_wholly = re.finditer(
            r"(?:wholly[\s\-]owned\s+subsidiary|100%\s+(?:owned\s+)?subsidiary)[^A-Z]{0,25}"
            r"([A-Z][A-Za-z0-9\s\(\)\.\-&',]{5,85}?(?:Limited|Ltd\.?|Corporation|Holdings?|Bank|Company|Securities|Management))",
            block,
        )
        for m in narrative_wholly:
            raw_entity = clean_entity_name(m.group(1))
            if not is_valid_entity_name(raw_entity, parent_name):
                continue
            ctx = block[max(0, m.start() - 120): min(len(block), m.end() + 120)]
            if is_upstream_parent_context(ctx, raw_entity, parent_name):
                continue
            listed_sym = resolve_listed_ticker(raw_entity, norm_to_symbol)
            if listed_sym == parent_symbol:
                continue

            results.append({
                "name": raw_entity,
                "listed_symbol": listed_sym,
                "relationship": "Subsidiary",
                "holding_pct": 100.0,
            })

    return results


def parse_company_annual_report(
    pdf_url: str,
    symbol: str,
    company_name: str,
    norm_to_symbol: dict,
) -> tuple[list[dict], str]:
    merged: dict[str, dict] = {}
    report_period = ""

    try:
        resp = SESSION.get(pdf_url, timeout=50, verify=False)
        resp.raise_for_status()
        if b"%PDF" not in resp.content[:1024]:
            return [], ""

        doc = fitz.open(stream=resp.content, filetype="pdf")

        # Scan first 12 pages for report period
        front_text = " ".join(doc[i].get_text("text") for i in range(min(12, len(doc))))
        period_match = re.search(
            r"(?:year|period)\s+ended\s+([A-Za-z]+\s+\d{1,2},?\s+20\d{2}|\d{1,2}[\-/][A-Za-z0-9]+[\-/]20\d{2})",
            front_text,
            re.I,
        )
        if period_match:
            report_period = re.sub(r"\s+", " ", period_match.group(1)).strip()

        for page_idx in range(len(doc)):
            page = doc[page_idx]
            page_text = page.get_text("text")
            lower_txt = page_text.lower()

            if any(ban in lower_txt for ban in BANNED_PAGE_PHRASES):
                continue

            if not any(
                kw in lower_txt
                for kw in (
                    "subsidiar", "associated", "effective holding",
                    "percentage of holding", "long-term investment", "long term investment",
                    "ownership interest", "voting interest", "group structure"
                )
            ):
                continue

            table_items = extract_from_tables(page, page_text, symbol, company_name, norm_to_symbol)
            text_items = extract_from_text_blocks(page_text, symbol, company_name, norm_to_symbol)

            for item in table_items + text_items:
                key = normalize_name(item["name"])
                if not key or key == normalize_name(company_name):
                    continue
                if key not in merged:
                    merged[key] = item
                else:
                    # Keep listed_symbol if found and prefer shorter canonical name
                    if merged[key]["listed_symbol"] is None and item["listed_symbol"]:
                        merged[key]["listed_symbol"] = item["listed_symbol"]
                    if len(item["name"]) < len(merged[key]["name"]):
                        merged[key]["name"] = item["name"]

        doc.close()
    except Exception as e:
        print(f"   [WARN] Failed parsing PDF for {symbol} ({pdf_url}): {e}")

    holdings_list = sorted(merged.values(), key=lambda x: x["holding_pct"], reverse=True)
    return holdings_list, report_period


def main():
    print("1. Fetching PSX symbol directory & KSE-100 index constituents...")
    norm_to_symbol, symbol_to_name = fetch_all_psx_symbols()
    kse100 = fetch_kse100_constituents(norm_to_symbol, symbol_to_name)
    print(f"   Found {len(kse100)} KSE-100 constituents ({len(symbol_to_name)} PSX symbols indexed).")

    print("2. Indexing financials.psx.com.pk Annual Reports...")
    portal_index = build_financials_portal_index()
    print(f"   Pre-indexed {len(portal_index)} companies from PSX Financials portal.")

    companies_output = {}
    companies_with_subsidiaries = 0
    total_entities_extracted = 0

    for idx, comp in enumerate(kse100, start=1):
        sym = comp["symbol"]
        comp_name = comp["company_name"]
        print(f"[{idx}/{len(kse100)}] Processing {sym} - {comp_name}...")

        candidates = fetch_company_annual_pdfs(sym, portal_index)
        if not candidates:
            print(f"   No Annual Report PDF found for {sym}.")
            companies_output[sym] = {
                "symbol": sym,
                "company_name": comp_name,
                "report_period": "",
                "source_pdf": "",
                "total_holdings_count": 0,
                "subsidiaries_and_associates": [],
            }
            continue

        print(f"   Found {len(candidates)} annual report PDFs (latest: {candidates[0]['url']})")
        best_holdings = []
        used_pdf = candidates[0]["url"]
        used_period = ""

        for rep in candidates[:2]:
            holdings, period = parse_company_annual_report(rep["url"], sym, comp_name, norm_to_symbol)
            if period and not used_period:
                used_period = period
            if holdings:
                best_holdings = holdings
                used_pdf = rep["url"]
                if period:
                    used_period = period
                break

        if best_holdings:
            companies_with_subsidiaries += 1
            total_entities_extracted += len(best_holdings)
            print(f"   Extracted {len(best_holdings)} clean subsidiaries/associates for {sym}.")

        companies_output[sym] = {
            "symbol": sym,
            "company_name": comp_name,
            "report_period": used_period,
            "source_pdf": used_pdf,
            "total_holdings_count": len(best_holdings),
            "subsidiaries_and_associates": best_holdings,
        }
        time.sleep(0.45)

    os.makedirs("data", exist_ok=True)
    payload = {
        "last_updated_utc": datetime.now(timezone.utc).isoformat(),
        "index": "KSE-100",
        "total_kse100_companies": len(kse100),
        "companies_with_subsidiaries": companies_with_subsidiaries,
        "total_subsidiaries_and_associates": total_entities_extracted,
        "companies": companies_output,
    }

    out_path = "data/kse100_subsidiaries.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    print(
        f"\nDone! Saved {out_path}: {companies_with_subsidiaries}/{len(kse100)} KSE-100 companies "
        f"with {total_entities_extracted} subsidiaries/associates."
    )


if __name__ == "__main__":
    main()

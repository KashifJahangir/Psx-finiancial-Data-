import json
import os
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urljoin

try:
    import pymupdf as fitz
except ImportError:
    import fitz

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://dps.psx.com.pk/",
}


def create_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=4,
        connect=4,
        read=4,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(BASE_HEADERS)
    return session


SESSION = create_session()


def safe_request(method: str, url: str, **kwargs) -> requests.Response | None:
    kwargs.setdefault("timeout", 30)
    kwargs.setdefault("verify", False)
    for attempt in range(1, 5):
        try:
            resp = SESSION.request(method, url, **kwargs)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * attempt + random.uniform(0.2, 0.8))
                continue
            return resp
        except Exception as e:
            if attempt == 4:
                print(f"   [WARN] Request failed after 4 attempts ({url}): {e}")
                return None
            time.sleep(1.5 * attempt + random.uniform(0.3, 1.0))
    return None


BUILTIN_KSE100 = [
    ("ABL", "Allied Bank Limited"),
    ("ABOT", "Abbott Laboratories (Pakistan) Limited"),
    ("AGP", "AGP Limited"),
    ("AHCL", "Arif Habib Corporation Limited"),
    ("AICL", "Adamjee Insurance Company Limited"),
    ("AIRLINK", "Air Link Communication Limited"),
    ("AKBL", "Askari Bank Limited"),
    ("APL", "Attock Petroleum Limited"),
    ("ATLH", "Atlas Honda Limited"),
    ("ATRL", "Attock Refinery Limited"),
    ("AVN", "Avanceon Limited"),
    ("BAFL", "Bank Alfalah Limited"),
    ("BAHL", "Bank AL Habib Limited"),
    ("BML", "Bank Makramah Limited"),
    ("BNWM", "Bannu Woollen Mills Limited"),
    ("BOP", "The Bank of Punjab"),
    ("BWCL", "Bestway Cement Limited"),
    ("CHCC", "Cherat Cement Company Limited"),
    ("CNERGY", "Cnergyico PK Limited"),
    ("COLG", "Colgate-Palmolive (Pakistan) Limited"),
    ("CPHL", "Citi Pharma Limited"),
    ("DCR", "Dolmen City REIT"),
    ("DGKC", "D.G. Khan Cement Company Limited"),
    ("EFERT", "Engro Fertilizers Limited"),
    ("EFUG", "EFU General Insurance Limited"),
    ("ENGROH", "Engro Holdings Limited"),
    ("EPCL", "Engro Polymer & Chemicals Limited"),
    ("FABL", "Faysal Bank Limited"),
    ("FATIMA", "Fatima Fertilizer Company Limited"),
    ("FCCL", "Fauji Cement Company Limited"),
    ("FFC", "Fauji Fertilizer Company Limited"),
    ("FFL", "Fauji Foods Limited"),
    ("FHAM", "First Habib Modaraba"),
    ("GADT", "Gadoon Textile Mills Limited"),
    ("GAL", "Ghandhara Automobiles Limited"),
    ("GATM", "Gul Ahmed Textile Mills Limited"),
    ("GHGL", "Ghani Glass Limited"),
    ("GHNI", "Ghandhara Industries Limited"),
    ("GLAXO", "GlaxoSmithKline Pakistan Limited"),
    ("HALEON", "Haleon Pakistan Limited"),
    ("HBL", "Habib Bank Limited"),
    ("HCAR", "Honda Atlas Cars (Pakistan) Limited"),
    ("HGFA", "HBL Growth Fund"),
    ("HINOON", "Highnoon Laboratories Limited"),
    ("HMB", "Habib Metropolitan Bank Limited"),
    ("HUBC", "The Hub Power Company Limited"),
    ("IBFL", "Ibrahim Fibres Limited"),
    ("ILP", "Interloop Limited"),
    ("IMAGE", "Image Pakistan Limited"),
    ("INDU", "Indus Motor Company Limited"),
    ("INIL", "International Industries Limited"),
    ("ISL", "International Steels Limited"),
    ("JDWS", "JDW Sugar Mills Limited"),
    ("JVDC", "Javedan Corporation Limited"),
    ("KAPCO", "Kot Addu Power Company Limited"),
    ("KEL", "K-Electric Limited"),
    ("KOHC", "Kohat Cement Company Limited"),
    ("KTML", "Kohinoor Textile Mills Limited"),
    ("LCI", "Lucky Core Industries Limited"),
    ("LUCK", "Lucky Cement Limited"),
    ("MARI", "Mari Energies Limited"),
    ("MCB", "MCB Bank Limited"),
    ("MEBL", "Meezan Bank Limited"),
    ("MLCF", "Maple Leaf Cement Factory Limited"),
    ("MTL", "Millat Tractors Limited"),
    ("MUGHAL", "Mughal Iron & Steel Industries Limited"),
    ("MUREB", "Murree Brewery Company Limited"),
    ("NATF", "National Foods Limited"),
    ("NBP", "National Bank of Pakistan"),
    ("NCPL", "Nishat Chunian Power Limited"),
    ("NESTLE", "Nestle Pakistan Limited"),
    ("NML", "Nishat Mills Limited"),
    ("NPL", "Nishat Power Limited"),
    ("OGDC", "Oil & Gas Development Company Limited"),
    ("PAEL", "Pak Elektron Limited"),
    ("PAKT", "Pakistan Tobacco Company Limited"),
    ("PGLC", "Pak-Gulf Leasing Company Limited"),
    ("PIBTL", "Pakistan International Bulk Terminal Limited"),
    ("PIOC", "Pioneer Cement Limited"),
    ("PKGS", "Packages Limited"),
    ("POL", "Pakistan Oilfields Limited"),
    ("POWER", "Power Cement Limited"),
    ("PPL", "Pakistan Petroleum Limited"),
    ("PSEL", "Pakistan Services Limited"),
    ("PSO", "Pakistan State Oil Company Limited"),
    ("PSX", "Pakistan Stock Exchange Limited"),
    ("PTC", "Pakistan Telecommunication Company Limited"),
    ("SAZEW", "Sazgar Engineering Works Limited"),
    ("SCBPL", "Standard Chartered Bank (Pakistan) Limited"),
    ("SEARL", "The Searle Company Limited"),
    ("SHFA", "Shifa International Hospitals Limited"),
    ("SNGP", "Sui Northern Gas Pipelines Limited"),
    ("SRVI", "Service Industries Limited"),
    ("SSGC", "Sui Southern Gas Company Limited"),
    ("SSOM", "S.S. Oil Mills Limited"),
    ("SYS", "Systems Limited"),
    ("TGL", "Tariq Glass Industries Limited"),
    ("THALL", "Thal Limited"),
    ("TPLRF1", "TPL REIT Fund I"),
    ("TRG", "TRG Pakistan Limited"),
    ("UBL", "United Bank Limited"),
    ("UPFL", "Unilever Pakistan Foods Limited"),
    ("YOUW", "Yousaf Weaving Mills Limited"),
]

BUILTIN_PSX_NAMES = dict(BUILTIN_KSE100) | {
    "ACPL": "Attock Cement Pakistan Limited",
    "AGHA": "Agha Steel Industries Limited",
    "AGIL": "Agriauto Industries Limited",
    "AGTL": "Al-Ghazi Tractors Limited",
    "AHL": "Arif Habib Limited",
    "ASML": "Aisha Steel Mills Limited",
    "ASTL": "Amreli Steels Limited",
    "BCL": "Bolan Castings Limited",
    "BFBIO": "BF Biosciences Limited",
    "BGL": "Balochistan Glass Limited",
    "CEPB": "Century Paper & Board Mills Limited",
    "CPPL": "Cherat Packaging Limited",
    "CSAP": "Crescent Steel & Allied Products Limited",
    "DOL": "Descon Oxychem Limited",
    "EFUL": "EFU Life Assurance Limited",
    "EPQL": "Engro Powergen Qadirpur Limited",
    "EXIDE": "Exide Pakistan Limited",
    "FCEPL": "FrieslandCampina Engro Pakistan Limited",
    "FEROZ": "Ferozsons Laboratories Limited",
    "HSM": "Habib Sugar Mills Limited",
    "IBLHL": "IBL HealthCare Limited",
    "IGIHL": "IGI Holdings Limited",
    "IGIL": "IGI Life Insurance Limited",
    "JLICL": "Jubilee Life Insurance Company Limited",
    "JSBL": "JS Bank Limited",
    "JSCL": "Jahangir Siddiqui & Co. Ltd.",
    "JSGCL": "JS Global Capital Limited",
    "JSIL": "JS Investments Limited",
    "LOTCHEM": "Lotte Chemical Pakistan Limited",
    "LPL": "Lalpir Power Limited",
    "MACFL": "Macpac Films Limited",
    "MERIT": "Merit Packaging Limited",
    "MIRKS": "Mirpurkhas Sugar Mills Limited",
    "NCL": "Nishat (Chunian) Limited",
    "NETSOL": "NetSol Technologies Limited",
    "NRL": "National Refinery Limited",
    "OCTOPUS": "Octopus Digital Limited",
    "PAKRI": "Pakistan Reinsurance Company Limited",
    "PCAL": "Pakistan Cables Limited",
    "PICT": "Pakistan International Container Terminal Limited",
    "PKGP": "Pakgen Power Limited",
    "PNSC": "Pakistan National Shipping Corporation",
    "PRL": "Pakistan Refinery Limited",
    "RPL": "Roshan Packages Limited",
    "SEPL": "Security Papers Limited",
    "SFL": "Sapphire Fibres Limited",
    "SMCL": "Safe Mix Concrete Limited",
    "SNBL": "Soneri Bank Limited",
    "SPEL": "Synthetic Products Enterprises Limited",
    "STCL": "Shabbir Tiles & Ceramics Limited",
    "THCCL": "Thatta Cement Company Limited",
    "TPL": "TPL Corp Limited",
    "TPLI": "TPL Insurance Limited",
    "TPLP": "TPL Properties Limited",
    "TPLT": "TPL Trakker Limited",
    "TREET": "Treet Corporation Limited",
    "TRIBL": "Tri-Pack Films Limited",
    "UNITY": "Unity Foods Limited",
    "WTL": "WorldCall Telecom Limited",
}

STRICT_CORP_SUFFIX = (
    r"(?:\(Private\)\s+Limited|\(Pvt\.?\)\s+Limited|\(Pvt\.?\)\s+Ltd\.?|"
    r"\(SMC-Private\)\s+Limited|Limited|Ltd\.?|Corporation|Corp\.?|Company|Co\.|"
    r"Modaraba|REIT|PLC|LLC|Inc\.?|GmbH|DMCC|FZCO|FZE|B\.V\.|P\.J\.S\.C\.|S\.A\.)"
)

STRICT_END_RE = re.compile(rf"\b{STRICT_CORP_SUFFIX}(?=\s|$|[,\.\)\-])", re.I)

FULL_ENTITY_EXTRACT_RE = re.compile(
    rf"^([A-Z][A-Za-z0-9&\.\-\(\)',\s]{{3,95}}\b{STRICT_CORP_SUFFIX})(?=\s|$|[,\.\)\-])"
)

GENERIC_SINGLE_NOUNS = {
    "steels", "steel", "europe", "asia", "pakistan", "technologies", "technology",
    "industries", "industry", "hospitals", "hospital", "tractors", "tractor",
    "construction", "engineering", "holdings", "holding", "power", "energy",
    "cement", "cements", "motors", "motor", "pharma", "pharmaceuticals",
    "chemicals", "chemical", "textiles", "textile", "mills", "foods", "food",
    "services", "service", "systems", "system", "solutions", "ventures",
    "enterprises", "properties", "minerals", "investments", "investment",
    "securities", "leasing", "modaraba", "bank", "insurance", "limited",
    "private", "company", "corporation", "maintenance", "development",
    "trading", "logistics", "packaging", "fibres", "glass", "oil", "gas",
    "oilfields", "refinery", "fertilizers", "automobiles", "telecom", "mitigation",
    "apartment",
}

ALLOWED_LOWER_CONNECTORS = {"of", "and", "for", "in", "the", "al", "ul", "bin", "de", "la"}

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
    "directors", "director", "auditors", "chartered", "accountants", "pakistan",
    "karachi", "lahore", "islamabad", "peshawar", "rawalpindi", "faisalabad",
    "multan", "impairment", "provision", "dividend", "profit", "loss", "capital",
    "paid", "cdc", "trustee", "mutual", "nit", "shareholders", "category",
    "categories", "kibor", "markup", "mark-up", "revenue", "turnover", "capacity",
    "utilisation", "utilization", "borrowing", "loan", "facility", "deposit",
    "receivable", "payable", "provident", "gratuity", "pension", "superannuation",
    "retirement", "benefit", "employees", "staff", "foundation", "trust", "scheme",
    "merged", "stands", "common", "management", "directorship", "received", "fees",
    "tons", "various", "gain", "losses", "charges", "contingencies", "commitments",
    "self", "credit", "unquoted", "quoted", "listed", "unlisted", "memorandum",
    "document", "disposal", "opportunity", "type", "authority", "centre", "approach",
}

SHAREHOLDING_SECTION_TRIGGERS = (
    "pattern of shareholding",
    "categories of shareholders",
    "categories of certificate holders",
    "cdc - trustee",
    "dccl - trustee",
    "mcbfsl - trustee",
    "shareholders holding five percent",
    "shareholders holding 5%",
    "shareholders holding 10%",
    "certificate holders holding",
)

BANNED_NON_BANK_PAGE_PHRASES = (
    "key operating and financial data",
    "financial highlights",
    "horizontal analysis",
    "vertical analysis",
    "statement of value addition",
    "concentration of credit risk",
    "balances with banks",
    "cash and bank balances",
    "cash at bank",
)

NON_BANK_CASH_CONTEXT_PHRASES = (
    "bank balance",
    "cash at bank",
    "cash and bank",
    "saving account",
    "savings account",
    "current account",
    "term deposit",
    "deposit account",
    "concentration of credit",
    "credit quality",
    "profit rate",
    "markup",
    "mark-up",
    "kibor",
    "remuneration of management",
    "information memorandum",
)

BANK_ONLY_SKIP_PHRASES = (
    "cash and balances with treasury banks",
    "balances with other banks",
    "lendings to financial institutions",
    "concentration of credit risk",
)


def normalize_name(name: str) -> str:
    name = name.lower().replace("baluchistan", "balochistan")
    name = re.sub(r"\(.*?\)", " ", name)
    for token in [
        "limited", "ltd.", "ltd", "private", "pvt.", "pvt", "(pvt)",
        "corporation", "corp.", "corp", "company", "co.", "the ",
        "&", "and", ".", ",", "-", "/"
    ]:
        name = name.replace(token, " ")
    return re.sub(r"\s+", " ", name).strip()


def compact_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize_name(name))


def fetch_all_psx_symbols() -> tuple[dict, dict, dict]:
    symbol_to_name = dict(BUILTIN_PSX_NAMES)
    norm_to_symbol = {}
    compact_to_symbol = {}

    for sym, comp_name in symbol_to_name.items():
        norm = normalize_name(comp_name)
        ck = compact_key(comp_name)
        if len(norm) >= 4:
            norm_to_symbol[norm] = sym
        if len(ck) >= 4:
            compact_to_symbol[ck] = sym

    resp = safe_request(
        "GET",
        "https://dps.psx.com.pk/symbols",
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        timeout=20,
    )
    if resp and resp.status_code == 200 and resp.text.strip().startswith("["):
        try:
            for item in resp.json():
                if item.get("isDebt"):
                    continue
                sym = item.get("symbol", "").strip().upper()
                comp_name = item.get("name", "").strip()
                if sym and comp_name and "-" not in sym:
                    symbol_to_name.setdefault(sym, comp_name)
                    norm = normalize_name(comp_name)
                    ck = compact_key(comp_name)
                    if len(norm) >= 4:
                        norm_to_symbol[norm] = sym
                    if len(ck) >= 4:
                        compact_to_symbol[ck] = sym
        except Exception:
            pass

    return norm_to_symbol, compact_to_symbol, symbol_to_name


def fetch_kse100_constituents(
    norm_to_symbol: dict, compact_to_symbol: dict, symbol_to_name: dict
) -> list[dict]:
    constituents = []
    seen = set()

    for url in ["https://dps.psx.com.pk/indices/KSE100", "https://dps.psx.com.pk/indices"]:
        resp = safe_request("GET", url, timeout=25)
        if not resp or resp.status_code != 200:
            continue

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
                        ck = compact_key(clean_comp)
                        if len(norm) >= 4:
                            norm_to_symbol.setdefault(norm, sym)
                        if len(ck) >= 4:
                            compact_to_symbol.setdefault(ck, sym)
                        constituents.append({
                            "symbol": sym,
                            "company_name": clean_comp,
                        })
        if len(constituents) >= 90:
            break

    if len(constituents) < 80:
        print("   [INFO] Using built-in KSE-100 constituent list fallback.")
        constituents = [
            {"symbol": sym, "company_name": symbol_to_name.get(sym, name)}
            for sym, name in BUILTIN_KSE100
        ]

    return constituents[:100]


def extract_year_from_text(text: str) -> int:
    years = [int(y) for y in re.findall(r"\b(202[0-9])\b", text)]
    return max(years) if years else 0


def parse_report_links_from_html(html: str, base_url: str, mode: str = "annual") -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    found = []

    strict_interim_pattern = re.compile(
        r"\b(?:Half[\s\-]?Yearly|Half[\s\-]?Year|Condensed\s+Interim|"
        r"1Q|2Q|3Q|Q1|Q2|Q3|HY|9M|6M|3M|First\s+Quarter|Second\s+Quarter|Third\s+Quarter|"
        r"Three\s+Months|Six\s+Months|Nine\s+Months)\b",
        re.I,
    )

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not (
            "DownloadPDF.php" in href
            or "/download/document/" in href
            or "/download/attachment/" in href
            or ".pdf" in href.lower()
        ):
            continue

        container = a.find_parent("tr") or a.find_parent("li") or a.find_parent("div") or a
        row_text = re.sub(r"\s+", " ", container.get_text(" ", strip=True))
        if not row_text:
            continue

        is_interim = bool(strict_interim_pattern.search(row_text))
        is_quarterly = bool(re.search(r"\bQuarterly\b", row_text, re.I)) and not bool(
            re.search(r"\bAnnual\b", row_text, re.I)
        )

        if mode in ("annual", "year_ended") and (is_interim or is_quarterly):
            continue
        if mode == "annual" and not re.search(r"\bAnnual\b", row_text, re.I):
            continue
        if mode == "year_ended" and not re.search(
            r"\b(?:Annual|Year\s+Ended|Financial\s+Statements|Accounts)\b", row_text, re.I
        ):
            continue
        if mode == "non_interim" and (is_interim or is_quarterly):
            continue
        # mode == "any_financial" allows consolidated Q3/HY PDFs as last-resort fallback (e.g., PKGS)
        if mode == "any_financial" and not re.search(
            r"\b(?:Annual|Quarterly|Half|Financial|Accounts|Report|2025|2026)\b", row_text, re.I
        ):
            continue

        full_url = urljoin(base_url, href)
        year = extract_year_from_text(row_text)
        if re.search(r"\bAnnual\s+Report\b", row_text, re.I):
            priority = 4
        elif re.search(r"\bAnnual\b", row_text, re.I):
            priority = 3
        elif not is_interim and not is_quarterly:
            priority = 2
        else:
            priority = 1

        found.append({
            "url": full_url,
            "label": row_text[:120],
            "year": year,
            "priority": priority,
        })

    dedup = {}
    for item in found:
        if item["url"] not in dedup:
            dedup[item["url"]] = item
        else:
            dedup[item["url"]]["priority"] = max(dedup[item["url"]]["priority"], item["priority"])

    return sorted(dedup.values(), key=lambda x: (x["priority"], x["year"]), reverse=True)


def fetch_company_annual_pdfs(symbol: str) -> list[dict]:
    combined: dict[str, dict] = {}

    # 1. Company main page (contains the official PSX Financial Reports table)
    company_url = f"https://dps.psx.com.pk/company/{symbol}"
    resp = safe_request("GET", company_url, timeout=25)
    if resp and resp.status_code == 200:
        soup = BeautifulSoup(resp.text, "lxml")
        reports_div = soup.find(id=re.compile(r"report|financial", re.I))
        target_html = str(reports_div) if reports_div else resp.text

        for mode in ("annual", "year_ended", "non_interim", "any_financial"):
            for item in parse_report_links_from_html(target_html, company_url, mode=mode):
                combined.setdefault(item["url"], item)
            if any(it["priority"] >= 3 for it in combined.values()):
                break

    # 2. PSX Announcements AJAX endpoint (clean payload without date_from/date_to which PSX rejects)
    if not any(it["priority"] >= 3 and it["year"] >= 2025 for it in combined.values()):
        for ann_type, q_str, count_str in (
            ("C", "Annual Report", "40"),
            ("C", "Annual", "40"),
            ("C", "", "80"),
        ):
            resp = safe_request(
                "POST",
                "https://dps.psx.com.pk/announcements",
                data={"type": ann_type, "symbol": symbol, "query": q_str, "count": count_str, "offset": "0"},
                headers={"X-Requested-With": "XMLHttpRequest"},
                timeout=25,
            )
            if resp and resp.status_code == 200 and resp.text.strip():
                for mode in ("annual", "year_ended", "non_interim", "any_financial"):
                    for item in parse_report_links_from_html(
                        resp.text, "https://dps.psx.com.pk/announcements", mode=mode
                    ):
                        combined.setdefault(item["url"], item)
            if any(it["priority"] >= 3 and it["year"] >= 2025 for it in combined.values()):
                break

    return sorted(combined.values(), key=lambda x: (x["priority"], x["year"]), reverse=True)


def clean_entity_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw).strip(" :-–—•*·|0123456789.)(")
    name = re.sub(r"^(?:[ivx]+|\d+|[a-z])\)\s*|^(?:[ivx]+|\d+)\.\s*", "", name, flags=re.I).strip()
    # Strip leading acronym + "and" fragments (e.g. "HL and China Power International...")
    name = re.sub(r"^[A-Z]{2,5}\s+and\s+", "", name).strip()

    for _ in range(2):
        name = re.sub(
            r"^(?:Subsidiaries|Subsidiary|Associates|Associate|Associated\s+Companies|"
            r"Joint\s+Ventures|Joint\s+Venture|Unlisted\s+Companies|Listed\s+Companies|"
            r"Unquoted|Quoted|Unlisted|Listed|Direct|Indirect|Note\s+\d+(?:\s+\d+)*|"
            r"Holding\s+Company|Parent\s+Company|Group\s+Structure|Company|Shareholdings|"
            r"Wholly[\s\-]owned\s+subsidiary|Common\s+Management|Common\s+Directorship|Common|"
            r"Related\s+Parties)\b[\s\-\:\–\.]*",
            "",
            name,
            flags=re.I,
        ).strip()

    full_match = FULL_ENTITY_EXTRACT_RE.match(name)
    if full_match:
        name = full_match.group(1).strip()

    name = re.sub(r"\s+\d+\s*&?$", "", name).strip()
    return name.strip(" ,;:-–—•*·|")


def is_valid_entity_name(name: str, parent_name: str, compact_to_symbol: dict) -> bool:
    if len(name) < 7 or len(name) > 95:
        return False
    if not name[0].isupper():
        return False
    if name.count("(") != name.count(")"):
        return False
    if ":" in name or "/" in name or ". " in name:
        return False
    if re.search(r"\bthe\s+Company$", name, re.I):
        return False

    norm_ent = normalize_name(name)
    norm_par = normalize_name(parent_name)
    ck_ent = compact_key(name)
    ck_par = compact_key(parent_name)
    if not norm_ent or ck_ent == ck_par:
        return False
    if len(norm_ent) >= 8 and (norm_par.endswith(" " + norm_ent) or norm_par.startswith(norm_ent + " ")):
        return False

    core_words = norm_ent.split()
    if len(core_words) == 1 and core_words[0] in GENERIC_SINGLE_NOUNS:
        return False

    if re.match(
        r"^(?:The\s+|This\s+|During\s+|As\s+at\s+|On\s+|In\s+|For\s+|Note\s+|Total|Subtotal|"
        r"Average|Cash|Bank|Revenue|Turnover|Cement|Energy|Purchase|Dividend|Borrowing|"
        r"Nil\b|Private\)|Limited\b|Ltd\b|Company\b|Holdings\b|Liabilities\b|Tons\b|Sales\b|"
        r"Gain\b|Loss\b|Profit\b|Financial\b|Other\b|Net\b|Wholly\b|Shareholdings\b|"
        r"Contingencies\b|Self\b|Service\s+fees|Tax\s+received|Investment\s+made|Proportion\b|"
        r"Related\s+Parties|Information\s+Memorandum|Document\b|Disposal\b|Address\b|Rupees\b|"
        r"Production\b|Generation\b|Currently\b|Director\b|Centre\b|Opportunity\b|If\s+|"
        r"Although\s+|Whereas\s+|While\s+|When\s+|Since\s+|Control\s+Approach|"
        r"CDC|MCBFSL|DCCL|Trustee|Central\s+Depository|"
        r"National\s+Investment\s+Trust|Share\s*holders?|Unit\s*holders?|"
        r"Certificate\s*holders?|Insurance\s+Companies|Modarabas|Financial\s+Institutions|"
        r"Foreign\s+Corporate|General\s+Public|Chubb\s+INA)\b",
        name,
        re.I,
    ):
        return False

    if re.search(
        r"\b(?:Japan|Korea|Germany|Switzerland|Netherlands|United\s+Kingdom|United\s+States|"
        r"Provident|Gratuity|Pension|Superannuation|Retirement|Employees'|Staff\s+Fund|"
        r"Foundation|Trust\s+Company|Information\s+Memorandum|Director\s+of|Subsidiary\s+Company|"
        r"Rs\.?|PKR|USD|KIBOR|million|billion|percentage|shareholding|note\s+\d)\b",
        name,
        re.I,
    ):
        return False

    if len(re.findall(r"\d", name)) > 2:
        return False

    tokens = re.findall(r"[A-Za-z]+", name)
    if len(tokens) < 2 or len(tokens) > 12:
        return False

    cap_words = [t for t in tokens if t[0].isupper()]
    bad_lower = [t for t in tokens[1:] if t[0].islower() and t.lower() not in ALLOWED_LOWER_CONNECTORS]
    if len(cap_words) < 2 or len(bad_lower) > 0:
        return False

    words_lower = [t.lower() for t in tokens]
    if sum(1 for w in words_lower if w in NOISE_WORDS) > len(words_lower) * 0.35:
        return False

    is_known_psx = ck_ent in compact_to_symbol
    return bool(STRICT_END_RE.search(name)) or is_known_psx


def is_upstream_or_non_equity_context(
    context: str, entity_name: str, parent_name: str, is_bank_parent: bool
) -> bool:
    low_ctx = context.lower()
    if is_bank_parent:
        if any(p in low_ctx for p in BANK_ONLY_SKIP_PHRASES):
            return True
    else:
        if any(p in low_ctx for p in NON_BANK_CASH_CONTEXT_PHRASES):
            return True

    if re.search(r"\bdispos(?:al|ed)\b", low_ctx):
        return True

    esc_ent = re.escape(entity_name.split()[0])
    esc_par = re.escape(parent_name.split()[0])
    patterns = [
        rf"{esc_par}.{{0,80}}\bsubsidiary\s+of\b.{{0,60}}{esc_ent}",
        rf"{esc_ent}.{{0,70}}\b(?:is\s+the\s+|ultimate\s+)?(?:holding|parent)\s+(?:company|bank)\b",
        rf"\b(?:holding|parent)\s+(?:company|bank)\b.{{0,45}}{esc_ent}",
        rf"{esc_ent}.{{0,55}}\b(?:owns\s+and\s+controls|holds\s+\d{{1,3}}(?:\.\d+)?%\s+(?:shares\s+)?(?:of|in)\s+the\s+Company)\b",
        r"\bgovernment\s+of\s+pakistan\b",
        r"\bgroup\s+company\b",
        r"\bmajority\s+shareholder\b",
    ]
    return any(re.search(p, context, re.I) for p in patterns)


def resolve_listed_ticker(entity_name: str, norm_to_symbol: dict, compact_to_symbol: dict) -> str | None:
    ck = compact_key(entity_name)
    if ck and ck in compact_to_symbol:
        return compact_to_symbol[ck]
    norm = normalize_name(entity_name)
    if not norm:
        return None
    if norm in norm_to_symbol:
        return norm_to_symbol[norm]
    for known_norm, sym in norm_to_symbol.items():
        if len(known_norm) >= 8 and (norm == known_norm or norm.startswith(known_norm + " ")):
            return sym
    return None


def classify_relationship(holding_pct: float, local_row_text: str) -> str:
    if re.search(r"\bjoint\s+venture\b", local_row_text, re.I):
        return "Joint Venture"
    if holding_pct > 50.0:
        return "Subsidiary"
    if holding_pct == 50.0 and re.search(r"\bsubsidiar(?:y|ies)\b|\bcontrol\b", local_row_text, re.I):
        return "Subsidiary"
    return "Associate"


def detect_page_note_numbers(page_text: str) -> set[int]:
    """Detects active financial note numbers on the page (e.g. '8. LONG TERM INVESTMENTS' -> {8})."""
    nums = set()
    for m in re.finditer(r"(?:^|\n)\s*(\d{1,2})\.\s+[A-Z][A-Za-z\s\-]{4,}", page_text):
        n = int(m.group(1))
        if 2 <= n <= 55:
            nums.add(n)
    return nums


def is_likely_subnote_value(val: float, is_explicit_pct: bool, page_note_nums: set[int]) -> bool:
    """Blocks bare single-decimal numbers matching the page's active Note number (e.g. 8.1, 15.2, 19.4)."""
    if is_explicit_pct or val == 100.0:
        return False
    if round(val, 1) == val and val != int(val):
        if int(val) in page_note_nums:
            return True
    return False


def parse_pct_token(
    tok: str, allow_bare: bool, allow_bare_integer: bool = False
) -> tuple[float | None, bool]:
    raw = tok.strip()
    if "," in raw:
        return None, False
    has_pct = raw.endswith("%")
    txt = raw.rstrip("%").strip() if has_pct else raw
    if not has_pct and not allow_bare:
        return None, False

    if has_pct:
        m = re.fullmatch(r"(100(?:\.0{1,4})?|[1-9]?\d(?:\.\d{1,4})?)", txt)
    elif allow_bare_integer:
        m = re.fullmatch(r"(100(?:\.0{1,4})?|[1-9]?\d(?:\.\d{1,4})?)", txt)
        if m and txt == "10":
            return None, False
    else:
        m = re.fullmatch(r"(100(?:\.0{1,4})?|[1-9]?\d\.\d{1,4})", txt)

    if m:
        val = float(m.group(1))
        if 1.0 <= val <= 100.0:
            return val, has_pct
    return None, False


def filter_sequential_subnotes(items: list[dict]) -> list[dict]:
    suspect_vals: set[float] = set()
    if len(items) >= 3:
        int_groups: dict[int, list[float]] = defaultdict(list)
        for it in items:
            if not it.get("_explicit_pct"):
                val = it["holding_pct"]
                if round(val, 1) == val and val != 100.0:
                    int_groups[int(val)].append(val)

        for vals in int_groups.values():
            uniq = sorted(set(vals))
            if len(uniq) >= 3:
                diffs = [round(uniq[i + 1] - uniq[i], 2) for i in range(len(uniq) - 1)]
                if sum(1 for d in diffs if 0.09 <= d <= 0.21) >= 2:
                    suspect_vals.update(uniq)

    return [
        it for it in items
        if it.get("_explicit_pct") or it["holding_pct"] not in suspect_vals
    ]


def is_header_cell_text(c_low: str) -> bool:
    """Header cells are short descriptive labels and NEVER numeric values like '56.27%' or '100%'."""
    if not c_low or len(c_low) > 45:
        return False
    if re.search(r"\d+(?:\.\d+)?\s*%", c_low):
        return False
    if re.fullmatch(r"[\d,\.\-\(\)\s]+", c_low):
        return False
    return True


def extract_from_tables(
    page,
    page_text: str,
    parent_symbol: str,
    parent_name: str,
    is_bank_parent: bool,
    page_note_nums: set[int],
    norm_to_symbol: dict,
    compact_to_symbol: dict,
    symbol_to_name: dict,
) -> list[dict]:
    results = []
    try:
        tables = page.find_tables()
    except Exception:
        return []

    for tab in tables:
        rows = tab.extract()
        if not rows or len(rows) < 2:
            continue

        pct_col_indices: set[int] = set()
        skip_col_indices: set[int] = set()
        allow_bare_in_table = False
        in_non_equity_section = False

        for row

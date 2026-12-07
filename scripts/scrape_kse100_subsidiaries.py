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
    r"Modaraba|REIT|PLC|LLC|Inc\.?|GmbH|DMCC|FZCO|FZE|B\.V\.)"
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
    "condensed interim",
    "half yearly",
    "six months period ended",
    "nine months period ended",
    "quarter ended",
    "concentration of credit risk",
    "balances with banks",
    "cash and bank balances",
    "cash at bank",
)

BANK_CASH_CONTEXT_PHRASES = (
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


def fetch_all_psx_symbols() -> tuple[dict, dict]:
    symbol_to_name = dict(BUILTIN_PSX_NAMES)
    norm_to_symbol = {normalize_name(v): k for k, v in symbol_to_name.items() if len(normalize_name(v)) >= 4}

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
                    if len(norm) >= 4:
                        norm_to_symbol[norm] = sym
        except Exception:
            pass

    return norm_to_symbol, symbol_to_name


def fetch_kse100_constituents(norm_to_symbol: dict, symbol_to_name: dict) -> list[dict]:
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
                        if len(norm) >= 4:
                            norm_to_symbol.setdefault(norm, sym)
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
        if not row_text or strict_interim_pattern.search(row_text):
            continue

        if re.search(r"\bQuarterly\b", row_text, re.I) and not re.search(r"\bAnnual\b", row_text, re.I):
            continue

        if mode == "annual" and not re.search(r"\bAnnual\b", row_text, re.I):
            continue
        if mode == "year_ended" and not re.search(
            r"\b(?:Annual|Year\s+Ended|Financial\s+Statements|Accounts)\b", row_text, re.I
        ):
            continue

        full_url = urljoin(base_url, href)
        year = extract_year_from_text(row_text)
        priority = 2 if re.search(r"\bAnnual\s+Report\b", row_text, re.I) else (
            1 if re.search(r"\bAnnual\b", row_text, re.I) else 0
        )
        found.append({
            "url

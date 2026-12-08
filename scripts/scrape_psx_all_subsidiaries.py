import argparse
import gc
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
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://dps.psx.com.pk/",
}

MAX_PDF_BYTES = 45 * 1024 * 1024

TOKEN_PATTERNS = [
    re.compile(r'window\.__ps\._k\s*=\s*["\']([^"\']+)["\']'),
    re.compile(r'__ps\s*=\s*\{[^}]*["\']?_k["\']?\s*:\s*["\']([^"\']+)["\']'),
    re.compile(r'["\']_k["\']\s*:\s*["\']([A-Za-z0-9_\-\.+/=]{8,})["\']'),
    re.compile(r'\b_k\s*[:=]\s*["\']([A-Za-z0-9_\-\.+/=]{8,})["\']'),
]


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
PSX_REQ_TOKEN = ""


def refresh_psx_token() -> str:
    global PSX_REQ_TOKEN
    for url in ("https://dps.psx.com.pk/", "https://dps.psx.com.pk/market-watch"):
        try:
            resp = SESSION.get(url, headers=BASE_HEADERS, timeout=30, verify=False)
            if resp.status_code == 200:
                for pat in TOKEN_PATTERNS:
                    m = pat.search(resp.text)
                    if m:
                        PSX_REQ_TOKEN = m.group(1).strip()
                        print(f"   [AUTH] Acquired PSX X-Req-Id token from {url}.")
                        return PSX_REQ_TOKEN
        except Exception as e:
            print(f"   [WARN] Token handshake failed on {url}: {e}")
        time.sleep(1.0)
    return PSX_REQ_TOKEN


def safe_request(method: str, url: str, **kwargs) -> requests.Response | None:
    kwargs.setdefault("timeout", 35)
    kwargs.setdefault("verify", False)
    extra_headers = dict(kwargs.pop("headers", {}) or {})
    for attempt in range(1, 5):
        headers = dict(BASE_HEADERS)
        if PSX_REQ_TOKEN:
            headers["X-Req-Id"] = PSX_REQ_TOKEN
        headers.update(extra_headers)
        try:
            resp = SESSION.request(method, url, headers=headers, **kwargs)
            if resp.status_code == 200:
                return resp
            if resp.status_code == 403:
                refresh_psx_token()
                time.sleep(1.5 * attempt + random.uniform(0.2, 0.8))
                continue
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


NON_EQUITY_NAME_RE = re.compile(
    r"\b(?:ETF|Exchange\s+Traded\s+Fund|TFC|Sukuk|Term\s+Finance|Preference\s+Shares?|"
    r"Right\s+Shares?|Rights|Bond|Debenture|Future|Index)\b",
    re.I,
)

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

ALLOWED_LOWER_CONNECTORS = {
    "of", "and", "for", "in", "the", "al", "ul", "bin", "de", "la", "n", "e", "pvt", "ltd",
}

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
    "pattern of shareholding", "categories of shareholders",
    "categories of certificate holders", "cdc - trustee", "dccl - trustee",
    "mcbfsl - trustee", "shareholders holding five percent",
    "shareholders holding 5%", "shareholders holding 10%", "certificate holders holding",
)

BANNED_NON_BANK_PAGE_PHRASES = (
    "key operating and financial data", "financial highlights", "horizontal analysis",
    "vertical analysis", "statement of value addition", "concentration of credit risk",
    "balances with banks", "cash and bank balances", "cash at bank",
)

NON_BANK_CASH_CONTEXT_PHRASES = (
    "bank balance", "cash at bank", "cash and bank", "saving account",
    "savings account", "current account", "term deposit", "deposit account",
    "concentration of credit", "credit quality", "profit rate", "markup",
    "mark-up", "kibor", "remuneration of management", "information memorandum",
)

BANK_ONLY_SKIP_PHRASES = (
    "cash and balances with treasury banks", "balances with other banks",
    "lendings to financial institutions", "concentration of credit risk",
)


def normalize_name(name: str) -> str:
    name = re.sub(r"\(.*?\)", " ", name.lower().replace("baluchistan", "balochistan"))
    for tok in (
        "limited", "ltd.", "ltd", "private", "pvt.", "pvt", "(pvt)",
        "corporation", "corp.", "corp", "company", "co.", "the ",
        "&", "and", ".", ",", "-", "/",
    ):
        name = name.replace(tok, " ")
    return re.sub(r"\s+", " ", name).strip()


def compact_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize_name(name))


def is_valid_equity_ticker(sym: str, name: str = "") -> bool:
    if not sym or "-" in sym or "." in sym or not re.fullmatch(r"[A-Z0-9]{2,12}", sym):
        return False
    if sym in {"SYMBOL", "INDEX", "KSE100", "ALLSHR", "KSEALL", "KMI30", "KSE30"}:
        return False
    if sym.endswith(("ETF", "TFC", "TFC1", "TFC2", "TFC3", "SC", "CPS")):
        return False
    return not (name and NON_EQUITY_NAME_RE.search(name))


def fetch_all_psx_equities() -> tuple[list[dict], dict, dict, dict]:
    symbol_to_name: dict[str, str] = {}

    resp = safe_request(
        "GET",
        "https://dps.psx.com.pk/symbols",
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        timeout=25,
    )
    if resp and resp.status_code == 200 and resp.text.strip().startswith("["):
        try:
            for item in resp.json():
                if item.get("isDebt") or item.get("isETF"):
                    continue
                sym = str(item.get("symbol", "")).strip().upper()
                comp_name = re.sub(r"\s+", " ", str(item.get("name", ""))).strip()
                if is_valid_equity_ticker(sym, comp_name):
                    symbol_to_name[sym] = comp_name or sym
            print(f"   /symbols returned {len(symbol_to_name)} equities.")
        except Exception as e:
            print(f"   [WARN] Could not parse /symbols JSON: {e}")

    resp_mw = safe_request("GET", "https://dps.psx.com.pk/market-watch", timeout=30)
    if resp_mw and resp_mw.status_code == 200:
        soup = BeautifulSoup(resp_mw.text, "lxml")
        before = len(symbol_to_name)
        for a in soup.select('a[href*="/company/"]'):
            sym = a.get("href", "").strip().rstrip("/").split("/")[-1].strip().upper()
            title_name = (a.get("data-title") or a.get("title") or "").strip()
            if not title_name:
                parent_td = a.find_parent("td")
                if parent_td and parent_td.get("data-search"):
                    title_name = parent_td.get("data-search", "").strip()
            if is_valid_equity_ticker(sym, title_name):
                if sym not in symbol_to_name or symbol_to_name[sym] == sym:
                    symbol_to_name[sym] = title_name or sym
        print(f"   /market-watch added {len(symbol_to_name) - before} equities (total: {len(symbol_to_name)}).")

    for idx_url in ("https://dps.psx.com.pk/indices/ALLSHR", "https://dps.psx.com.pk/indices/KSEALL"):
        resp_all = safe_request("GET", idx_url, timeout=25)
        if not resp_all or resp_all.status_code != 200:
            continue
        soup = BeautifulSoup(resp_all.text, "lxml")
        before = len(symbol_to_name)
        for row in soup.select("table tr"):
            cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cols) >= 2:
                sym, name = cols[0].strip().upper(), cols[1].strip()
                if is_valid_equity_ticker(sym, name) and len(name) >= 3:
                    if sym not in symbol_to_name or symbol_to_name[sym] == sym:
                        symbol_to_name[sym] = name
        if len(symbol_to_name) > before:
            print(f"   {idx_url} added {len(symbol_to_name) - before} equities (total: {len(symbol_to_name)}).")

    norm_to_symbol, compact_to_symbol = {}, {}
    for sym, comp_name in symbol_to_name.items():
        if comp_name != sym:
            norm, ck = normalize_name(comp_name), compact_key(comp_name)
            if len(norm) >= 4:
                norm_to_symbol[norm] = sym
            if len(ck) >= 4:
                compact_to_symbol[ck] = sym

    equities = [{"symbol": sym, "company_name": symbol_to_name[sym]} for sym in sorted(symbol_to_name)]
    return equities, norm_to_symbol, compact_to_symbol, symbol_to_name


def extract_year_from_text(text: str) -> int:
    years = [int(y) for y in re.findall(r"\b(202[0-9])\b", text)]
    return max(years) if years else 0


def parse_report_links_from_html(html: str, base_url: str, mode: str = "annual") -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    found = []
    strict_interim_re = re.compile(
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
        is_interim = bool(strict_interim_re.search(row_text))
        is_quarterly = bool(re.search(r"\bQuarterly\b", row_text, re.I)) and not bool(
            re.search(r"\bAnnual\b", row_text, re.I)
        )
        if mode in ("annual", "year_ended", "non_interim") and (is_interim or is_quarterly):
            continue
        if mode == "annual" and not re.search(r"\bAnnual\b", row_text, re.I):
            continue
        if mode == "year_ended" and not re.search(
            r"\b(?:Annual|Year\s+Ended|Financial\s+Statements|Accounts)\b", row_text, re.I
        ):
            continue
        if mode == "any_financial" and not re.search(
            r"\b(?:Annual|Quarterly|Half|Financial|Accounts|Report|2024|2025|2026)\b", row_text, re.I
        ):
            continue
        priority = (
            4 if re.search(r"\bAnnual\s+Report\b", row_text, re.I)
            else (3 if re.search(r"\bAnnual\b", row_text, re.I) else (2 if not (is_interim or is_quarterly) else 1))
        )
        found.append({
            "url": urljoin(base_url, href),
            "label": row_text[:120],
            "year": extract_year_from_text(row_text),
            "priority": priority,
        })

    dedup = {}
    for item in found:
        if item["url"] not in dedup:
            dedup[item["url"]] = item
        else:
            dedup[item["url"]]["priority"] = max(dedup[item["url"]]["priority"], item["priority"])
    return sorted(dedup.values(), key=lambda x: (x["priority"], x["year"]), reverse=True)


def fetch_company_annual_pdfs(symbol: str, fallback_name: str) -> tuple[list[dict], str]:
    combined: dict[str, dict] = {}
    resolved_name = fallback_name

    for url in (
        f"https://dps.psx.com.pk/company/{symbol}",
        f"https://dps.psx.com.pk/company/reports/{symbol}",
    ):
        resp = safe_request("GET", url, timeout=25)
        if not resp or resp.status_code != 200:
            continue
        if resolved_name == symbol:
            soup = BeautifulSoup(resp.text, "lxml")
            name_el = soup.select_one(".quote__name, h1.company__name, .company__title")
            if name_el:
                txt = re.sub(r"\s+", " ", name_el.get_text(" ", strip=True)).strip()
                if len(txt) >= 4:
                    resolved_name = txt
        for mode in ("annual", "year_ended", "non_interim", "any_financial"):
            for item in parse_report_links_from_html(resp.text, url, mode=mode):
                combined.setdefault(item["url"], item)
        if any(it["priority"] >= 3 and it["year"] >= 2025 for it in combined.values()):
            break

    if not any(it["priority"] >= 3 and it["year"] >= 2025 for it in combined.values()):
        for ann_type, q_str in (("C", "Annual"), ("C", ""), ("F", "")):
            resp = safe_request(
                "POST",
                "https://dps.psx.com.pk/announcements",
                data={"type": ann_type, "symbol": symbol, "query": q_str, "count": "80", "offset": "0"},
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://dps.psx.com.pk/announcements/companies",
                },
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

    return sorted(combined.values(), key=lambda x: (x["priority"], x["year"]), reverse=True), resolved_name


def clean_entity_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw).strip(" :-–—•*·|0123456789.)(")
    name = re.sub(r"^(?:[ivx]+|\d+|[a-z])\)\s*|^(?:[ivx]+|\d+)\.\s*", "", name, flags=re.I).strip()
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
    if len(name) < 7 or len(name) > 95 or not name[0].isupper():
        return False
    if name.count("(") != name.count(")") or ":" in name or "/" in name or ". " in name:
        return False
    if re.search(r"\bthe\s+Company$", name, re.I):
        return False
    norm_ent, norm_par = normalize_name(name), normalize_name(parent_name)
    ck_ent, ck_par = compact_key(name), compact_key(parent_name)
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
        r"CDC|MCBFSL|DCCL|Trustee|Central\s+Depository|National\s+Investment\s+Trust|"
        r"Share\s*holders?|Unit\s*holders?|Certificate\s*holders?|Insurance\s+Companies|"
        r"Modarabas|Financial\s+Institutions|Foreign\s+Corporate|General\s+Public|Chubb\s+INA)\b",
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
    if len(cap_words) < 2 or bad_lower:
        return False
    words_lower = [t.lower() for t in tokens]
    if sum(1 for w in words_lower if w in NOISE_WORDS) > len(words_lower) * 0.35:
        return False
    return bool(STRICT_END_RE.search(name)) or (ck_ent in compact_to_symbol)


def is_upstream_or_non_equity_context(
    context: str, entity_name: str, parent_name: str, is_bank_parent: bool
) -> bool:
    low_ctx = context.lower()
    if any(p in low_ctx for p in (BANK_ONLY_SKIP_PHRASES if is_bank_parent else NON_BANK_CASH_CONTEXT_PHRASES)):
        return True
    if re.search(r"\bdispos(?:al|ed)\b", low_ctx):
        return True
    esc_ent, esc_par = re.escape(entity_name.split()[0]), re.escape(parent_name.split()[0])
    patterns = (
        rf"{esc_par}.{{0,80}}\bsubsidiary\s+of\b.{{0,60}}{esc_ent}",
        rf"{esc_ent}.{{0,70}}\b(?:is\s+the\s+|ultimate\s+)?(?:holding|parent)\s+(?:company|bank)\b",
        rf"\b(?:holding|parent)\s+(?:company|bank)\b.{{0,45}}{esc_ent}",
        rf"{esc_ent}.{{0,55}}\b(?:owns\s+and\s+controls|holds\s+\d{{1,3}}(?:\.\d+)?%\s+(?:shares\s+)?(?:of|in)\s+the\s+Company)\b",
        r"\bgovernment\s+of\s+pakistan\b",
        r"\bgroup\s+company\b",
        r"\bmajority\s+shareholder\b",
    )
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
    if holding_pct > 50.0 or (
        holding_pct == 50.0 and re.search(r"\bsubsidiar(?:y|ies)\b|\bcontrol\b", local_row_text, re.I)
    ):
        return "Subsidiary"
    return "Associate"


def detect_page_note_numbers(page_text: str) -> set[int]:
    return {
        int(m.group(1))
        for m in re.finditer(r"(?:^|\n)\s*(\d{1,2})\.\s+[A-Z][A-Za-z\s\-]{4,}", page_text)
        if 2 <= int(m.group(1)) <= 55
    }


def is_likely_subnote_value(val: float, is_explicit_pct: bool, page_note_nums: set[int]) -> bool:
    if is_explicit_pct or val == 100.0:
        return False
    return round(val, 1) == val and val != int(val) and int(val) in page_note_nums


def parse_pct_token(tok: str, allow_bare: bool, allow_bare_integer: bool = False) -> tuple[float | None, bool]:
    raw = tok.strip()
    if "," in raw:
        return None, False
    has_pct = raw.endswith("%")
    txt = raw.rstrip("%").strip() if has_pct else raw
    if not has_pct and not allow_bare:
        return None, False
    if has_pct or allow_bare_integer:
        m = re.fullmatch(r"(100(?:\.0{1,4})?|[1-9]?\d(?:\.\d{1,4})?)", txt)
        if not has_pct and m and txt == "10":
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
    return [it for it in items if it.get("_explicit_pct") or it["holding_pct"] not in suspect_vals]


def is_header_cell_text(c_low: str) -> bool:
    return (
        bool(c_low)
        and len(c_low) <= 45
        and not re.search(r"\d+(?:\.\d+)?\s*%", c_low)
        and not re.fullmatch(r"[\d,\.\-\(\)\s]+", c_low)
    )


def extract_from_tables(
    page, page_text: str, parent_symbol: str, parent_name: str, is_bank_parent: bool,
    page_note_nums: set[int], norm_to_symbol: dict, compact_to_symbol: dict, symbol_to_name: dict,
) -> list[dict]:
    results = []
    try:
        tables = page.find_tables()
    except Exception:
        return []
    bad_phrases = BANK_ONLY_SKIP_PHRASES if is_bank_parent else NON_BANK_CASH_CONTEXT_PHRASES

    for tab in tables:
        rows = tab.extract()
        if not rows or len(rows) < 2:
            continue
        pct_cols, skip_cols = set(), set()
        allow_bare, in_non_equity = False, False

        for row in rows:
            cells = [re.sub(r"\s+", " ", str(c or "")).strip() for c in row]
            if not any(cells):
                continue
            row_joined = " | ".join(cells)
            row_low = row_joined.lower()
            if any(b in row_low for b in bad_phrases):
                in_non_equity = True
                continue

            first_clean = clean_entity_name(next((c for c in cells if c), ""))
            if not is_valid_entity_name(first_clean, parent_name, compact_to_symbol):
                if any(s in row_low for s in ("subsidiar", "associate", "joint venture", "particulars of investment")):
                    in_non_equity = False
                is_hdr = False
                new_pct, new_skip = set(), set()
                for col_i, cell in enumerate(cells):
                    c_low = cell.lower()
                    if not is_header_cell_text(c_low):
                        continue
                    if any(
                        sk in c_low
                        for sk in (
                            "note", "face value", "par value", "nominal", "cost", "carrying",
                            "assets", "liabilities", "revenue", "profit", "loss", "break-up",
                            "breakup", "market value", "no. of shares", "number of shares",
                            "paid-up", "paid up",
                        )
                    ):
                        new_skip.add(col_i)
                        is_hdr = True
                    elif any(
                        k in c_low
                        for k in (
                            "%", "%age", "percentage", "proportion", "holding",
                            "shareholding", "ownership", "voting", "equity held",
                        )
                    ):
                        new_pct.add(col_i)
                        allow_bare = True
                        is_hdr = True
                if new_pct:
                    pct_cols = new_pct
                    skip_cols -= new_pct
                if new_skip:
                    skip_cols.update(new_skip - pct_cols)
                if is_hdr:
                    continue

            if in_non_equity or is_upstream_or_non_equity_context(row_joined, row_joined, parent_name, is_bank_parent):
                continue

            entity, exp_vals, aligned_vals, fallback_vals = "", [], [], []
            for col_i, cell in enumerate(cells):
                if not cell:
                    continue
                if not entity:
                    cleaned = clean_entity_name(cell)
                    if is_valid_entity_name(cleaned, parent_name, compact_to_symbol):
                        entity = cleaned
                        continue
                if col_i in skip_cols and col_i not in pct_cols:
                    continue
                for tok in cell.split():
                    v_exp, _ = parse_pct_token(tok, allow_bare=False)
                    if v_exp is not None:
                        exp_vals.append(v_exp)
                    elif allow_bare:
                        in_p = col_i in pct_cols
                        v_bare, _ = parse_pct_token(tok, allow_bare=True, allow_bare_integer=in_p)
                        if v_bare is not None and not is_likely_subnote_value(v_bare, False, page_note_nums):
                            (aligned_vals if in_p else fallback_vals).append(v_bare)

            pct_val = (
                exp_vals[0] if exp_vals
                else (aligned_vals[0] if aligned_vals else (fallback_vals[0] if fallback_vals else None))
            )
            if entity and pct_val is not None:
                if is_upstream_or_non_equity_context(
                    row_joined + " " + page_text[:600], entity, parent_name, is_bank_parent
                ):
                    continue
                listed_sym = resolve_listed_ticker(entity, norm_to_symbol, compact_to_symbol)
                if listed_sym == parent_symbol:
                    continue
                if listed_sym and listed_sym in symbol_to_name:
                    entity = symbol_to_name[listed_sym]
                results.append({
                    "name": entity,
                    "listed_symbol": listed_sym,
                    "relationship": classify_relationship(pct_val, row_joined),
                    "holding_pct": round(pct_val, 2),
                    "_explicit_pct": bool(exp_vals),
                    "_confidence": 3 if exp_vals else (2 if aligned_vals else 1),
                })
    return filter_sequential_subnotes(results)


def build_x_aware_lines(page) -> list[dict]:
    words = page.get_text("words")
    if not words:
        return []
    buckets: dict[int, list[tuple[float, float, str]]] = defaultdict(list)
    for w in words:
        buckets[round(w[1] / 3.5)].append((w[0], w[2], w[4]))
    structured = []
    for y_b in sorted(buckets):
        row_words = sorted(buckets[y_b], key=lambda item: item[0])
        parts, spans, cur_words, cur_x0, prev_x1 = [], [], [], None, None
        for x0, x1, w_str in row_words:
            if prev_x1 is not None and (x0 - prev_x1) > 9.5:
                spans.append((cur_x0, prev_x1, " ".join(cur_words)))
                parts.append(" | ")
                cur_words, cur_x0 = [w_str], x0
            else:
                if cur_x0 is None:
                    cur_x0 = x0
                if parts:
                    parts.append(" ")
                cur_words.append(w_str)
            parts.append(w_str)
            prev_x1 = x1
        if cur_words and cur_x0 is not None and prev_x1 is not None:
            spans.append((cur_x0, prev_x1, " ".join(cur_words)))
        structured.append({"text": "".join(parts).strip(), "cols": spans, "words": row_words})
    return structured


def overlaps_any_range(x0: float, x1: float, ranges: list[tuple[float, float]]) -> bool:
    return any(x1 >= r0 and x0 <= r1 for r0, r1 in ranges)


def extract_from_visual_lines(
    page, page_text: str, parent_symbol: str, parent_name: str, is_bank_parent: bool,
    page_note_nums: set[int], norm_to_symbol: dict, compact_to_symbol: dict, symbol_to_name: dict,
) -> list[dict]:
    results = []
    s_lines = build_x_aware_lines(page)
    lines = [item["text"] for item in s_lines]
    in_table, countdown = False, 0
    skip_ranges, pct_ranges = [], []
    bad_phrases = BANK_ONLY_SKIP_PHRASES if is_bank_parent else NON_BANK_CASH_CONTEXT_PHRASES

    for idx, item in enumerate(s_lines):
        line = item["text"]
        hdr_win = re.sub(r"\s+", " ", " ".join(lines[max(0, idx - 8): idx + 1]).lower().replace("|", " "))
        if any(b in hdr_win for b in bad_phrases):
            in_table, countdown, skip_ranges, pct_ranges = False, 0, [], []
            continue
        if any(
            k in hdr_win
            for k in (
                "percentage of holding", "effective holding", "holding %", "% holding",
                "% of holding", "%age", "% age", "shareholding", "ownership interest",
                "voting interest", "% of shares", "direct holding", "equity held",
                "holding (%)", "% shareholding", "percentage holding", "effective %",
                "proportion of ownership", "proportion of voting",
            )
        ):
            in_table, countdown = True, 55
            n_skip, n_pct = [], []
            for h_it in s_lines[max(0, idx - 6): idx + 1]:
                for wx0, wx1, wstr in h_it["words"]:
                    wlow = wstr.lower().strip(":.")
                    if wlow in ("note", "notes", "cost", "carrying", "assets", "liabilities", "revenue", "profit", "face", "par", "paid-up"):
                        n_skip.append((wx0 - 18.0, wx1 + 18.0))
                    elif wlow in ("%", "%age", "percentage", "proportion", "holding", "shareholding", "ownership", "effective", "voting"):
                        n_pct.append((wx0 - 50.0, wx1 + 50.0))
            if n_skip:
                skip_ranges = n_skip
            if n_pct:
                pct_ranges = n_pct
        if countdown > 0:
            countdown -= 1
            if countdown == 0:
                in_table, skip_ranges, pct_ranges = False, [], []

        col_spans = item["cols"]
        if len(col_spans) >= 2:
            raw_first = col_spans[0][2]
            if idx > 0 and "|" not in lines[idx - 1]:
                prev_txt = lines[idx - 1].strip()
                if prev_txt and prev_txt[0].isupper() and not re.search(r"\d", prev_txt) and len(prev_txt.split()) <= 5:
                    comb = clean_entity_name(f"{prev_txt} {raw_first}")
                    if is_valid_entity_name(comb, parent_name, compact_to_symbol):
                        raw_first = comb
            if idx + 1 < len(lines) and "|" not in lines[idx + 1] and not STRICT_END_RE.search(raw_first):
                next_txt = lines[idx + 1].strip()
                if re.match(
                    r"^(?:Company\s+Limited|\(Private\)\s+Limited|\(Pvt\.?\)\s+Limited|Limited|Ltd\.?|Corporation)\b",
                    next_txt,
                    re.I,
                ):
                    comb = clean_entity_name(f"{raw_first} {next_txt}")
                    if is_valid_entity_name(comb, parent_name, compact_to_symbol):
                        raw_first = comb

            first_clean = clean_entity_name(raw_first)
            if is_valid_entity_name(first_clean, parent_name, compact_to_symbol):
                exp_vals, pct_col_vals, fb_vals = [], [], []
                for cx0, cx1, ctext in col_spans[1:]:
                    in_p = bool(pct_ranges) and overlaps_any_range(cx0, cx1, pct_ranges)
                    if not in_p and skip_ranges and overlaps_any_range(cx0, cx1, skip_ranges):
                        continue
                    for tok in ctext.split():
                        v_exp, _ = parse_pct_token(tok, allow_bare=False)
                        if v_exp is not None:
                            exp_vals.append(v_exp)
                        elif in_table:
                            v_bare, _ = parse_pct_token(tok, allow_bare=True, allow_bare_integer=in_p)
                            if v_bare is not None and not is_likely_subnote_value(v_bare, False, page_note_nums):
                                (pct_col_vals if in_p else fb_vals).append((v_bare, "." in tok))
                pct_val, is_exp, conf = None, False, 1
                if exp_vals:
                    pct_val, is_exp, conf = exp_vals[0], True, 3
                elif pct_col_vals:
                    pct_val, has_dec = pct_col_vals[0]
                    conf = 2 if has_dec else 1
                elif fb_vals:
                    pct_val = fb_vals[0][0]

                if pct_val is not None:
                    ctx = " ".join(lines[max(0, idx - 3): min(len(lines), idx + 4)])
                    if not is_upstream_or_non_equity_context(ctx, first_clean, parent_name, is_bank_parent):
                        listed_sym = resolve_listed_ticker(first_clean, norm_to_symbol, compact_to_symbol)
                        if listed_sym != parent_symbol:
                            if listed_sym and listed_sym in symbol_to_name:
                                first_clean = symbol_to_name[listed_sym]
                            results.append({
                                "name": first_clean,
                                "listed_symbol": listed_sym,
                                "relationship": classify_relationship(pct_val, line),
                                "holding_pct": round(pct_val, 2),
                                "_explicit_pct": is_exp,
                                "_confidence": conf,
                            })
                            continue

        m_in = re.search(r"([A-Z][A-Za-z0-9\s\(\)\.\-&',]{6,95}?)\s+(\d{1,3}(?:\.\d{1,4})?)\s*%", line)
        if m_in:
            raw_ent, pct = clean_entity_name(m_in.group(1)), float(m_in.group(2))
            if 1.0 <= pct <= 100.0 and is_valid_entity_name(raw_ent, parent_name, compact_to_symbol):
                ctx = " ".join(lines[max(0, idx - 3): min(len(lines), idx + 4)])
                if not is_upstream_or_non_equity_context(ctx, raw_ent, parent_name, is_bank_parent):
                    listed_sym = resolve_listed_ticker(raw_ent, norm_to_symbol, compact_to_symbol)
                    if listed_sym != parent_symbol:
                        if listed_sym and listed_sym in symbol_to_name:
                            raw_ent = symbol_to_name[listed_sym]
                        results.append({
                            "name": raw_ent,
                            "listed_symbol": listed_sym,
                            "relationship": classify_relationship(pct, line),
                            "holding_pct": round(pct, 2),
                            "_explicit_pct": True,
                            "_confidence": 3,
                        })
                        continue

        nar_pats = (
            rf"\b(?:holds|holding|owns|acquired|equity\s+interest\s+of)\s+(\d{{1,3}}(?:\.\d{{1,4}})?)\s*%\s+(?:of\s+the\s+)?(?:shares|shareholding|equity|stake|voting\s+rights|interest)?\s*(?:in|of)\s+([A-Z][A-Za-z0-9&\.\-\(\)',\s]{{5,85}}?\b{STRICT_CORP_SUFFIX})",
            rf"([A-Z][A-Za-z0-9&\.\-\(\)',\s]{{5,85}}?\b{STRICT_CORP_SUFFIX})\s*\((\d{{1,3}}(?:\.\d{{1,4}})?)\s*%\s*(?:owned|holding|shareholding|subsidiary|associate|stake)?\)",
        )
        matched_nar = False
        for pat_i, n_pat in enumerate(nar_pats):
            m_nar = re.search(n_pat, line)
            if m_nar:
                raw_pct = float(m_nar.group(1 if pat_i == 0 else 2))
                raw_ent = clean_entity_name(m_nar.group(2 if pat_i == 0 else 1))
                if 1.0 <= raw_pct <= 100.0 and is_valid_entity_name(raw_ent, parent_name, compact_to_symbol):
                    ctx = " ".join(lines[max(0, idx - 3): min(len(lines), idx + 4)])
                    if not is_upstream_or_non_equity_context(ctx, raw_ent, parent_name, is_bank_parent):
                        listed_sym = resolve_listed_ticker(raw_ent, norm_to_symbol, compact_to_symbol)
                        if listed_sym != parent_symbol:
                            if listed_sym and listed_sym in symbol_to_name:
                                raw_ent = symbol_to_name[listed_sym]
                            results.append({
                                "name": raw_ent,
                                "listed_symbol": listed_sym,
                                "relationship": classify_relationship(raw_pct, ctx),
                                "holding_pct": round(raw_pct, 2),
                                "_explicit_pct": True,
                                "_confidence": 3,
                            })
                            matched_nar = True
                            break

        if not matched_nar:
            m_wh = re.search(
                rf"(?:wholly[\s\-]owned\s+subsidiary)[^A-Z]{{0,25}}([A-Z][A-Za-z0-9&\.\-\(\)',\s]{{5,85}}?\b{STRICT_CORP_SUFFIX})",
                line,
                re.I,
            )
            if m_wh:
                raw_ent = clean_entity_name(m_wh.group(1))
                if is_valid_entity_name(raw_ent, parent_name, compact_to_symbol):
                    ctx = " ".join(lines[max(0, idx - 3): min(len(lines), idx + 4)])
                    if not is_upstream_or_non_equity_context(ctx, raw_ent, parent_name, is_bank_parent):
                        listed_sym = resolve_listed_ticker(raw_ent, norm_to_symbol, compact_to_symbol)
                        if listed_sym != parent_symbol:
                            if listed_sym and listed_sym in symbol_to_name:
                                raw_ent = symbol_to_name[listed_sym]
                            results.append({
                                "name": raw_ent,
                                "listed_symbol": listed_sym,
                                "relationship": "Subsidiary",
                                "holding_pct": 100.0,
                                "_explicit_pct": True,
                                "_confidence": 3,
                            })

    return filter_sequential_subnotes(results)


def parse_company_annual_report(
    pdf_url: str, symbol: str, company_name: str,
    norm_to_symbol: dict, compact_to_symbol: dict, symbol_to_name: dict,
    allow_interim: bool = False,
) -> tuple[list[dict], str, bool, str]:
    merged: dict[str, dict] = {}
    report_period = ""
    is_bank_parent = "bank" in company_name.lower()

    resp = safe_request("GET", pdf_url, timeout=50)
    if not resp or resp.status_code != 200:
        return [], "", False, "download_failed"
    if len(resp.content) > MAX_PDF_BYTES:
        return [], "", False, f"too_large({len(resp.content) // (1024 * 1024)}MB)"
    if b"%PDF" not in resp.content[:1024]:
        return [], "", False, "not_pdf"

    try:
        doc = fitz.open(stream=resp.content, filetype="pdf")
        num_pages = len(doc)
        if num_pages < (15 if allow_interim else 25):
            doc.close()
            return [], "", False, f"too_short({num_pages}p)"

        cover_text = " ".join(doc[i].get_text("text") for i in range(min(3, num_pages))).lower()
        if not allow_interim and num_pages < 65 and "annual report" not in cover_text:
            if any(
                k in cover_text
                for k in (
                    "half yearly", "condensed interim", "six months period ended",
                    "nine months period ended", "quarter ended",
                )
            ):
                doc.close()
                return [], "", False, f"interim({num_pages}p)"

        front_text = " ".join(doc[i].get_text("text") for i in range(min(12, num_pages)))
        p_match = re.search(
            r"(?:year|period)\s+ended\s+([A-Za-z]+\s+\d{1,2},?\s+20\d{2}|\d{1,2}[\-/][A-Za-z0-9]+[\-/]20\d{2})",
            front_text,
            re.I,
        )
        if p_match:
            report_period = re.sub(r"\s+", " ", p_match.group(1)).strip()

        total_chars, matched_pages, cont_left, skip_sh = 0, 0, 0, 0
        for page_idx in range(num_pages):
            page = doc[page_idx]
            page_text = page.get_text("text")
            total_chars += len(page_text)
            lower_txt = page_text.lower()

            if any(t in lower_txt for t in SHAREHOLDING_SECTION_TRIGGERS):
                skip_sh, cont_left = 4, 0
                continue
            if skip_sh > 0:
                skip_sh -= 1
                continue
            if not is_bank_parent and any(b in lower_txt for b in BANNED_NON_BANK_PAGE_PHRASES):
                cont_left = 0
                continue

            has_kw = any(
                k in lower_txt
                for k in (
                    "subsidiar", "associate", "investee", "effective holding",
                    "percentage of holding", "%age", "long-term investment",
                    "long term investment", "ownership interest", "voting interest",
                    "group structure", "particulars of investment",
                )
            )
            if not has_kw and cont_left <= 0:
                continue
            matched_pages += 1
            cont_left = 1 if has_kw else cont_left - 1
            note_nums = detect_page_note_numbers(page_text)

            items = (
                extract_from_tables(
                    page, page_text, symbol, company_name, is_bank_parent,
                    note_nums, norm_to_symbol, compact_to_symbol, symbol_to_name,
                )
                + extract_from_visual_lines(
                    page, page_text, symbol, company_name, is_bank_parent,
                    note_nums, norm_to_symbol, compact_to_symbol, symbol_to_name,
                )
            )
            for item in items:
                d_key = (
                    f"SYM:{item['listed_symbol']}" if item["listed_symbol"]
                    else f"NAME:{compact_key(item['name'])}"
                )
                if not d_key or compact_key(item["name"]) == compact_key(company_name):
                    continue
                if d_key not in merged or item.get("_confidence", 1) > merged[d_key].get("_confidence", 1):
                    merged[d_key] = item
                else:
                    ex = merged[d_key]
                    if ex["listed_symbol"] is None and item["listed_symbol"]:
                        ex["listed_symbol"] = item["listed_symbol"]
                    if item["name"].endswith("Limited") and not ex["name"].endswith("Limited"):
                        ex["name"] = item["name"]

        doc.close()
        diag = f"{num_pages}p, {total_chars} chars, {matched_pages} kw-pages"
    except Exception as e:
        print(f"   [WARN] Failed parsing PDF for {symbol} ({pdf_url}): {e}")
        return [], "", False, "parse_error"

    clean_list = [
        {
            "name": it["name"],
            "listed_symbol": it["listed_symbol"],
            "relationship": it["relationship"],
            "holding_pct": it["holding_pct"],
        }
        for it in merged.values()
    ]
    clean_list.sort(key=lambda x: x["holding_pct"], reverse=True)
    return clean_list, report_period, True, diag


def remove_mutual_parent_inversions(companies_output: dict) -> None:
    sub_pairs = {
        (sym, h["listed_symbol"])
        for sym, rec in companies_output.items()
        for h in rec["subsidiaries_and_associates"]
        if h["listed_symbol"] and h["holding_pct"] > 50.0
    }
    for sym_a, sym_b in list(sub_pairs):
        if (sym_b, sym_a) in sub_pairs and sym_a < sym_b and sym_a in companies_output and sym_b in companies_output:
            child, parent = (
                (sym_b, sym_a)
                if companies_output[sym_a]["total_holdings_count"] >= companies_output[sym_b]["total_holdings_count"]
                else (sym_a, sym_b)
            )
            rec = companies_output[child]
            rec["subsidiaries_and_associates"] = [
                h for h in rec["subsidiaries_and_associates"] if h["listed_symbol"] != parent
            ]
            rec["total_holdings_count"] = len(rec["subsidiaries_and_associates"])


def save_output(out_path: str, companies_output: dict, total_universe: int) -> None:
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    sorted_cos = dict(sorted(companies_output.items()))
    payload = {
        "last_updated_utc": datetime.now(timezone.utc).isoformat(),
        "universe": "PSX-ALL",
        "total_psx_companies": total_universe,
        "companies_processed": len(sorted_cos),
        "companies_with_pdfs": sum(1 for c in sorted_cos.values() if c.get("source_pdf")),
        "companies_with_subsidiaries": sum(1 for c in sorted_cos.values() if c.get("total_holdings_count", 0) > 0),
        "total_subsidiaries_and_associates": sum(c.get("total_holdings_count", 0) for c in sorted_cos.values()),
        "companies": sorted_cos,
    }
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, out_path)


def main():
    parser = argparse.ArgumentParser(description="Scrape subsidiaries & holdings for ALL PSX listed equities.")
    parser.add_argument("--output", default="data/psx_all_subsidiaries.json")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--end", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0, help="Max NEW companies to scrape in this batch (0 = all)")
    args = parser.parse_args()

    print("1. Initializing PSX session & fetching ALL listed PSX equity symbols...")
    refresh_psx_token()
    all_equities, norm_to_symbol, compact_to_symbol, symbol_to_name = fetch_all_psx_equities()
    total_universe = len(all_equities)
    if total_universe == 0:
        raise RuntimeError("Discovered 0 PSX equities — aborting to protect existing checkpoint.")
    print(f"   Discovered {total_universe} PSX equity companies.")

    companies_output: dict[str, dict] = {}
    if args.resume and os.path.exists(args.output):
        try:
            with open(args.output, "r", encoding="utf-8") as f:
                companies_output = json.load(f).get("companies", {})
            print(f"   Resuming: {len(companies_output)} companies already saved in {args.output}.")
        except Exception as e:
            print(f"   [WARN] Could not load checkpoint: {e}")

    target_list = all_equities[args.start:(args.end if args.end > 0 else total_universe)]
    processed = 0

    try:
        for idx, comp in enumerate(target_list, start=1):
            sym, comp_name = comp["symbol"], comp["company_name"]
            if args.resume and sym in companies_output:
                continue

            if args.limit > 0 and processed >= args.limit:
                break

            print(f"[{idx}/{len(target_list)}] Processing {sym} - {comp_name}...")
            candidates, comp_name = fetch_company_annual_pdfs(sym, comp_name)

            if not candidates:
                print(f"   No report PDF found for {sym}.")
                companies_output[sym] = {
                    "symbol": sym,
                    "company_name": comp_name,
                    "report_period": "",
                    "source_pdf": "",
                    "total_holdings_count": 0,
                    "subsidiaries_and_associates": [],
                }
            else:
                print(f"   Found {len(candidates)} report candidates (top: {candidates[0]['url']})")
                best_holdings, used_pdf, used_period, last_diag = [], candidates[0]["url"], "", ""
                for rep in candidates[:3]:
                    holdings, period, ok, diag = parse_company_annual_report(
                        rep["url"], sym, comp_name, norm_to_symbol, compact_to_symbol, symbol_to_name, allow_interim=False
                    )
                    last_diag = diag
                    if not ok:
                        continue
                    used_pdf = rep["url"]
                    if period and not used_period:
                        used_period = period
                    if holdings:
                        best_holdings = holdings
                        if period:
                            used_period = period
                        break

                if not best_holdings:
                    for rep in candidates[:1]:
                        holdings, period, ok, diag = parse_company_annual_report(
                            rep["url"], sym, comp_name, norm_to_symbol, compact_to_symbol, symbol_to_name, allow_interim=True
                        )
                        if ok and holdings:
                            best_holdings, used_pdf, last_diag = holdings, rep["url"], diag
                            if period:
                                used_period = period
                            break

                print(f"   Extracted {len(best_holdings)} holdings ({last_diag}).")
                companies_output[sym] = {
                    "symbol": sym,
                    "company_name": comp_name,
                    "report_period": used_period,
                    "source_pdf": used_pdf,
                    "total_holdings_count": len(best_holdings),
                    "subsidiaries_and_associates": best_holdings,
                }

            processed += 1
            if processed % 10 == 0:
                save_output(args.output, companies_output, total_universe)
                gc.collect()
                print(f"   [CHECKPOINT] Saved {len(companies_output)}/{total_universe} companies.")
            time.sleep(0.35)
    except KeyboardInterrupt:
        print("\n[INFO] Interrupted — saving checkpoint...")

    if processed == 0:
        print(f"\nAll {len(companies_output)}/{total_universe} PSX companies are already processed.")
        return

    remove_mutual_parent_inversions(companies_output)
    save_output(args.output, companies_output, total_universe)
    subs_cos = sum(1 for c in companies_output.values() if c["total_holdings_count"] > 0)
    total_ents = sum(c["total_holdings_count"] for c in companies_output.values())
    print(
        f"\nBatch done (+{processed} companies)! Total saved in {args.output}: "
        f"{len(companies_output)}/{total_universe} ({subs_cos} with subsidiaries, {total_ents} holdings)."
    )


if __name__ == "__main__":
    main()

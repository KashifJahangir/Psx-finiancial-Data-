#!/usr/bin/env python3
"""
PSX Bloomberg-Style Corporate Graph & Supply Chain Extractor (v1.3)
- Extracts Subsidiaries, Associates, Suppliers, Customers, and Competitors from PSX Annual Reports
- Automatically validates all extracted PSX ticker symbols against dps.psx.com.pk/market-watch
- Excludes sector words from token matching to prevent cross-linking unrelated companies
- Filters out non-operational noise (auditors, rating agencies, routine banks, employee/mutual funds)
- Supports KMI-30, KSE-100, All PSX equities, custom symbols, or local PDF folder
- Automatically rotates across comma-separated GEMINI_API_KEYS on 429 quota limits
- Stores ALL companies in ONE consolidated JSON file: output/psx_corporate_graph.json
"""

import argparse
import concurrent.futures
import csv
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple
from urllib.parse import urljoin

import pymupdf
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

DPS_BASE = "https://dps.psx.com.pk"
FIN_BASE = "https://financials.psx.com.pk"

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

PRINT_LOCK = threading.Lock()


def log(msg: str):
    with PRINT_LOCK:
        print(msg, flush=True)


# ---------------------------------------------------------------------------
# 1. STRICT OUTPUT SCHEMA (BLOOMBERG-STYLE CORPORATE GRAPH)
# ---------------------------------------------------------------------------


class RelatedEntity(BaseModel):
    name: str = Field(description="Full legal name of the subsidiary or associated company")
    psx_symbol: Optional[str] = Field(
        default=None, description="PSX ticker symbol if listed on Pakistan Stock Exchange, else null"
    )
    is_listed: bool = Field(default=False, description="True if publicly listed on PSX or another exchange")
    ownership_pct: Optional[float] = Field(
        default=None, description="Exact shareholding percentage (e.g., 55.0, 100.0, 24.5) if disclosed"
    )
    business_activity: Optional[str] = Field(
        default=None, description="Short 3-8 word description of what this entity does"
    )


class SupplyChainPartner(BaseModel):
    name: str = Field(description="Company, vendor, OEM, customer, or distributor name")
    psx_symbol: Optional[str] = Field(
        default=None, description="PSX ticker symbol if it is a PSX-listed company, else null"
    )
    item_or_service: str = Field(
        description="What is bought or sold (e.g., Coal/Power, Raw Materials, Smartphones, Electricity, Gas)"
    )
    is_related_party: bool = Field(
        default=False, description="True if identified from Related Party Transactions (IAS 24)"
    )


class CompetitorPeer(BaseModel):
    name: str = Field(description="Direct competitor company name")
    psx_symbol: Optional[str] = Field(default=None, description="PSX ticker symbol if listed on PSX")
    source: Literal["pdf_report", "sector_peer"] = Field(
        description="'pdf_report' if explicitly named in the PDF, or 'sector_peer' if standard direct PSX sector peer"
    )
    reason: str = Field(description="Short 3-8 word reason (e.g., Direct cement peer in North Pakistan)")


class CompanyCorporateGraph(BaseModel):
    symbol: str
    company_name: str
    period_label: str = Field(description="e.g., FY2025, FY2026")
    sector: str = Field(description="PSX sector (e.g., Cement, Commercial Banks, Fertilizer, Technology)")
    parent_company: Optional[str] = Field(
        default=None, description="Immediate or ultimate holding/parent company name (>20% control) if disclosed, else null"
    )
    parent_ownership_pct: Optional[float] = Field(default=None)

    subsidiaries: List[RelatedEntity] = Field(default_factory=list)
    associates: List[RelatedEntity] = Field(default_factory=list)
    suppliers: List[SupplyChainPartner] = Field(default_factory=list)
    customers: List[SupplyChainPartner] = Field(default_factory=list)
    competitors: List[CompetitorPeer] = Field(default_factory=list)

    source_pages: List[int] = Field(description="1-indexed PDF page numbers used for extraction")
    extraction_notes: str = Field(description="Short factual note on notes/sections used")


# ---------------------------------------------------------------------------
# 2. PSX SYMBOL VALIDATOR & POST-PROCESSOR
# ---------------------------------------------------------------------------

STOPWORDS = {
    "limited", "ltd", "private", "pvt", "company", "co", "pakistan", "pak",
    "the", "and", "of", "for", "in", "group", "holdings", "holding",
    "industries", "industry", "mills", "corporation", "corp", "services",
    "enterprises", "international", "management", "guarantee", "inc", "llc",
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


def _tokenize(name: str) -> set:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return {w for w in words if len(w) >= 3 and w not in STOPWORDS}


def validate_psx_symbol(
    name: str,
    raw_symbol: Optional[str],
    official_dir: Dict[str, str],
) -> Tuple[Optional[str], bool]:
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
        name_toks = _tokenize(clean_name)
        off_toks = _tokenize(off_name)
        if name_toks and off_toks and (name_toks & off_toks):
            return sym, True

    name_toks = _tokenize(clean_name)
    if len(name_toks) >= 2:
        best_sym = None
        best_overlap = 0
        for cand_sym, off_name in official_dir.items():
            overlap = len(name_toks & _tokenize(off_name))
            if overlap >= 2 and overlap > best_overlap:
                best_overlap = overlap
                best_sym = cand_sym
        if best_sym:
            return best_sym, True

    return None, False


def _is_noise_supplier(name: str, item_or_service: str, sector: str) -> bool:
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


def _is_employee_fund(name: str, activity: str) -> bool:
    combined = f"{name} {activity}".lower()
    return any(re.search(pat, combined) for pat in EMPLOYEE_FUND_PATTERNS)


def sanitize_graph_dict(data: dict, official_dir: Dict[str, str]) -> dict:
    sector = (data.get("sector") or "").strip()
    parent = (data.get("parent_company") or "").strip() or None
    data["parent_company"] = parent

    if data.get("parent_ownership_pct") is not None and data["parent_ownership_pct"] < 20.0:
        data["parent_company"] = None
        data["parent_ownership_pct"] = None
        parent = None

    own_sym = (data.get("symbol") or "").upper()

    seen = set()
    clean_subs = []
    for sub in data.get("subsidiaries") or []:
        sub["name"] = (sub.get("name") or "").strip()
        if not sub["name"] or sub["name"].lower() in seen:
            continue
        seen.add(sub["name"].lower())
        sym, listed = validate_psx_symbol(sub["name"], sub.get("psx_symbol"), official_dir)
        sub["psx_symbol"] = sym
        sub["is_listed"] = listed
        clean_subs.append(sub)
    data["subsidiaries"] = clean_subs

    seen = set()
    clean_assoc = []
    is_bank = "bank" in sector.lower()
    for assoc in data.get("associates") or []:
        assoc["name"] = (assoc.get("name") or "").strip()
        activity = (assoc.get("business_activity") or "").strip()
        low = assoc["name"].lower()
        if not assoc["name"] or low in seen:
            continue
        if parent and low == parent.lower():
            continue
        if _is_employee_fund(assoc["name"], activity):
            continue
        if is_bank and ("fund" in low or "mutual fund" in activity.lower()):
            continue
        seen.add(low)
        sym, listed = validate_psx_symbol(assoc["name"], assoc.get("psx_symbol"), official_dir)
        assoc["psx_symbol"] = sym
        assoc["is_listed"] = listed
        clean_assoc.append(assoc)
    data["associates"] = clean_assoc

    seen = set()
    clean_sup = []
    for sup in data.get("suppliers") or []:
        sup["name"] = (sup.get("name") or "").strip()
        item = (sup.get("item_or_service") or "").strip()
        if not sup["name"] or sup["name"].lower() in seen or _is_noise_supplier(sup["name"], item, sector):
            continue
        seen.add(sup["name"].lower())
        sym, _ = validate_psx_symbol(sup["name"], sup.get("psx_symbol"), official_dir)
        sup["psx_symbol"] = sym
        clean_sup.append(sup)
    data["suppliers"] = clean_sup

    seen = set()
    clean_cust = []
    for cust in data.get("customers") or []:
        cust["name"] = (cust.get("name") or "").strip()
        if not cust["name"] or cust["name"].lower() in seen:
            continue
        seen.add(cust["name"].lower())
        sym, _ = validate_psx_symbol(cust["name"], cust.get("psx_symbol"), official_dir)
        cust["psx_symbol"] = sym
        clean_cust.append(cust)
    data["customers"] = clean_cust

    seen = set()
    clean_comp = []
    for comp in data.get("competitors") or []:
        raw_name = (comp.get("name") or "").strip()
        fixed_name = NAME_TYPO_FIXES.get(raw_name.lower(), raw_name)
        comp["name"] = fixed_name
        low = fixed_name.lower()
        if not fixed_name or low in seen:
            continue
        if "credit rating" in low or "credit rating" in (comp.get("reason") or "").lower():
            continue
        sym, _ = validate_psx_symbol(fixed_name, comp.get("psx_symbol"), official_dir)
        if sym == own_sym:
            continue
        seen.add(low)
        comp["psx_symbol"] = sym
        clean_comp.append(comp)
    data["competitors"] = clean_comp

    return data


# ---------------------------------------------------------------------------
# 3. DIRECT PSX API CLIENT (KMI-30, KSE-100, ALL PSX + FINANCIALS.PSX.COM.PK)
# ---------------------------------------------------------------------------


def parse_date_sort_key(text: str) -> int:
    text = (text or "").strip()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return int(m.group(1) + m.group(2) + m.group(3))
    for fmt in ("%b %d, %Y", "%d %b %Y", "%d-%m-%Y", "%Y"):
        try:
            return int(datetime.strptime(text, fmt).strftime("%Y%m%d"))
        except ValueError:
            continue
    years = re.findall(r"\b(20\d{2})\b", text)
    return int(max(years)) * 10000 if years else 0


class PSXDirectClient:
    """Thread-safe per-worker client for PSX indices and financials.psx.com.pk PDFs."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(HTTP_HEADERS)

    def fetch_official_directory(self) -> Dict[str, str]:
        """Fetches {SYMBOL: Official Company Name} from dps.psx.com.pk/market-watch."""
        directory: Dict[str, str] = {}
        try:
            resp = self.session.get(f"{DPS_BASE}/market-watch", timeout=(10, 25))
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
                directory[sym] = title or sym
            log(f"Loaded {len(directory)} official PSX symbols for ticker validation.")
        except Exception as e:
            log(f"[WARN] Could not load market-watch directory ({e}).")
        return directory

    def fetch_index_symbols(self, index_code: Literal["KSE100", "KMI30"]) -> List[str]:
        url = f"{DPS_BASE}/indices/{index_code}"
        expected_min = 25 if index_code == "KMI30" else 80
        expected_max = 30 if index_code == "KMI30" else 100
        last_err = None

        for attempt in range(1, 4):
            try:
                resp = self.session.get(url, timeout=(10, 25))
                resp.raise_for_status()
                soup = BeautifulSoup(resp.text, "html.parser")
                symbols: List[str] = []
                seen = set()
                sym_re = re.compile(r"^[A-Z0-9]{2,12}$")

                for a in soup.select('a[href*="/company/"]'):
                    m = re.search(r"/company/([A-Za-z0-9]+)", a.get("href", ""))
                    if not m:
                        continue
                    sym = m.group(1).upper()
                    if sym_re.match(sym) and sym not in seen:
                        seen.add(sym)
                        symbols.append(sym)

                if len(symbols) >= expected_min:
                    return symbols[:expected_max]
                last_err = RuntimeError(f"Found only {len(symbols)} symbols for {index_code}.")
            except Exception as e:
                last_err = e
            time.sleep(2 * attempt)
        raise RuntimeError(f"Failed fetching {index_code} list: {last_err}")

    def fetch_all_psx_equity_symbols(self) -> List[str]:
        sym_re = re.compile(r"^[A-Z0-9]{2,12}$")

        try:
            resp = self.session.get(f"{FIN_BASE}/", timeout=(10, 25))
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            symbols = []
            for opt in soup.select("#country option, select option"):
                val = (opt.get("value") or "").strip().upper()
                if sym_re.match(val):
                    symbols.append(val)
            symbols = sorted(set(symbols))
            if len(symbols) >= 100:
                return symbols
        except Exception as e:
            log(f"[WARN] financials.psx.com.pk symbol list failed ({e}), trying market-watch ...")

        resp = self.session.get(f"{DPS_BASE}/market-watch", timeout=(10, 25))
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        symbols = []
        for a in soup.select('a[href*="/company/"]'):
            m = re.search(r"/company/([A-Za-z0-9]+)", a.get("href", ""))
            if m and sym_re.match(m.group(1).upper()):
                symbols.append(m.group(1).upper())
        symbols = sorted(set(symbols))
        if not symbols:
            raise RuntimeError("Could not fetch PSX equity symbols.")
        return symbols

    def find_annual_report_candidates(self, symbol: str) -> List[Dict[str, str]]:
        url = f"{FIN_BASE}/annQtrStmts.php"
        headers = {
            "Referer": f"{FIN_BASE}/",
            "Origin": FIN_BASE,
            "X-Requested-With": "XMLHttpRequest",
        }

        rows = None
        last_err = None
        for attempt in range(1, 4):
            try:
                resp = self.session.post(
                    url,
                    data={"name": "get_comp_data", "smbCode": symbol.upper()},
                    headers=headers,
                    timeout=(10, 25),
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    last_err = f"HTTP {resp.status_code}"
                    time.sleep(2 * attempt)
                    continue
                resp.raise_for_status()
                text = resp.text.strip()
                if not text:
                    return []
                rows = resp.json()
                break
            except Exception as e:
                last_err = e
                time.sleep(2 * attempt)

        if rows is None:
            raise RuntimeError(f"PSX financials lookup failed for {symbol}: {last_err}")
        if not isinstance(rows, list):
            return []

        candidates: List[Tuple[int, int, Dict[str, str]]] = []
        seen_urls = set()

        for row in rows:
            rep_html = str(row.get("Reports", ""))
            soup = BeautifulSoup(rep_html, "html.parser")
            a = soup.find("a", href=True)
            if not a:
                continue

            link_text = a.get_text(" ", strip=True).lower()
            href = a["href"].strip()
            if "annual" not in link_text and "annual" not in href.lower():
                continue

            pdf_url = urljoin(f"{FIN_BASE}/", href
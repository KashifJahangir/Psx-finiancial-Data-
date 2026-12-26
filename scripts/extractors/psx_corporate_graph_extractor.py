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

            pdf_url = urljoin(f"{FIN_BASE}/", href)
            if pdf_url in seen_urls:
                continue
            seen_urls.add(pdf_url)

            period_str = str(row.get("period_ended", "")).strip()
            posting_str = str(row.get("posting_date", "")).strip()
            candidates.append(
                (
                    parse_date_sort_key(period_str),
                    parse_date_sort_key(posting_str),
                    {
                        "pdf_url": pdf_url,
                        "period": period_str,
                        "posting_date": posting_str,
                        "source": "financials.psx.com.pk",
                    },
                )
            )

        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [c[2] for c in candidates[:2]]

    def download_valid_annual_pdf(
        self,
        symbol: str,
        candidates: List[Dict[str, str]],
        dest_path: Path,
        max_mb: int = 80,
        max_dl_seconds: int = 300,
        stop_event: Optional[threading.Event] = None,
    ) -> Tuple[Optional[Dict[str, str]], str]:
        last_reason = "No candidate URLs"
        dl_headers = {"Referer": f"{FIN_BASE}/", "Connection": "close"}

        for cand in candidates:
            if stop_event and stop_event.is_set():
                return None, "Interrupted"

            pdf_url = cand["pdf_url"]
            urls_to_try = [pdf_url]
            m_id = re.search(r"id=(\d+)$", pdf_url)
            if m_id:
                urls_to_try.insert(0, f"{DPS_BASE}/download/document/{m_id.group(1)}.pdf")

            for try_url in urls_to_try:
                if stop_event and stop_event.is_set():
                    return None, "Interrupted"
                dest_path.unlink(missing_ok=True)
                try:
                    t_start = time.time()
                    with self.session.get(
                        try_url,
                        headers=dl_headers,
                        stream=True,
                        timeout=(15, 30),
                        allow_redirects=True,
                    ) as r:
                        if r.status_code != 200:
                            last_reason = f"HTTP {r.status_code} on {try_url}"
                            continue

                        expected_mb = None
                        cl = r.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            expected_mb = int(cl) / (1024 * 1024)
                            if expected_mb > max_mb:
                                last_reason = f"PDF too large ({expected_mb:.1f} MB > {max_mb} MB cap)"
                                break

                        total_bytes = 0
                        max_bytes = max_mb * 1024 * 1024
                        first_chunk = True
                        valid_pdf = True

                        last_log_t = t_start
                        stall_t = t_start
                        stall_bytes = 0

                        with open(dest_path, "wb") as f:
                            for chunk in r.iter_content(chunk_size=131072):
                                if stop_event and stop_event.is_set():
                                    valid_pdf = False
                                    last_reason = "Interrupted"
                                    break
                                if not chunk:
                                    continue
                                if first_chunk:
                                    first_chunk = False
                                    if not chunk.lstrip().startswith(b"%PDF"):
                                        valid_pdf = False
                                        last_reason = f"Non-PDF response from {try_url}"
                                        break

                                total_bytes += len(chunk)
                                f.write(chunk)

                                now = time.time()
                                elapsed = now - t_start

                                if total_bytes > max_bytes:
                                    valid_pdf = False
                                    last_reason = f"Exceeded {max_mb} MB cap"
                                    break

                                if elapsed > max_dl_seconds:
                                    valid_pdf = False
                                    last_reason = (
                                        f"Download timeout (>{max_dl_seconds}s, got {total_bytes/(1024*1024):.1f} MB)"
                                    )
                                    break

                                if now - stall_t >= 20.0:
                                    recent_kbps = ((total_bytes - stall_bytes) / 1024.0) / (now - stall_t)
                                    if recent_kbps < 2.0:
                                        valid_pdf = False
                                        last_reason = (
                                            f"Stalled at {recent_kbps:.1f} KB/s ({total_bytes/(1024*1024):.1f} MB)"
                                        )
                                        break
                                    stall_t = now
                                    stall_bytes = total_bytes

                                if now - last_log_t >= 15.0:
                                    mb = total_bytes / (1024 * 1024)
                                    kbps = (total_bytes / 1024.0) / max(elapsed, 0.1)
                                    tot_str = f"/{expected_mb:.1f} MB" if expected_mb else " MB"
                                    log(f"    [DL {symbol}] {mb:.1f}{tot_str} ({kbps:.0f} KB/s, {elapsed:.0f}s)")
                                    last_log_t = now

                    if not valid_pdf or total_bytes < 15_000:
                        dest_path.unlink(missing_ok=True)
                        if "timeout" in last_reason.lower() or "stalled" in last_reason.lower():
                            return None, last_reason
                        continue

                    doc = pymupdf.open(str(dest_path))
                    page_count = len(doc)
                    doc.close()

                    if page_count < 8:
                        last_reason = f"Skipped {page_count}-page cover letter ({cand['period']})"
                        log(f"    [DL {symbol}] {last_reason}, trying next candidate...")
                        dest_path.unlink(missing_ok=True)
                        break

                    dt = max(time.time() - t_start, 0.1)
                    mb = total_bytes / (1024 * 1024)
                    return cand, f"{mb:.1f} MB ({page_count} pages) in {dt:.1f}s"
                except requests.exceptions.Timeout:
                    last_reason = f"Socket timeout (>30s idle) on {try_url}"
                    dest_path.unlink(missing_ok=True)
                except Exception as e:
                    last_reason = str(e)
                    dest_path.unlink(missing_ok=True)

        return None, last_reason


# ---------------------------------------------------------------------------
# 4. PDF PAGE FILTER FOR SUBSIDIARIES, ASSOCIATES & SUPPLY CHAIN
# ---------------------------------------------------------------------------

SECTION_PATTERNS = {
    "group_structure": [
        r"legal\s+status\s+and\s+(?:nature\s+of\s+business|operations)",
        r"the\s+group\s+consists\s+of",
        r"subsidiary\s+compan(?:y|ies)",
        r"holding\s+company",
        r"ultimate\s+parent",
    ],
    "investments_note": [
        r"long[- ]term\s+investments",
        r"investments\s+in\s+(?:subsidiar|associat)",
        r"investment\s+in\s+associated\s+(?:compan|undertaking)",
        r"equity\s+accounted\s+investees",
        r"percentage\s+of\s+holding",
        r"joint\s+venture",
    ],
    "related_parties": [
        r"transactions\s+with\s+related\s+parties",
        r"related\s+party\s+transactions",
        r"associated\s+undertakings",
        r"purchases\s+of\s+goods",
        r"sale\s+of\s+goods",
    ],
    "supply_chain_overview": [
        r"value\s+chain",
        r"supply\s+chain",
        r"key\s+suppliers",
        r"raw\s+material\s+suppliers",
        r"major\s+customers",
        r"principal\s+customers",
        r"competitors",
        r"market\s+share",
    ],
}


def find_relevant_pages(pdf_path: str) -> Tuple[List[int], bool]:
    doc = pymupdf.open(pdf_path)
    total_pages = len(doc)
    total_chars = 0
    buckets: dict[str, List[Tuple[int, int]]] = {k: [] for k in SECTION_PATTERNS}

    for idx in range(total_pages):
        text = doc[idx].get_text("text") or ""
        stripped = text.strip()
        total_chars += len(stripped)
        if len(stripped) < 150:
            continue

        lower = text.lower()
        for bucket, patterns in SECTION_PATTERNS.items():
            hits = sum(1 for pat in patterns if re.search(pat, lower))
            if hits > 0:
                score = hits * 10
                if bucket == "investments_note" and ("%" in text or "holding" in lower):
                    score += 12
                if bucket == "related_parties" and ("purchase" in lower or "sale" in lower or "dividend" in lower):
                    score += 10
                if bucket == "group_structure" and ("1." in text or "subsidiary" in lower):
                    score += 8
                buckets[bucket].append((score, idx))

    doc.close()

    avg_chars = total_chars / max(total_pages, 1)
    if avg_chars < 120:
        return [], True

    quotas = {
        "group_structure": 3,
        "investments_note": 4,
        "related_parties": 4,
        "supply_chain_overview": 2,
    }
    selected = set()

    for bucket, quota in quotas.items():
        ranked = sorted(buckets[bucket], key=lambda x: x[0], reverse=True)
        added = 0
        for _, idx in ranked:
            if added >= quota:
                break
            if idx not in selected:
                selected.add(idx)
                added += 1
                if idx + 1 < total_pages:
                    selected.add(idx + 1)

    if not selected:
        return [], False

    return sorted(selected), False


def build_text_payload(pdf_path: str, page_indices: List[int]) -> str:
    doc = pymupdf.open(pdf_path)
    chunks = [f"=== PDF PAGE {idx + 1} ===\n{doc[idx].get_text('text')}" for idx in page_indices]
    doc.close()
    return "\n\n".join(chunks)


# ---------------------------------------------------------------------------
# 5. GEMINI KEY POOL & STRUCTURED EXTRACTION
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """
You are a senior Pakistani equity research analyst building a Bloomberg-style Corporate Ownership & Supply Chain Graph for PSX companies.

STRICT RULES:
1. PARENT, SUBSIDIARIES & ASSOCIATES (STRICTLY FROM PDF):
  - Only set `parent_company` if an entity holds a controlling stake (>50% or explicitly called "Holding Company" / "Parent Company"). Do NOT repeat `parent_company` inside `associates`.
  - Extract all Subsidiaries (>50% ownership or controlled) and Associated Companies / Joint Ventures (20%-50% or significant influence) from Note 1, Long-Term Investments Note, and Related Party Notes.
  - Do NOT list employee provident/gratuity funds or (for Commercial Banks) open-ended mutual funds under `associates`.
  - Include exact `ownership_pct` whenever written in the PDF (do not guess).
  - Only set `psx_symbol` if you are 100% certain of the exact official PSX ticker (e.g., ATRL not ARL, OGDC not OGDCL, SEARL not SEARLE, GATM not GATI, ATIL not AICL for Atlas Insurance, GAL not AGL for Ghandhara Automobiles, GHNI not GIL for Ghandhara Industries, GTYR not GTR, CPPL not CPL, GLAXO not GSK). If unsure or unlisted, set `psx_symbol = null`.
  - Do NOT include the company itself in any list.
2. SUPPLIERS & CUSTOMERS (OPERATIONAL ONLY):
  - Extract real operational suppliers/vendors (raw materials, gas/power like SNGP/SSGC/PSO, OEMs, packaging, logistics).
  - STRICTLY EXCLUDE external auditors, credit rating agencies, regulators (SBP/SECP), and routine commercial banks providing loans/accounts from `suppliers`.
  - Extract real named customers/buyers/distributors (CPPA-G for IPPs, OMCs, major corporate buyers). Do NOT invent fake names.
3. COMPETITORS (PSX PEERS):
  - Extract competitors mentioned in the PDF (`source = "pdf_report"`) plus 3-4 direct PSX-listed sector peers (`source = "sector_peer"`) with exact current PSX tickers (note: FFBL merged into FFC; DAWH is now ENGROH). Never list credit rating agencies as competitors.
4. DEDUPLICATE & TRIM:
  - Never repeat the same company twice inside the same list. No leading or trailing spaces in names.
"""


class GeminiKeyPool:
    def __init__(self):
        raw = os.getenv("GEMINI_API_KEYS", "")
        keys = [k.strip() for k in raw.split(",") if k.strip()]
        if not keys and os.getenv("GEMINI_API_KEY"):
            keys = [os.getenv("GEMINI_API_KEY").strip()]
        if not keys:
            raise RuntimeError("No GEMINI_API_KEYS or GEMINI_API_KEY environment variable set.")
        self.keys = keys
        self.index = 0
        self.lock = threading.Lock()
        log(f"[KEY POOL] Loaded {len(self.keys)} Gemini API key(s).")

    def current_client(self) -> Tuple[int, genai.Client]:
        with self.lock:
            return self.index, genai.Client(api_key=self.keys[self.index])

    def rotate(self, failed_index: int) -> bool:
        with self.lock:
            if self.index > failed_index:
                return True
            if self.index + 1 < len(self.keys):
                self.index += 1
                log(f"    [KEY POOL] Switched to API key #{self.index + 1}/{len(self.keys)}")
                return True
            return False


KEY_POOL: Optional[GeminiKeyPool] = None


def call_gemini_with_retry(
    contents: list,
    primary_model: str,
    fallback_model: Optional[str] = None,
    max_retries: int = 2,
) -> CompanyCorporateGraph:
    global KEY_POOL
    if KEY_POOL is None:
        KEY_POOL = GeminiKeyPool()

    models_to_try = [primary_model]
    if fallback_model and fallback_model != primary_model:
        models_to_try.append(fallback_model)

    last_error = None
    for model_name in models_to_try:
        while True:
            key_idx, client = KEY_POOL.current_client()
            rotated = False

            for attempt in range(1, max_retries + 1):
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            system_instruction=SYSTEM_PROMPT,
                            response_mime_type="application/json",
                            response_schema=CompanyCorporateGraph,
                            temperature=0.0,
                        ),
                    )
                    return CompanyCorporateGraph.model_validate_json(response.text)
                except genai_errors.APIError as e:
                    last_error = e
                    code = getattr(e, "code", None)

                    if code == 429:
                        log(f"    [API 429 on key #{key_idx + 1}] Quota hit.")
                        if KEY_POOL.rotate(key_idx):
                            rotated = True
                            break
                        raise RuntimeError("ALL_KEYS_EXHAUSTED") from e

                    if code not in (500, 503, 504):
                        raise
                    wait_sec = 5 * (2 ** (attempt - 1))
                    log(
                        f"    [API {code} on {model_name}] Attempt {attempt}/{max_retries} failed. Retrying in {wait_sec}s..."
                    )
                    time.sleep(wait_sec)

            if not rotated:
                break

        if len(models_to_try) > 1 and model_name == primary_model:
            log(f"    Switching to fallback model: {fallback_model} ...")

    raise last_error


def extract_graph_with_gemini(
    symbol: str,
    pdf_path: str,
    page_indices: List[int],
    model_name: str,
    fallback_model: Optional[str],
) -> CompanyCorporateGraph:
    user_instruction = (
        f"Extract the corporate ownership & supply chain graph for PSX symbol '{symbol}' from these Annual Report pages. "
        "Return Subsidiaries, Associates, Suppliers, Customers, and Competitors."
    )
    contents = [f"{user_instruction}\n\n{build_text_payload(pdf_path, page_indices)}"]
    return call_gemini_with_retry(contents, model_name, fallback_model)


# ---------------------------------------------------------------------------
# 6. SINGLE-FILE JSON STORE & CSV AUDIT SUMMARY
# ---------------------------------------------------------------------------


def load_master_db(db_path: Path) -> Dict[str, dict]:
    if db_path.exists():
        try:
            raw = json.loads(db_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("stocks"), dict):
                return raw["stocks"]
        except Exception:
            pass
    return {}


def save_master_db(stocks: Dict[str, dict], db_path: Path, last_scope: str):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ok_cnt = sum(1 for v in stocks.values() if v.get("status") == "completed")
    failed_cnt = len(stocks) - ok_cnt

    wrapper = {
        "schema_version": "1.0",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "last_scope": last_scope,
        "summary": {
            "total_stocks": len(stocks),
            "completed": ok_cnt,
            "failed_or_pending": failed_cnt,
        },
        "stocks": {k: stocks[k] for k in sorted(stocks.keys())},
    }
    db_path.write_text(json.dumps(wrapper, indent=2), encoding="utf-8")


def write_summary_csv(stocks: Dict[str, dict], csv_path: Path):
    fields = [
        "symbol", "status", "period_label", "sector", "parent_company",
        "subsidiaries_count", "associates_count", "suppliers_count",
        "customers_count", "competitors_count", "pdf_url", "updated_at",
    ]
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for sym in sorted(stocks.keys()):
            entry = stocks[sym]
            data = entry.get("data") or {}
            meta = entry.get("psx_report_meta") or {}
            writer.writerow(
                {
                    "symbol": sym,
                    "status": entry.get("status", ""),
                    "period_label": data.get("period_label", ""),
                    "sector": data.get("sector", ""),
                    "parent_company": data.get("parent_company") or "",
                    "subsidiaries_count": len(data.get("subsidiaries") or []),
                    "associates_count": len(data.get("associates") or []),
                    "suppliers_count": len(data.get("suppliers") or []),
                    "customers_count": len(data.get("customers") or []),
                    "competitors_count": len(data.get("competitors") or []),
                    "pdf_url": meta.get("pdf_url", ""),
                    "updated_at": entry.get("updated_at", ""),
                }
            )


# ---------------------------------------------------------------------------
# 7. EXTRACTION & PARALLEL BATCH RUNNER
# ---------------------------------------------------------------------------


def process_pdf(
    pdf_path: str,
    symbol: str,
    model_name: str,
    fallback_model: Optional[str],
    official_dir: Dict[str, str],
    psx_meta: Optional[dict] = None,
) -> dict:
    log(f"[{symbol}] Scanning PDF for Group Structure, Investments & Related Parties ...")
    page_indices, is_scanned = find_relevant_pages(pdf_path)

    if is_scanned:
        log(f"[{symbol}] Scanned/image-only PDF detected.")
        return {
            "status": "scanned_pdf",
            "message": "Scanned PDF (no embedded text)",
            "psx_report_meta": psx_meta or {},
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "data": None,
        }

    if not page_indices:
        log(f"[{symbol}] No relevant ownership/supply-chain pages matched.")
        return {
            "status": "no_notes_found",
            "message": "No ownership/related-party notes matched",
            "psx_report_meta": psx_meta or {},
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "data": None,
        }

    log(f"[{symbol}] Candidate pages (1-indexed): {[p + 1 for p in page_indices]}")
    log(f"[{symbol}] Extracting corporate graph via {model_name} ...")
    graph = extract_graph_with_gemini(symbol, pdf_path, page_indices, model_name, fallback_model)
    cleaned = sanitize_graph_dict(graph.model_dump(), official_dir)

    log(
        f"[{symbol}] Extracted -> Subsidiaries: {len(cleaned['subsidiaries'])} | Associates: {len(cleaned['associates'])} | "
        f"Suppliers: {len(cleaned['suppliers'])} | Customers: {len(cleaned['customers'])} | Competitors: {len(cleaned['competitors'])}"
    )

    return {
        "status": "completed",
        "message": "OK",
        "psx_report_meta": psx_meta or {},
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "data": cleaned,
    }


def download_worker(
    symbol: str,
    prev_entry: dict,
    force: bool,
    pdf_dir: Path,
    max_mb: int,
    dl_timeout: int,
    stop_event: threading.Event,
) -> dict:
    if stop_event.is_set():
        return {"symbol": symbol, "stage": "interrupted"}

    client = PSXDirectClient()
    try:
        candidates = client.find_annual_report_candidates(symbol)
    except Exception as e:
        return {"symbol": symbol, "stage": "dps_lookup_failed", "message": str(e)}

    if not candidates:
        return {"symbol": symbol, "stage": "no_annual_pdf_found", "message": "No Annual Report on financials.psx.com.pk"}

    top_url = candidates[0]["pdf_url"]
    prev_url = (prev_entry.get("psx_report_meta") or {}).get("pdf_url")
    if not force and prev_entry.get("status") == "completed" and prev_url == top_url:
        return {"symbol": symbol, "stage": "skipped", "period": candidates[0]["period"], "pdf_url": top_url}

    log(f"    [DL {symbol}] Starting {candidates[0]['period']} Annual Report ...")
    pdf_file = pdf_dir / f"{symbol}_annual.pdf"
    chosen_meta, dl_msg = client.download_valid_annual_pdf(
        symbol=symbol,
        candidates=candidates,
        dest_path=pdf_file,
        max_mb=max_mb,
        max_dl_seconds=dl_timeout,
        stop_event=stop_event,
    )
    if not chosen_meta:
        return {"symbol": symbol, "stage": "download_failed", "message": dl_msg, "pdf_url": top_url}

    return {
        "symbol": symbol,
        "stage": "downloaded",
        "pdf_file": pdf_file,
        "meta": chosen_meta,
        "dl_msg": dl_msg,
    }


def run_direct_psx_batch(args):
    db_path = Path(args.out_json)
    summary_csv = db_path.parent / "corporate_graph_summary.csv"
    stocks = load_master_db(db_path)

    psx = PSXDirectClient()
    official_dir = psx.fetch_official_directory()

    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        scope_label = f"custom:{len(symbols)}"
    elif args.scope == "kmi30":
        log("Pulling KMI-30 symbols from https://dps.psx.com.pk/indices/KMI30 ...")
        symbols = psx.fetch_index_symbols("KMI30")
        scope_label = "kmi30"
    elif args.scope == "kse100":
        log("Pulling KSE-100 symbols from https://dps.psx.com.pk/indices/KSE100 ...")
        symbols = psx.fetch_index_symbols("KSE100")
        scope_label = "kse100"
    else:
        log("Pulling ALL PSX equity symbols from financials.psx.com.pk ...")
        symbols = psx.fetch_all_psx_equity_symbols()
        scope_label = "all"

    log(f"Loaded {len(symbols)} symbols for scope='{scope_label}'.")
    if args.limit:
        symbols = symbols[: args.limit]
        log(f"Limiting to first {len(symbols)} symbols: {', '.join(symbols)}")

    pdf_dir = Path(tempfile.mkdtemp(prefix="psx_graph_"))
    counts = {"completed": 0, "skipped": 0, "failed": 0}
    stop_event = threading.Event()
    completed = 0
    total = len(symbols)
    last_gemini_t = 0.0

    sym_iter = iter(symbols)
    in_flight: Dict[concurrent.futures.Future, str] = {}
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.workers)

    def submit_next():
        if stop_event.is_set():
            return False
        try:
            sym = next(sym_iter)
        except StopIteration:
            return False
        fut = executor.submit(
            download_worker,
            sym,
            stocks.get(sym, {}),
            args.force,
            pdf_dir,
            args.max_mb,
            args.dl_timeout,
            stop_event,
        )
        in_flight[fut] = sym
        return True

    try:
        for _ in range(args.workers):
            if not submit_next():
                break

        while in_flight and not stop_event.is_set():
            done, _ = concurrent.futures.wait(
                in_flight.keys(),
                timeout=1.0,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                sym = in_flight.pop(fut)
                completed += 1
                res = fut.result()
                stage = res.get("stage")
                submit_next()

                if stage == "skipped":
                    log(f"[{completed}/{total}] {sym}: Already extracted ({res.get('period')}). Skipped.")
                    counts["skipped"] += 1
                    continue

                if stage != "downloaded":
                    log(f"\n================ [{completed}/{total}] {sym} -> {stage.upper()} ================")
                    log(f"[{sym}] {res.get('message', '')}")
                    if stocks.get(sym, {}).get("status") != "completed":
                        stocks[sym] = {
                            "status": stage,
                            "message": res.get("message", ""),
                            "psx_report_meta": {"pdf_url": res.get("pdf_url", "")},
                            "updated_at": datetime.now().isoformat(timespec="seconds"),
                            "data": None,
                        }
                    counts["failed"] += 1
                    save_master_db(stocks, db_path, scope_label)
                    write_summary_csv(stocks, summary_csv)
                    continue

                pdf_file: Path = res["pdf_file"]
                meta: dict = res["meta"]
                log(f"\n================ [{completed}/{total}] {sym} (Pulled {res['dl_msg']}) ================")

                wait_needed = args.delay - (time.time() - last_gemini_t)
                if last_gemini_t > 0 and wait_needed > 0:
                    time.sleep(wait_needed)

                try:
                    last_gemini_t = time.time()
                    entry = process_pdf(
                        pdf_path=str(pdf_file),
                        symbol=sym,
                        model_name=args.model,
                        fallback_model=args.fallback_model,
                        official_dir=official_dir,
                        psx_meta=meta,
                    )
                    stocks[sym] = entry
                    if entry["status"] == "completed":
                        counts["completed"] += 1
                    else:
                        counts["failed"] += 1
                except RuntimeError as e:
                    if "ALL_KEYS_EXHAUSTED" in str(e):
                        log("\n[STOP] All Gemini API keys exhausted. Stopping cleanly to save progress...")
                        stop_event.set()
                        break
                    log(f"[{sym}] Extraction error: {e}")
                    if stocks.get(sym, {}).get("status") != "completed":
                        stocks[sym] = {
                            "status": "extraction_error",
                            "message": str(e),
                            "psx_report_meta": meta,
                            "updated_at": datetime.now().isoformat(timespec="seconds"),
                            "data": None,
                        }
                    counts["failed"] += 1
                except Exception as e:
                    log(f"[{sym}] Extraction error: {e}")
                    if stocks.get(sym, {}).get("status") != "completed":
                        stocks[sym] = {
                            "status": "extraction_error",
                            "message": str(e),
                            "psx_report_meta": meta,
                            "updated_at": datetime.now().isoformat(timespec="seconds"),
                            "data": None,
                        }
                    counts["failed"] += 1
                finally:
                    pdf_file.unlink(missing_ok=True)

                save_master_db(stocks, db_path, scope_label)
                write_summary_csv(stocks, summary_csv)

    except KeyboardInterrupt:
        log("\n[STOP] Interrupted — saving progress...")
        stop_event.set()
    finally:
        stop_event.set()
        executor.shutdown(wait=False, cancel_futures=True)
        save_master_db(stocks, db_path, scope_label)
        write_summary_csv(stocks, summary_csv)
        shutil.rmtree(pdf_dir, ignore_errors=True)

    log("\n================ CORPORATE GRAPH RUN COMPLETE ================")
    log(f"Completed: {counts['completed']} | Skipped: {counts['skipped']} | Failed: {counts['failed']}")
    log(f"Single JSON DB -> {db_path}")
    log(f"Audit CSV      -> {summary_csv}")


def run_local_folder_batch(args):
    folder = Path(args.folder)
    if not folder.exists() or not folder.is_dir():
        print(f"Error: Folder not found -> {folder}", file=sys.stderr)
        sys.exit(1)

    pdfs = sorted(folder.glob("*.pdf"))
    if not pdfs:
        print(f"No PDF files found in {folder}", file=sys.stderr)
        sys.exit(1)

    db_path = Path(args.out_json)
    summary_csv = db_path.parent / "corporate_graph_summary.csv"
    stocks = load_master_db(db_path)
    official_dir = PSXDirectClient().fetch_official_directory()

    for i, pdf_file in enumerate(pdfs, start=1):
        sym = re.sub(r"(_annual|_report|-\d{4})$", "", pdf_file.stem, flags=re.I).upper()
        if not args.force and stocks.get(sym, {}).get("status") == "completed":
            log(f"[{i}/{len(pdfs)}] {sym}: Already extracted in {db_path.name}. Skipped.")
            continue
        log(f"\n================ [{i}/{len(pdfs)}] {sym} ({pdf_file.name}) ================")
        try:
            entry = process_pdf(
                pdf_path=str(pdf_file),
                symbol=sym,
                model_name=args.model,
                fallback_model=args.fallback_model,
                official_dir=official_dir,
                psx_meta={"source": "local_folder", "file": pdf_file.name},
            )
            stocks[sym] = entry
        except RuntimeError as e:
            if "ALL_KEYS_EXHAUSTED" in str(e):
                log("\n[STOP] All Gemini API keys exhausted. Saving progress and exiting.")
                break
            log(f"[{sym}] Extraction error: {e}")
        except Exception as e:
            log(f"[{sym}] Extraction error: {e}")
        save_master_db(stocks, db_path, "local_folder")
        write_summary_csv(stocks, summary_csv)
        if i < len(pdfs):
            time.sleep(args.delay)


def main():
    parser = argparse.ArgumentParser(description="Extract PSX Subsidiaries, Associates & Supply Chain into one JSON")
    parser.add_argument(
        "--scope",
        choices=["kmi30", "kse100", "all"],
        default="kse100",
        help="PSX universe to pull: kmi30, kse100, or all (default: kse100)",
    )
    parser.add_argument("--symbols", default=None, help="Optional comma-separated symbols (overrides --scope)")
    parser.add_argument("--folder", default=None, help="Optional local folder of PDFs")
    parser.add_argument(
        "--out-json",
        default="output/psx_corporate_graph.json",
        help="Single consolidated JSON output file (default: output/psx_corporate_graph.json)",
    )
    parser.add_argument("--limit", type=int, default=None, help="Optional limit (e.g., --limit 10)")
    parser.add_argument("--workers", type=int, default=4, help="Parallel PDF download threads (default: 4)")
    parser.add_argument("--dl-timeout", type=int, default=300, help="Max seconds per PDF download (default: 300)")
    parser.add_argument("--max-mb", type=int, default=80, help="Skip PDFs larger than this MB cap (default: 80)")
    parser.add_argument("--delay", type=float, default=4.0, help="Seconds between Gemini calls (default: 4)")
    parser.add_argument("--model", default=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    parser.add_argument("--fallback-model", default=os.getenv("GEMINI_FALLBACK_MODEL", None))
    parser.add_argument("--force", action="store_true", help="Re-run even if already extracted for latest PSX report")
    args = parser.parse_args()

    if not os.getenv("GEMINI_API_KEYS") and not os.getenv("GEMINI_API_KEY"):
        print("Error: GEMINI_API_KEYS or GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    if args.folder:
        run_local_folder_batch(args)
    else:
        run_direct_psx_batch(args)


if __name__ == "__main__":
    main()

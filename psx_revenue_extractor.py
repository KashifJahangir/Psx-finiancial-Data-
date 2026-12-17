#!/usr/bin/env python3
"""
PSX All-in-One Direct Revenue Breakdown Extractor (GitHub Actions Ready - v10.1)
- Supports KMI-30, KSE-100, All PSX equities, custom symbols, or local PDF folder
- Stores ALL companies in ONE consolidated JSON file: output/psx_revenue_breakdowns.json
- Parallel downloads from financials.psx.com.pk with anti-hang timeouts & resume support

Usage:
  KMI-30:       python psx_revenue_extractor.py --scope kmi30
  KSE-100:      python psx_revenue_extractor.py --scope kse100
  All PSX:      python psx_revenue_extractor.py --scope all
  Custom list:  python psx_revenue_extractor.py --symbols LUCK,UBL,OGDC
  Local folder: python psx_revenue_extractor.py --folder pdfs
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
# 1. STRICT OUTPUT SCHEMA
# ---------------------------------------------------------------------------


class ProductSource(BaseModel):
    name: str = Field(description="Product or sub-stream name (e.g., Urea, Local Yarn, Export Yarn, Broadband)")
    revenue_pkr_mn: float = Field(description="Revenue strictly normalized to PKR Millions")
    volume: Optional[float] = Field(default=None, description="Sales volume if disclosed")
    volume_unit: Optional[str] = Field(default=None, description="Unit for volume (e.g., tonnes, units, MWh)")
    share_pct: Optional[float] = Field(default=None, description="Auto-computed in Python")


class RevenueSegment(BaseModel):
    name: str = Field(description="Distinct segment, product/service stream, geography (Local/Export), or income stream")
    revenue_pkr_mn: float = Field(description="Segment revenue strictly normalized to PKR Millions")
    segment_profit_pkr_mn: Optional[float] = Field(
        default=None,
        description="Segment profit (operating or pre-tax/net) in PKR Millions if disclosed",
    )
    sub_products: List[ProductSource] = Field(default_factory=list)
    share_pct: Optional[float] = Field(default=None, description="Auto-computed in Python")
    profit_per_100_sales: Optional[float] = Field(default=None, description="Auto-computed in Python")


class MoneyFlowRevenueBreakdown(BaseModel):
    symbol: str
    company_name: str
    period_label: str = Field(description="e.g., FY2025, FY2026, 9M FY2026")
    statement_type: Literal["consolidated", "unconsolidated"]
    sector_template: Literal["corporate", "bank", "insurance", "ipp"]
    breakdown_level: Literal["net", "gross"] = Field(
        description="Whether segment/product numbers are reported at Net Sales or Gross Sales level"
    )
    breakdown_type: Literal["segment", "product", "geography", "income_stream", "gross_to_net"]
    original_unit_in_pdf: str = Field(description="Exact unit header seen in tables, e.g., 'Rupees in thousand'")

    official_net_revenue_pkr_mn: float = Field(
        description="Official Net Revenue / Turnover (or Total Mark-up + Non-Markup Income for Banks, or Net Insurance Premium/Revenue for Insurers) in PKR Millions"
    )
    gross_sales_pkr_mn: Optional[float] = Field(default=None)
    sales_deductions_pkr_mn: Optional[float] = Field(
        default=0.0,
        description="Positive number representing Sales Tax + FED + Discounts + Commission/Freight subtracted from Gross Sales",
    )
    inter_segment_eliminations_pkr_mn: Optional[float] = Field(
        default=0.0,
        description="Positive number ONLY if segment revenues above INCLUDE inter-segment sales that must be subtracted to reach official_net_revenue. Set to 0 if segments are already external revenue.",
    )

    segments: List[RevenueSegment] = Field(default_factory=list)
    source_pages: List[int] = Field(description="1-indexed PDF page numbers used for extraction")
    extraction_notes: str = Field(description="Short factual note on assumptions and table/note number used")


# ---------------------------------------------------------------------------
# 2. DIRECT PSX API CLIENT (KMI-30, KSE-100, ALL PSX + FINANCIALS.PSX.COM.PK)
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
        """Pulls all listed company symbols from financials.psx.com.pk's company dropdown (with market-watch fallback)."""
        sym_re = re.compile(r"^[A-Z0-9]{2,12}$")

        # Source 1: financials.psx.com.pk company dropdown (100% matched to annQtrStmts.php)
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
            log(f"[WARN] financials.psx.com.pk symbol list failed ({e}), trying dps.psx.com.pk/market-watch ...")

        # Source 2: Fallback to dps.psx.com.pk/market-watch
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
            raise RuntimeError("Could not fetch PSX equity symbols from financials.psx.com.pk or market-watch.")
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

                                # Stall check every 20s: abort only if rolling speed < 2 KB/s
                                if now - stall_t >= 20.0:
                                    recent_kbps = ((total_bytes - stall_bytes) / 1024.0) / (now - stall_t)
                                    if recent_kbps < 2.0:
                                        valid_pdf = False
                                        last_reason = (
                                            f"Stalled at {recent_kbps:.1f} KB/s ({total_bytes/(1024*1024):.1f} MB downloaded)"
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
# 3. BUCKET-GUARANTEED LOCAL PDF PAGE FILTER
# ---------------------------------------------------------------------------

SECTION_PATTERNS = {
    "income_statement": [
        r"statement\s+of\s+profit\s+or\s+loss",
        r"profit\s+and\s+loss\s+account",
        r"consolidated\s+statement\s+of\s+profit",
    ],
    "segment_note": [
        r"operating\s+segments",
        r"segment\s+information",
        r"segment\s+reporting",
        r"segment\s+wise\s+revenue",
        r"segment\s+details",
        r"inter-?segment\s+eliminations",
        r"reportable\s+segments",
    ],
    "revenue_note": [
        r"revenue\s+from\s+contracts\s+with\s+customers",
        r"disaggregation\s+of\s+revenue",
        r"\b(?:revenue|sales|turnover)\s*[-–—]\s*net\b",
        r"\blocal\s+sales\b",
        r"\bexport\s+sales\b",
        r"\bgross\s+(?:sales|revenue|turnover)\b",
        r"less\s*:\s*sales\s+tax",
        r"mark-?up\s*/\s*return\s*/\s*interest\s+earned",
        r"fee\s+and\s+commission\s+income",
        r"net\s+insurance\s+premium",
        r"net\s+earned\s+premium",
        r"insurance\s+revenue",
        r"capacity\s+purchase\s+price",
        r"broadband|ldi|interconnect|telecom\s+services",
    ],
}

NUMERIC_LINE_RE = re.compile(r"\b\d{1,3}(?:,\d{3})+\b")


def find_relevant_pages(
    pdf_path: str,
    basis: Literal["auto", "consolidated", "unconsolidated"] = "auto",
) -> Tuple[List[int], bool]:
    doc = pymupdf.open(pdf_path)
    total_pages = len(doc)
    total_chars = 0
    buckets: dict[str, List[Tuple[int, int]]] = {k: [] for k in SECTION_PATTERNS}

    for idx in range(total_pages):
        text = doc[idx].get_text("text") or ""
        total_chars += len(text.strip())
        lower = text.lower()

        num_matches = len(NUMERIC_LINE_RE.findall(text))
        if num_matches < 4:
            continue

        is_unconsol = bool(re.search(r"\bunconsolidated\b", lower))
        is_consol = bool(re.search(r"\bconsolidated\b", lower)) and not is_unconsol

        basis_bonus = 0
        if basis in ("auto", "consolidated") and is_consol:
            basis_bonus = 20
        elif basis == "unconsolidated" and is_unconsol:
            basis_bonus = 20

        density_bonus = min(num_matches // 5, 5)

        for bucket, patterns in SECTION_PATTERNS.items():
            hits = sum(1 for pat in patterns if re.search(pat, lower))
            if hits > 0:
                score = hits * 10 + basis_bonus + density_bonus
                if bucket == "revenue_note" and ("local" in lower and "export" in lower):
                    score += 8
                if bucket == "revenue_note" and ("sales tax" in lower or "trade discount" in lower):
                    score += 6
                if bucket == "segment_note" and ("segment revenue" in lower or "external" in lower or "corporate" in lower):
                    score += 8
                buckets[bucket].append((score, idx))

    doc.close()

    avg_chars = total_chars / max(total_pages, 1)
    is_scanned = avg_chars < 120
    if is_scanned:
        return [], True

    quotas = {"income_statement": 2, "segment_note": 3, "revenue_note": 3}
    selected = set()

    for bucket, quota in quotas.items():
        ranked = sorted(buckets[bucket], key=lambda x: x[0], reverse=True)
        primary_added = 0
        for _, idx in ranked:
            if primary_added >= quota:
                break
            if idx not in selected:
                selected.add(idx)
                primary_added += 1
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


def build_image_parts(pdf_path: str, page_indices: List[int], dpi: int = 125) -> List[types.Part]:
    doc = pymupdf.open(pdf_path)
    parts: List[types.Part] = []
    for idx in page_indices:
        pix = doc[idx].get_pixmap(dpi=dpi)
        parts.append(types.Part.from_text(text=f"PDF PAGE {idx + 1}:"))
        parts.append(types.Part.from_bytes(data=pix.tobytes("jpeg"), mime_type="image/jpeg"))
    doc.close()
    return parts


# ---------------------------------------------------------------------------
# 4. GEMINI STRUCTURED EXTRACTION WITH RETRY & FALLBACK
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """
You are a senior Pakistani equity research analyst extracting financial revenue breakdowns from PSX corporate financial reports.

STRICT RULES:
1. NEVER RETURN A SINGLE 100% BUCKET:
   - NEVER output a 1-item list like "Single Operating Segment", "Textile Operations", or "Sales - net" = 100%.
   - If the IFRS 8 Operating Segments note states the company has only ONE reportable segment, IGNORE the Segment Note completely and extract the IFRS 15 Revenue / Turnover Note instead (Product/Service streams OR Local vs Export).
2. BASIS CONSISTENCY:
   - Prefer CONSOLIDATED statements when both Consolidated and Unconsolidated appear (unless instructed otherwise).
   - NEVER mix Consolidated official_net_revenue with Unconsolidated segment numbers (or vice versa).
3. UNIT NORMALIZATION:
   - Check every table header carefully ('Rupees in thousand', 'Rupees in million', 'Rs. in billion').
   - Convert ALL monetary values strictly into PKR Millions.
4. LATEST PERIOD ONLY:
   - Extract only the most recent reporting year/period column.
5. BREAKDOWN PRIORITY (Pick the richest meaningful breakdown with AT LEAST 2 distinct revenue sources):
   - Priority 1: Multi-segment Operating Segments (IFRS 8) with >= 2 real business segments + Segment Profit (e.g., Retail/Corporate/Treasury for Banks; Fire/Marine/Motor/Health for Insurers; Cement/Power/Auto for Conglomerates).
   - Priority 2: Product / Service disaggregation (IFRS 15) (e.g., Pharma vs Nutritional, Broadband vs LDI, Urea vs DAP, Capacity vs Energy).
   - Priority 3: Geography / Market split (e.g., Export Sales vs Local Sales).
   - Priority 4 (Banks): Income Streams (Mark-up on Investments, Mark-up on Advances, Fee & Commission, Foreign Exchange, Dividend/Other Income) where official_net_revenue_pkr_mn = Total Mark-up Earned + Total Non-Markup Income (or Net Mark-up + Non-Markup if segment table uses Total Income).
6. RECONCILIATION ACCURACY:
   - If segment rows are ALREADY reported as External Revenue (their sum equals official_net_revenue), set `inter_segment_eliminations_pkr_mn = 0.0`.
   - If product/geography lines are reported at GROSS sales (before Sales Tax, FED, Discounts, Commission, Rebates), set `breakdown_level = "gross"` and populate `sales_deductions_pkr_mn` as a POSITIVE number equal to total deductions.
   - Never fabricate numbers not explicitly written in the PDF.
"""


def call_gemini_with_retry(
    client: genai.Client,
    contents: list,
    primary_model: str,
    fallback_model: Optional[str] = None,
    max_retries: int = 3,
) -> MoneyFlowRevenueBreakdown:
    models_to_try = [primary_model]
    if fallback_model and fallback_model != primary_model:
        models_to_try.append(fallback_model)

    last_error = None
    for model_name in models_to_try:
        for attempt in range(1, max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        response_mime_type="application/json",
                        response_schema=MoneyFlowRevenueBreakdown,
                        temperature=0.0,
                    ),
                )
                return MoneyFlowRevenueBreakdown.model_validate_json(response.text)
            except genai_errors.APIError as e:
                last_error = e
                retryable = getattr(e, "code", None) in (429, 500, 503, 504)
                if not retryable:
                    raise
                wait_sec = 5 * (2 ** (attempt - 1))
                log(
                    f"    [API {e.code} on {model_name}] Attempt {attempt}/{max_retries} failed. Retrying in {wait_sec}s..."
                )
                time.sleep(wait_sec)
        if len(models_to_try) > 1 and model_name == primary_model:
            log(f"    Switching to fallback model: {fallback_model} ...")

    raise last_error


def extract_with_gemini(
    symbol: str,
    pdf_path: str,
    page_indices: List[int],
    use_vision: bool,
    model_name: str,
    fallback_model: Optional[str],
    basis: Literal["auto", "consolidated", "unconsolidated"] = "auto",
    extra_hint: str = "",
) -> MoneyFlowRevenueBreakdown:
    client = genai.Client()

    user_instruction = (
        f"Extract the revenue breakdown for PSX symbol '{symbol}' from the provided financial report pages. "
        "You MUST return at least 2 distinct revenue sources. Prefer multi-segment Operating Segments or Product/Service streams "
        "over trivial 99.9%/0.1% splits. Normalize all numbers to PKR Millions."
    )
    if basis != "auto":
        user_instruction += f"\nREQUIRED BASIS: Extract strictly from the {basis.upper()} financial statements."
    if extra_hint:
        user_instruction += f"\nIMPORTANT RETRY FIX: {extra_hint}"

    if use_vision:
        vision_pages = page_indices[-10:] if basis != "unconsolidated" else page_indices[:10]
        contents = [user_instruction, *build_image_parts(pdf_path, vision_pages)]
    else:
        contents = [f"{user_instruction}\n\n{build_text_payload(pdf_path, page_indices)}"]

    return call_gemini_with_retry(client, contents, model_name, fallback_model)


# ---------------------------------------------------------------------------
# 5. MATH & QUALITY RECONCILIATION GATE
# ---------------------------------------------------------------------------

GENERIC_SINGLE_LABELS = {
    "single operating segment",
    "sales - net",
    "net sales",
    "revenue - net",
    "net revenue",
    "turnover - net",
    "total revenue",
}


def reconcile_and_enrich(
    data: MoneyFlowRevenueBreakdown,
    tolerance_pct: float = 1.5,
) -> Tuple[bool, str, MoneyFlowRevenueBreakdown]:
    official = data.official_net_revenue_pkr_mn
    if official <= 0:
        return False, f"Invalid official_net_revenue_pkr_mn: {official}", data

    if not data.segments:
        return False, "No revenue segments/sources extracted.", data

    if len(data.segments) < 2:
        return (
            False,
            f"Only 1 revenue bucket returned ('{data.segments[0].name}' = 100%). Need >= 2 streams.",
            data,
        )

    if any(s.name.strip().lower() in GENERIC_SINGLE_LABELS for s in data.segments) and len(data.segments) == 1:
        return False, "Generic single-line sales label returned instead of breakdown.", data

    seg_sum = sum(s.revenue_pkr_mn for s in data.segments)
    eliminations = abs(data.inter_segment_eliminations_pkr_mn or 0.0)
    deductions = abs(data.sales_deductions_pkr_mn or 0.0)

    adjusted_net = (
        (seg_sum - eliminations - deductions)
        if data.breakdown_level == "gross"
        else (seg_sum - eliminations)
    )
    direct_diff_pct = abs(seg_sum - official) / official * 100.0
    adjusted_diff_pct = abs(adjusted_net - official) / official * 100.0

    if direct_diff_pct < adjusted_diff_pct and direct_diff_pct <= tolerance_pct:
        data.inter_segment_eliminations_pkr_mn = 0.0
        if data.breakdown_level == "net":
            data.sales_deductions_pkr_mn = 0.0
        computed_net = seg_sum
        diff_pct = direct_diff_pct
    else:
        computed_net = adjusted_net
        diff_pct = adjusted_diff_pct

    ratio = computed_net / official if official else 0
    if 900 <= ratio <= 1100 or 0.0009 <= ratio <= 0.0011:
        return False, f"1000x unit mismatch (computed={computed_net:.2f}, official={official:.2f})", data

    denom = seg_sum if seg_sum > 0 else official
    for seg in data.segments:
        seg.share_pct = round((seg.revenue_pkr_mn / denom) * 100.0, 2)
        if seg.segment_profit_pkr_mn is not None and seg.revenue_pkr_mn > 0:
            seg.profit_per_100_sales = round((seg.segment_profit_pkr_mn / seg.revenue_pkr_mn) * 100.0, 2)
        else:
            seg.profit_per_100_sales = None
        if seg.sub_products:
            sub_denom = sum(p.revenue_pkr_mn for p in seg.sub_products) or seg.revenue_pkr_mn
            for prod in seg.sub_products:
                prod.share_pct = round((prod.revenue_pkr_mn / sub_denom) * 100.0, 2)

    data.segments.sort(key=lambda s: s.revenue_pkr_mn, reverse=True)

    if diff_pct > tolerance_pct:
        return (
            False,
            f"Reconciliation failed: computed={computed_net:.2f} vs official={official:.2f} (diff={diff_pct:.2f}%)",
            data,
        )

    return True, f"Reconciled within {diff_pct:.2f}% (computed={computed_net:.2f}, official={official:.2f})", data


def print_summary(data: MoneyFlowRevenueBreakdown):
    log(f"    Basis: {data.statement_type} | {data.period_label} | level={data.breakdown_level} | type={data.breakdown_type}")
    log(
        f"    Official Net Rev: Rs {data.official_net_revenue_pkr_mn:,.2f} Mn | Elim: {data.inter_segment_eliminations_pkr_mn} | Deduct: {data.sales_deductions_pkr_mn}"
    )
    for s in data.segments:
        margin_str = f" | Profit/100: Rs {s.profit_per_100_sales}" if s.profit_per_100_sales is not None else ""
        log(f"      - {s.name}: Rs {s.revenue_pkr_mn:,.2f} Mn ({s.share_pct}%){margin_str}")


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
    verified_cnt = sum(1 for v in stocks.values() if v.get("reconciliation_status") == "verified")
    review_cnt = sum(1 for v in stocks.values() if v.get("reconciliation_status") == "review_required")
    failed_cnt = len(stocks) - verified_cnt - review_cnt

    wrapper = {
        "schema_version": "1.0",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "last_scope": last_scope,
        "summary": {
            "total_stocks": len(stocks),
            "verified": verified_cnt,
            "review_required": review_cnt,
            "failed_or_pending": failed_cnt,
        },
        "stocks": {k: stocks[k] for k in sorted(stocks.keys())},
    }
    db_path.write_text(json.dumps(wrapper, indent=2), encoding="utf-8")


def write_summary_csv(stocks: Dict[str, dict], csv_path: Path):
    fields = [
        "symbol",
        "status",
        "period_label",
        "statement_type",
        "breakdown_type",
        "official_net_revenue_pkr_mn",
        "segments_count",
        "segments_preview",
        "reconciliation_message",
        "pdf_url",
        "updated_at",
    ]
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for sym in sorted(stocks.keys()):
            entry = stocks[sym]
            data = entry.get("data") or {}
            segs = data.get("segments") or []
            meta = entry.get("psx_report_meta") or {}
            writer.writerow(
                {
                    "symbol": sym,
                    "status": entry.get("reconciliation_status", ""),
                    "period_label": data.get("period_label", ""),
                    "statement_type": data.get("statement_type", ""),
                    "breakdown_type": data.get("breakdown_type", ""),
                    "official_net_revenue_pkr_mn": data.get("official_net_revenue_pkr_mn", ""),
                    "segments_count": len(segs),
                    "segments_preview": "; ".join(f"{s['name']} ({s.get('share_pct')}%)" for s in segs[:4]),
                    "reconciliation_message": entry.get("reconciliation_message", ""),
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
    skip_vision: bool = False,
    basis: Literal["auto", "consolidated", "unconsolidated"] = "auto",
    psx_meta: Optional[dict] = None,
) -> dict:
    log(f"[{symbol}] Scanning PDF ...")
    page_indices, is_scanned = find_relevant_pages(pdf_path, basis=basis)

    if is_scanned:
        log(f"[{symbol}] Scanned/image-only PDF detected (no embedded text).")
        return {
            "reconciliation_status": "scanned_pdf",
            "reconciliation_message": "Scanned PDF",
            "psx_report_meta": psx_meta or {},
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "data": None,
        }

    if not page_indices:
        log(f"[{symbol}] No financial note pages matched.")
        return {
            "reconciliation_status": "no_notes_found",
            "reconciliation_message": "No financial notes matched",
            "psx_report_meta": psx_meta or {},
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "data": None,
        }

    log(f"[{symbol}] Candidate pages (1-indexed): {[p + 1 for p in page_indices]}")

    log(f"[{symbol}] Pass 1: Extracting via text ({model_name}) ...")
    extracted = extract_with_gemini(symbol, pdf_path, page_indices, False, model_name, fallback_model, basis)
    passed, msg, enriched = reconcile_and_enrich(extracted)
    log(f"[{symbol}] Pass 1 validation: {msg}")
    print_summary(enriched)

    if not passed and not skip_vision:
        log(f"[{symbol}] Pass 2: Retrying with Vision (JPEG 125 DPI) ...")
        try:
            v_extracted = extract_with_gemini(
                symbol, pdf_path, page_indices, True, model_name, fallback_model, basis, msg
            )
            v_passed, v_msg, v_enriched = reconcile_and_enrich(v_extracted)
            log(f"[{symbol}] Pass 2 validation: {v_msg}")
            print_summary(v_enriched)
            if v_passed or len(v_enriched.segments) > len(enriched.segments):
                passed, msg, enriched = v_passed, v_msg, v_enriched
        except Exception as e:
            log(f"[{symbol}] Pass 2 skipped due to API error ({e}). Keeping Pass 1 output.")

    status = "verified" if passed else "review_required"
    return {
        "reconciliation_status": status,
        "reconciliation_message": msg,
        "psx_report_meta": psx_meta or {},
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "data": enriched.model_dump(),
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
    if not force and prev_entry.get("reconciliation_status") == "verified" and prev_url == top_url:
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
    summary_csv = db_path.parent / "batch_summary.csv"
    stocks = load_master_db(db_path)

    psx = PSXDirectClient()
    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        scope_label = f"custom:{len(symbols)}"
    elif args.scope == "kmi30":
        log("Pulling KMI-30 symbols directly from https://dps.psx.com.pk/indices/KMI30 ...")
        symbols = psx.fetch_index_symbols("KMI30")
        scope_label = "kmi30"
    elif args.scope == "kse100":
        log("Pulling KSE-100 symbols directly from https://dps.psx.com.pk/indices/KSE100 ...")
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

    pdf_dir = Path(tempfile.mkdtemp(prefix="psx_direct_"))
    counts = {"verified": 0, "review_required": 0, "skipped": 0, "failed": 0}
    stop_event = threading.Event()
    completed = 0
    total = len(symbols)
    last_gemini_t = 0.0

    log(f"Starting parallel PSX pull: workers={args.workers}, dl-timeout={args.dl_timeout}s, max-mb={args.max_mb} MB\n")

    sym_iter = iter(symbols)
    in_flight: Dict[concurrent.futures.Future, str] = {}
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.workers)

    def submit_next():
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

        while in_flight:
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
                    log(f"[{completed}/{total}] {sym}: Already verified ({res.get('period')}). Skipped.")
                    counts["skipped"] += 1
                    continue

                if stage != "downloaded":
                    log(f"\n================ [{completed}/{total}] {sym} -> {stage.upper()} ================")
                    log(f"[{sym}] {res.get('message', '')}")
                    # Keep existing verified data intact if a refresh fails
                    if stocks.get(sym, {}).get("reconciliation_status") != "verified":
                        stocks[sym] = {
                            "reconciliation_status": stage,
                            "reconciliation_message": res.get("message", ""),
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
                        skip_vision=args.skip_vision,
                        basis=args.basis,
                        psx_meta=meta,
                    )
                    stocks[sym] = entry
                    status = entry["reconciliation_status"]
                    if status in ("verified", "review_required"):
                        counts[status] += 1
                    else:
                        counts["failed"] += 1
                except Exception as e:
                    log(f"[{sym}] Extraction error: {e}")
                    if stocks.get(sym, {}).get("reconciliation_status") != "verified":
                        stocks[sym] = {
                            "reconciliation_status": "extraction_error",
                            "reconciliation_message": str(e),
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
        log("\n[STOP] Interrupted — saving progress to single JSON...")
        stop_event.set()
    finally:
        stop_event.set()
        executor.shutdown(wait=False, cancel_futures=True)
        save_master_db(stocks, db_path, scope_label)
        write_summary_csv(stocks, summary_csv)
        shutil.rmtree(pdf_dir, ignore_errors=True)

    log("\n================ PSX RUN COMPLETE ================")
    log(
        f"Verified: {counts['verified']} | Review Required: {counts['review_required']} | "
        f"Skipped: {counts['skipped']} | Failed/Timed Out: {counts['failed']}"
    )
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
    summary_csv = db_path.parent / "batch_summary.csv"
    stocks = load_master_db(db_path)

    for i, pdf_file in enumerate(pdfs, start=1):
        sym = re.sub(r"(_annual|_report|-\d{4})$", "", pdf_file.stem, flags=re.I).upper()
        if not args.force and stocks.get(sym, {}).get("reconciliation_status") == "verified":
            log(f"[{i}/{len(pdfs)}] {sym}: Already verified in {db_path.name}. Skipped.")
            continue
        log(f"\n================ [{i}/{len(pdfs)}] {sym} ({pdf_file.name}) ================")
        try:
            entry = process_pdf(
                pdf_path=str(pdf_file),
                symbol=sym,
                model_name=args.model,
                fallback_model=args.fallback_model,
                skip_vision=args.skip_vision,
                basis=args.basis,
                psx_meta={"source": "local_folder", "file": pdf_file.name},
            )
            stocks[sym] = entry
        except Exception as e:
            log(f"[{sym}] Extraction error: {e}")
        save_master_db(stocks, db_path, "local_folder")
        write_summary_csv(stocks, summary_csv)
        if i < len(pdfs):
            time.sleep(args.delay)


def main():
    parser = argparse.ArgumentParser(description="Pull & extract PSX revenue breakdowns into one JSON file")
    parser.add_argument(
        "--scope",
        choices=["kmi30", "kse100", "all"],
        default="kse100",
        help="Which PSX universe to pull: kmi30, kse100, or all (default: kse100)",
    )
    parser.add_argument("--symbols", default=None, help="Optional comma-separated symbols (overrides --scope)")
    parser.add_argument("--folder", default=None, help="Optional local folder of PDFs to merge into the single JSON")
    parser.add_argument(
        "--out-json",
        default="output/psx_revenue_breakdowns.json",
        help="Single consolidated JSON output file (default: output/psx_revenue_breakdowns.json)",
    )
    parser.add_argument("--limit", type=int, default=None, help="Optional limit (e.g., --limit 10)")
    parser.add_argument("--workers", type=int, default=4, help="Parallel PDF download threads (default: 4)")
    parser.add_argument("--dl-timeout", type=int, default=300, help="Max seconds per PDF download (default: 300)")
    parser.add_argument("--max-mb", type=int, default=80, help="Skip PDFs larger than this MB cap (default: 80)")
    parser.add_argument("--delay", type=float, default=4.0, help="Seconds between Gemini calls (default: 4)")
    parser.add_argument("--model", default=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    parser.add_argument("--fallback-model", default=os.getenv("GEMINI_FALLBACK_MODEL", None))
    parser.add_argument("--basis", choices=["auto", "consolidated", "unconsolidated"], default="auto")
    parser.add_argument("--skip-vision", action="store_true", help="Skip Pass 2 Vision retry")
    parser.add_argument("--force", action="store_true", help="Re-run even if already verified for latest PSX report")
    args = parser.parse_args()

    if not os.getenv("GEMINI_API_KEY"):
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    if args.folder:
        run_local_folder_batch(args)
    else:
        run_direct_psx_batch(args)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
PSX Multi-Year Revenue Breakdown Extractor (Standalone JSON per Year)
- Usage:
    python extract_psx_revenue.py --year 2025 --limit 60
    python extract_psx_revenue.py --year 2026 --limit 60
- Saves to separate files per year:
    output/psx_revenue_breakdown_<YEAR>.json
    output/revenue_breakdown_<YEAR>_summary.csv
- Priority per year: Annual <YEAR> -> Latest Quarterly <YEAR> (unless --annual-only is set)
- Includes multi-key rotation, 429 daily quota circuit breaker, and 502 PDF download retries
"""

import argparse
import csv
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urljoin

import pymupdf
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

FIN_BASE = "https://financials.psx.com.pk"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
}

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

# Rate-limit & circuit-breaker state
GEMINI_LOCK = threading.Lock()
LAST_GEMINI_CALL = 0.0
MIN_SECONDS_BETWEEN_CALLS = 5.0
CONSECUTIVE_429 = 0
MAX_CONSECUTIVE_429 = 3
QUOTA_EXHAUSTED_EVENT = threading.Event()

REVENUE_KEYWORDS = [
    ("disaggregation of revenue", 10),
    ("revenue from contracts with customers", 9),
    ("segment information", 9),
    ("operating segments", 9),
    ("segment reporting", 9),
    ("segment wise", 8),
    ("revenue - net", 7),
    ("sales - net", 7),
    ("turnover - net", 7),
    ("gross sales", 6),
    ("local sales", 6),
    ("export sales", 6),
    ("geographical", 5),
    ("product wise", 6),
    ("revenue by", 6),
    ("mark-up / return / interest earned", 7),
    ("net premium revenue", 7),
    ("gross premium", 6),
    ("fee and commission income", 5),
]


class KeyRotator:
    def __init__(self, keys: List[str]):
        self.keys = keys
        self.idx = 0
        self.clients = [genai.Client(api_key=k) for k in keys]
        self.lock = threading.Lock()

    def current(self) -> Tuple[int, genai.Client]:
        with self.lock:
            return self.idx, self.clients[self.idx]

    def rotate(self, failed_idx: int) -> bool:
        with self.lock:
            if self.idx != failed_idx:
                return True
            if self.idx + 1 < len(self.clients):
                self.idx += 1
                print(f"  [KEY ROTATE] Switching to API key #{self.idx + 1}/{len(self.clients)}")
                return True
            return False


def fetch_all_psx_symbols() -> List[str]:
    symbols = set()
    try:
        resp = requests.get(f"{FIN_BASE}/", headers=HTTP_HEADERS, timeout=(10, 25))
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        sym_re = re.compile(r"^[A-Z0-9]{2,12}$")
        for opt in soup.select("#country option, select option"):
            val = (opt.get("value") or "").strip().upper()
            if sym_re.match(val):
                symbols.add(val)
    except Exception as e:
        print(f"[WARN] Could not fetch PSX symbol list: {e}")
    return sorted(symbols)


def fetch_year_pdf_meta(
    symbol: str,
    target_year: str,
    annual_only: bool = False,
    timeout: int = 25,
) -> Tuple[Optional[dict], str]:
    """Selects reports from financials.psx.com.pk/annQtrStmts.php whose period_ended matches target_year.

    Returns (meta_dict, status) where status is "ok", "no_report", or "lookup_error".
    """
    sym_u = symbol.upper().strip()
    headers = {
        **HTTP_HEADERS,
        "Referer": f"{FIN_BASE}/",
        "Origin": FIN_BASE,
        "X-Requested-With": "XMLHttpRequest",
    }
    year_re = re.compile(rf"\b{re.escape(target_year)}\b")
    rows = None
    last_err = None

    for attempt in range(1, 4):
        try:
            resp = requests.post(
                f"{FIN_BASE}/annQtrStmts.php",
                data={"name": "get_comp_data", "smbCode": sym_u},
                headers=headers,
                timeout=(10, timeout),
            )
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"http_{resp.status_code}"
                time.sleep(2 * attempt)
                continue
            if resp.status_code != 200 or not resp.text.strip():
                last_err = f"http_{resp.status_code}_empty"
                time.sleep(1.5 * attempt)
                continue
            parsed = resp.json()
            if not isinstance(parsed, list):
                last_err = "unexpected_json_shape"
                return None, last_err
            rows = parsed
            break
        except Exception as e:
            last_err = str(e)[:120]
            time.sleep(1.5 * attempt)

    if rows is None:
        return None, f"lookup_error:{last_err or 'unknown'}"

    candidates = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rep_html = str(row.get("Reports") or "")
        if not rep_html:
            continue
        soup = BeautifulSoup(rep_html, "html.parser")
        a = soup.find("a", href=True)
        if not a:
            continue
        href = a["href"].strip()
        if "DownloadPDF.php" not in href:
            continue

        link_text = a.get_text(" ", strip=True)
        period_str = str(row.get("period_ended") or "").strip()
        posting_date = str(row.get("posting_date") or "").strip()

        if not year_re.search(period_str):
            continue

        is_annual = "annual" in link_text.lower() or "annual" in href.lower()
        if annual_only and not is_annual:
            continue

        report_type = "Annual" if is_annual else "Quarterly"
        pdf_url = urljoin(f"{FIN_BASE}/", href)
        candidates.append((
            1 if is_annual else 0,
            period_str,
            posting_date,
            {
                "pdf_url": pdf_url,
                "report_type": report_type,
                "period": period_str,
                "posting_date": posting_date,
                "source": "financials.psx.com.pk",
            },
        ))

    if not candidates:
        return None, "no_report"

    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return candidates[0][3], "ok"


def download_pdf_with_retry(url: str, timeout: int = 360, max_mb: int = 60) -> bytes:
    """Downloads PDF using DPS mirror first, then financials.psx.com.pk fallback."""
    urls_to_try = [url]
    m_id = re.search(r"id=(\d+)", url)
    if m_id:
        dps_url = f"https://dps.psx.com.pk/download/document/{m_id.group(1)}.pdf"
        if dps_url not in urls_to_try:
            urls_to_try.insert(0, dps_url)

    last_err = None
    for try_url in urls_to_try:
        for attempt in range(1, 3):
            try:
                t0 = time.time()
                req_headers = {**HTTP_HEADERS, "Referer": f"{FIN_BASE}/", "Connection": "close"}
                with requests.get(try_url, headers=req_headers, timeout=(15, 35), stream=True) as r:
                    if r.status_code in (429, 502, 503, 504):
                        raise requests.HTTPError(f"{r.status_code} Server Error for url: {try_url}")
                    r.raise_for_status()
                    cl = r.headers.get("Content-Length")
                    if cl and cl.isdigit() and (int(cl) / (1024 * 1024)) > max_mb:
                        raise ValueError(f"PDF too large: {int(cl) // (1024 * 1024)} MB > {max_mb} MB")

                    chunks: List[bytes] = []
                    total_bytes = 0
                    first = True
                    for chunk in r.iter_content(chunk_size=131072):
                        if not chunk:
                            continue
                        if first:
                            first = False
                            if not chunk.lstrip().startswith(b"%PDF"):
                                raise ValueError(f"Non-PDF response from {try_url}")
                        chunks.append(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > max_mb * 1024 * 1024:
                            raise ValueError(f"PDF exceeded {max_mb} MB limit")
                        if (time.time() - t0) > timeout:
                            raise TimeoutError(f"Download exceeded {timeout}s timeout")
                    if chunks:
                        return b"".join(chunks)
                    raise ValueError(f"Empty PDF response from {try_url}")
            except Exception as e:
                last_err = e
                if attempt < 2:
                    time.sleep(2 * attempt)
    raise last_err


def extract_revenue_pages(pdf_bytes: bytes, max_pages: int = 12) -> Tuple[str, List[int], str]:
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_text_len = 0
    scored_pages: List[Tuple[int, int, str]] = []

    for idx in range(len(doc)):
        txt = doc[idx].get_text("text") or ""
        total_text_len += len(txt.strip())
        low = txt.lower()
        score = 0
        for kw, weight in REVENUE_KEYWORDS:
            if kw in low:
                score += weight
        if score > 0 and len(re.findall(r"\b\d{1,3}(?:,\d{3})+\b", txt)) >= 4:
            score += 4
        if score >= 8:
            scored_pages.append((score, idx + 1, txt))

    doc.close()

    if total_text_len < 500:
        return "", [], "scanned_pdf"

    if not scored_pages:
        return "", [], "no_revenue_notes_found"

    top = sorted(scored_pages, key=lambda x: (-x[0], x[1]))[:max_pages]
    top.sort(key=lambda x: x[1])

    page_nums = [p[1] for p in top]
    combined = "\n\n".join(f"--- PAGE {p[1]} ---\n{p[2]}" for p in top)
    return combined[:55000], page_nums, "ok"


EXTRACTION_PROMPT = """You are a senior Pakistan Stock Exchange (PSX) financial analyst.
Extract the **{year} Revenue Breakdown** for **{symbol}** from the provided financial report excerpt.

STRICT RULES:
1. Extract ONLY the **{year}** period figures (do NOT extract prior-year comparative column numbers).
2. Extract exact **as_of_date** (YYYY-MM-DD, in {year}), **period_label** (e.g., "FY{year}", "9M-{year}", "H1-{year}", "Q1-{year}"), and **currency_unit** (e.g., "PKR in thousands", "PKR in millions", "PKR").
3. Break down revenue into three clean arrays (leave empty `[]` if not disclosed):
   - `by_segment`: Operating / business segments.
   - `by_product`: Product or service lines.
   - `by_geography`: Geographic split (Local vs Export / regions).
4. For each item, extract:
   - `name`: Exact segment / product / region name.
   - `revenue`: Numeric value in the report's `currency_unit` (net revenue preferred).
   - `pct_of_total`: Percentage of total revenue (0-100, rounded to 2 decimals, or `null`).
5. Do NOT invent numbers. Only extract what is explicitly printed in the {year} column.

Return ONLY valid JSON matching this exact schema:
{{
  "symbol": "{symbol}",
  "company_name": "Full Legal Company Name",
  "as_of_date": "{year}-06-30",
  "period_label": "FY{year}",
  "currency_unit": "PKR in thousands",
  "total_revenue": 125000000,
  "by_segment": [
    {{ "name": "Cement", "revenue": 90000000, "pct_of_total": 72.0 }}
  ],
  "by_product": [
    {{ "name": "Grey Cement", "revenue": 85000000, "pct_of_total": 68.0 }}
  ],
  "by_geography": [
    {{ "name": "Local", "revenue": 100000000, "pct_of_total": 80.0 }},
    {{ "name": "Export", "revenue": 25000000, "pct_of_total": 20.0 }}
  ],
  "extraction_notes": "Brief note on which note numbers were used"
}}

FINANCIAL REPORT EXCERPT:
{excerpt}
"""


def parse_json_safe(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    return json.loads(txt)


def call_gemini_extract(rotator: KeyRotator, symbol: str, year: str, excerpt: str) -> dict:
    global LAST_GEMINI_CALL, CONSECUTIVE_429
    prompt = EXTRACTION_PROMPT.format(symbol=symbol, year=year, excerpt=excerpt)
    last_err = None

    for attempt in range(1, 4):
        if QUOTA_EXHAUSTED_EVENT.is_set():
            raise RuntimeError("DAILY_QUOTA_CIRCUIT_OPEN")

        with GEMINI_LOCK:
            wait = MIN_SECONDS_BETWEEN_CALLS - (time.time() - LAST_GEMINI_CALL)
            if wait > 0:
                time.sleep(wait)
            LAST_GEMINI_CALL = time.time()

        key_idx, client = rotator.current()
        try:
            resp = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            with GEMINI_LOCK:
                CONSECUTIVE_429 = 0
            return parse_json_safe(resp.text)
        except Exception as e:
            last_err = e
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                if rotator.rotate(key_idx):
                    continue
                if attempt < 3:
                    backoff = 12 * attempt
                    print(f"  [RETRY {attempt}/3] {symbol} 429 rate-limit, sleeping {backoff}s...")
                    time.sleep(backoff)
                    continue
                with GEMINI_LOCK:
                    CONSECUTIVE_429 += 1
                    if CONSECUTIVE_429 >= MAX_CONSECUTIVE_429:
                        QUOTA_EXHAUSTED_EVENT.set()
                        print("\n[CIRCUIT BREAKER] Daily Gemini quota exhausted. Stopping early to save progress.")
                raise
            if any(code in msg for code in ("503", "UNAVAILABLE", "DEADLINE_EXCEEDED")):
                time.sleep(10 * attempt)
                continue
            raise

    raise last_err


def process_symbol(symbol: str, year: str, annual_only: bool, rotator: KeyRotator) -> Tuple[str, Optional[dict]]:
    if QUOTA_EXHAUSTED_EVENT.is_set():
        return symbol, None

    now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    meta, lookup_status = fetch_year_pdf_meta(symbol, target_year=year, annual_only=annual_only)
    if lookup_status != "ok" or not meta or not meta.get("pdf_url"):
        if lookup_status.startswith("lookup_error"):
            return symbol, {
                "status": "lookup_error",
                "message": f"Failed to query financials.psx.com.pk ({lookup_status})",
                "psx_report_meta": {"pdf_url": ""},
                "updated_at": now_iso,
                "data": None,
            }
        return symbol, {
            "status": f"no_{year}_pdf_found",
            "message": f"No {year} report posted on financials.psx.com.pk yet",
            "psx_report_meta": {"pdf_url": ""},
            "updated_at": now_iso,
            "data": None,
        }

    try:
        pdf_bytes = download_pdf_with_retry(meta["pdf_url"])
        if not pdf_bytes.lstrip().startswith(b"%PDF"):
            return symbol, {
                "status": "invalid_pdf",
                "message": "Downloaded file is not a valid PDF",
                "psx_report_meta": meta,
                "updated_at": now_iso,
                "data": None,
            }

        excerpt, pages, status_flag = extract_revenue_pages(pdf_bytes)
        if status_flag != "ok":
            return symbol, {
                "status": status_flag,
                "message": f"Skipped: {status_flag}",
                "psx_report_meta": meta,
                "updated_at": now_iso,
                "data": None,
            }

        extracted = call_gemini_extract(rotator, symbol, year, excerpt)
        extracted["source_pages"] = pages
        extracted["report_type"] = meta.get("report_type", "")

        return symbol, {
            "status": "completed",
            "message": "OK",
            "psx_report_meta": meta,
            "updated_at": now_iso,
            "data": extracted,
        }
    except Exception as e:
        if "DAILY_QUOTA_CIRCUIT_OPEN" in str(e):
            return symbol, None
        return symbol, {
            "status": "extraction_error",
            "message": str(e)[:200],
            "psx_report_meta": meta,
            "updated_at": now_iso,
            "data": None,
        }


def save_outputs(db: dict, year: str, out_json: Path, out_csv: Path):
    out_json.parent.mkdir(parents=True, exist_ok=True)
    stocks = db.get("stocks", {})
    completed = sum(1 for v in stocks.values() if v.get("status") == "completed")
    db["updated_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    db["summary"] = {
        "target_year": year,
        "total_stocks": len(stocks),
        "completed": completed,
        "failed_or_pending": len(stocks) - completed,
    }
    tmp_json = out_json.with_suffix(out_json.suffix + ".tmp")
    tmp_json.write_text(json.dumps(db, indent=2), encoding="utf-8")
    os.replace(tmp_json, out_json)

    fields = [
        "symbol", "status", "report_type", "as_of_date", "period_label",
        "currency_unit", "total_revenue", "segments_count", "products_count",
        "geographies_count", "pdf_url", "updated_at",
    ]
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for sym in sorted(stocks.keys()):
            entry = stocks[sym]
            d = entry.get("data") or {}
            meta = entry.get("psx_report_meta") or {}
            w.writerow({
                "symbol": sym,
                "status": entry.get("status", ""),
                "report_type": meta.get("report_type", ""),
                "as_of_date": d.get("as_of_date", ""),
                "period_label": d.get("period_label", ""),
                "currency_unit": d.get("currency_unit", ""),
                "total_revenue": d.get("total_revenue", ""),
                "segments_count": len(d.get("by_segment") or []),
                "products_count": len(d.get("by_product") or []),
                "geographies_count": len(d.get("by_geography") or []),
                "pdf_url": meta.get("pdf_url", ""),
                "updated_at": entry.get("updated_at", ""),
            })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--year", type=str, required=True, help="Target year (e.g., 2025 or 2026)")
    parser.add_argument("--symbols", type=str, default="", help="Comma-separated PSX symbols")
    parser.add_argument("--limit", type=int, default=60, help="Max pending stocks to process in this run")
    parser.add_argument("--workers", type=int, default=2, help="Parallel worker threads")
    parser.add_argument("--annual-only", action="store_true", help="Only extract Annual PDFs for that year")
    parser.add_argument("--force", action="store_true", help="Re-process already completed symbols")
    args = parser.parse_args()

    year = args.year.strip()
    out_json = Path(f"output/psx_revenue_breakdown_{year}.json")
    out_csv = Path(f"output/revenue_breakdown_{year}_summary.csv")

    raw_keys = os.environ.get("GEMINI_API_KEYS") or os.environ.get("GEMINI_API_KEY") or ""
    keys = [k.strip() for k in re.split(r"[,;\n]+", raw_keys) if k.strip()]
    if not keys:
        raise RuntimeError("GEMINI_API_KEY or GEMINI_API_KEYS environment variable is required.")

    rotator = KeyRotator(keys)
    all_syms = fetch_all_psx_symbols()

    if out_json.exists():
        db = json.loads(out_json.read_text(encoding="utf-8"))
    else:
        db = {"schema_version": "1.0", "target_year": year, "updated_at": "", "summary": {}, "stocks": {}}

    stocks = db.setdefault("stocks", {})
    skip_statuses = ("completed", "scanned_pdf", "no_revenue_notes_found")

    if args.symbols.strip():
        target_symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    else:
        if args.force:
            target_symbols = all_syms[: args.limit]
        else:
            target_symbols = [
                s for s in all_syms
                if stocks.get(s, {}).get("status") not in skip_statuses
            ][: args.limit]

    print(f"Processing up to {len(target_symbols)} symbols for {year} -> {out_json} (annual_only={args.annual_only})...")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(process_symbol, sym, year, args.annual_only, rotator): sym
            for sym in target_symbols
        }
        done_count = 0
        for fut in as_completed(futures):
            sym, result = fut.result()
            if result is None:
                continue
            stocks[sym] = result
            done_count += 1
            d = result.get("data") or {}
            seg = len(d.get("by_segment") or [])
            prod = len(d.get("by_product") or [])
            geo = len(d.get("by_geography") or [])
            period = d.get("period_label", "")
            extra = f" | {result['message']}" if result["status"] == "extraction_error" else ""
            print(f"[{done_count}/{len(target_symbols)}] {sym}: {result['status']} ({period} seg={seg}, prod={prod}, geo={geo}){extra}")
            if done_count % 5 == 0:
                save_outputs(db, year, out_json, out_csv)

    save_outputs(db, year, out_json, out_csv)
    print(f"\nDone! Saved -> {out_json} & {out_csv}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
PSX Long-Term & Short-Term Investments Extractor (v1.3)
- Supports single GEMINI_API_KEY or comma-separated GEMINI_API_KEYS rotation
- Circuit breaker: stops immediately when daily 429 quota is exhausted (no wasted Actions minutes)
- Retries transient 502/503/504 errors from financials.psx.com.pk
- Auto-fixes common PSX investee spelling variants & upgrades misclassified listed equities
- Resumable: skips completed, scanned_pdf, no_annual_pdf_found, and no_investment_notes_found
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
from typing import Dict, List, Optional, Tuple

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

OUTPUT_JSON = Path("output/psx_investments_portfolio.json")
OUTPUT_CSV = Path("output/investments_summary.csv")
CORP_GRAPH_JSON = Path("output/psx_corporate_graph.json")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

# Rate-limit & circuit-breaker state
GEMINI_LOCK = threading.Lock()
LAST_GEMINI_CALL = 0.0
MIN_SECONDS_BETWEEN_CALLS = 5.0
CONSECUTIVE_429 = 0
MAX_CONSECUTIVE_429 = 3
QUOTA_EXHAUSTED_EVENT = threading.Event()

INVESTMENT_KEYWORDS = [
    ("long term investments", 8),
    ("long-term investments", 8),
    ("short term investments", 8),
    ("short-term investments", 8),
    ("investments in listed", 6),
    ("investments in quoted", 6),
    ("quoted shares", 6),
    ("unquoted shares", 5),
    ("number of shares", 5),
    ("no. of shares", 5),
    ("fair value through profit or loss", 5),
    ("fair value through other comprehensive", 5),
    ("fvtpl", 4),
    ("fvoci", 4),
    ("market value", 4),
    ("carrying value", 4),
    ("mutual funds", 4),
    ("market treasury bills", 4),
    ("pakistan investment bonds", 4),
    ("term finance certificates", 3),
    ("sukuk", 3),
    ("investment in associates", 5),
    ("investment in subsidiaries", 5),
]

LEGAL_SUFFIXES = {
    "limited", "ltd", "private", "pvt", "company", "co", "the", "and", "of",
    "for", "in", "pakistan", "pak", "corp", "corporation", "inc", "llc",
}

PRIVATE_OR_FOREIGN_RE = re.compile(
    r"(?:\(\s*(?:private\vert{}pvt\.?)\s*\)|\bpvt\.?\s+ltd|\bprivate\s+limited\b|"
    r"\bllc\b|\bfze\b|\bfzco\b|\bdmcc\b|\bb\.v\.?\b|\bgmbh\b|\bpte\.?\b|\binc\.?\b|"
    r"\bco\.,\s*ltd\b)",
    re.IGNORECASE,
)

# Common OCR/report spelling variants for PSX-listed investees
EXACT_NAME_OVERRIDES: Dict[str, Optional[str]] = {
    "indus motors": "INDU",
    "indus motor": "INDU",
    "engro fertilizer": "EFERT",
    "engro fertilizers": "EFERT",
    "engro holding": "ENGROH",
    "engro holdings": "ENGROH",
    "dawood hercules": "ENGROH",
    "abot laboratories": "ABOT",
    "abbott laboratories": "ABOT",
    "hinoon laboratories": "HINOON",
    "highnoon laboratories": "HINOON",
    "servis industries": "SRVI",
    "service industries": "SRVI",
    "mcb investment management": "MCBIM",
    "lse capital": "LSECL",
    "lse ventures": "LSEVL",
    "lse financial services": "LSEFSL",
    "mari energies": "MARI",
    "mari petroleum": "MARI",
    "haleon": "HALEON",
    "glaxosmithkline": "GLAXO",
    "fatima fertilizer": "FATIMA",
    "fauji fertilizer": "FFC",
    "fauji fertilizer bin qasim": "FFC",
    "sui northern gas pipelines": "SNGP",
    "sui southern gas": "SSGC",
    "national refinery": "NRL",
    "attock refinery": "ATRL",
    "pakistan refinery": "PRL",
    "pakistan petroleum": "PPL",
    "oil gas development": "OGDC",
    "pakistan state oil": "PSO",
    "attock petroleum": "APL",
    "lucky cement": "LUCK",
    "d g khan cement": "DGKC",
    "dg khan cement": "DGKC",
    "maple leaf cement factory": "MLCF",
    "cherat cement": "CHCC",
    "fauji cement": "FCCL",
    "bestway cement": "BWCL",
    "cherat packaging": "CPPL",
    "century paper board mills": "CEPB",
    "ferozsons laboratories": "FEROZ",
    "tariq glass industries": "TGL",
    "wafi energy": "WAFI",
    "international industries": "INIL",
    "international steels": "ISL",
    "systems": "SYS",
    "nishat mills": "NML",
    "lalpir power": "LPL",
    "pakgen power": "PKGP",
    "hub power": "HUBC",
    "mcb bank": "MCB",
    "united bank": "UBL",
    "habib bank": "HBL",
    "meezan bank": "MEBL",
    "allied bank": "ABL",
    "national bank": "NBP",
    "bank alfalah": "BAFL",
    "bank al habib": "BAHL",
    "askari bank": "AKBL",
    "adamjee insurance": "AICL",
    "efu general insurance": "EFUG",
    "efu life assurance": "EFUL",
    "jubilee life insurance": "JLICL",
    "jubilee general insurance": "JGICL",
    "atlas honda": "ATLH",
    "atlas battery": "ATBA",
    "honda atlas cars": "HCAR",
    "shahmurad sugar mills": "SHSML",
    "premier sugar mills distillery": "PMRS",
    "javedan": "JVDC",
    "arif habib": "AHL",
    "arif habib corporation": "AHCL",
    "pakistan stock exchange": "PSX",
}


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
        """Rotates to the next API key if available. Returns False if all keys exhausted."""
        with self.lock:
            if self.idx != failed_idx:
                return True  # Another thread already rotated
            if self.idx + 1 < len(self.clients):
                self.idx += 1
                print(f"  [KEY ROTATE] Switching to API key #{self.idx + 1}/{len(self.clients)}")
                return True
            return False


def core_tokens(name: str) -> set:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return {w for w in words if len(w) >= 2 and w not in LEGAL_SUFFIXES}


def normalized_key(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return " ".join(w for w in words if w not in LEGAL_SUFFIXES)


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def fetch_official_psx_directory() -> Dict[str, List[str]]:
    directory: Dict[str, List[str]] = {}

    def add_alias(sym: str, label: str):
        sym = sym.upper().strip()
        label = label.strip()
        if not sym or not label:
            return
        lst = directory.setdefault(sym, [])
        if label not in lst:
            lst.append(label)

    if CORP_GRAPH_JSON.exists():
        try:
            cg = json.loads(CORP_GRAPH_JSON.read_text(encoding="utf-8"))
            for sym, entry in (cg.get("stocks") or {}).items():
                d = entry.get("data")
                if isinstance(d, dict) and d.get("company_name"):
                    add_alias(sym, d["company_name"])
        except Exception:
            pass

    try:
        resp = requests.get(f"{FIN_BASE}/", headers=HTTP_HEADERS, timeout=(10, 25))
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        sym_re = re.compile(r"^[A-Z0-9]{2,12}$")
        for opt in soup.select("#country option, select option"):
            val = (opt.get("value") or "").strip().upper()
            label = opt.get_text(" ", strip=True)
            if sym_re.match(val) and label and label.upper() != val:
                clean_label = re.sub(rf"\s*\({re.escape(val)}\)\s*$", "", label, flags=re.I)
                clean_label = re.sub(rf"^{re.escape(val)}\s*[-–—:]\s*", "", clean_label, flags=re.I).strip()
                if clean_label:
                    add_alias(val, clean_label)
    except Exception as e:
        print(f"[WARN] Could not fetch PSX directory: {e}")

    return directory


def validate_psx_symbol(
    name: str,
    raw_symbol: Optional[str],
    official_dir: Dict[str, List[str]],
    dir_tokens: Dict[str, List[set]],
) -> Optional[str]:
    clean_name = (name or "").strip()
    if not clean_name or PRIVATE_OR_FOREIGN_RE.search(clean_name):
        return None

    norm = normalized_key(clean_name)
    if norm in EXACT_NAME_OVERRIDES:
        return EXACT_NAME_OVERRIDES[norm]

    if clean_name.isupper() and clean_name in official_dir:
        return clean_name

    sym = (raw_symbol or "").strip().upper() or None
    name_toks = core_tokens(clean_name)

    if sym and sym in dir_tokens:
        if any(jaccard(name_toks, off_toks) >= 0.60 for off_toks in dir_tokens[sym]):
            return sym

    if name_toks:
        best_sym, best_score = None, 0.0
        for cand_sym, toks_list in dir_tokens.items():
            for off_toks in toks_list:
                score = jaccard(name_toks, off_toks)
                if score >= 0.72 and score > best_score:
                    best_score, best_sym = score, cand_sym
        if best_sym:
            return best_sym

    return None


def get_cached_pdf_metas() -> Dict[str, dict]:
    metas: Dict[str, dict] = {}
    if CORP_GRAPH_JSON.exists():
        try:
            cg = json.loads(CORP_GRAPH_JSON.read_text(encoding="utf-8"))
            for sym, entry in (cg.get("stocks") or {}).items():
                meta = entry.get("psx_report_meta")
                if isinstance(meta, dict) and meta.get("pdf_url"):
                    metas[sym.upper()] = meta
        except Exception:
            pass
    return metas


def download_pdf_with_retry(url: str) -> bytes:
    last_err = None
    for attempt in range(1, 4):
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=(15, 60))
            if r.status_code in (502, 503, 504):
                raise requests.HTTPError(f"{r.status_code} Server Error for url: {url}")
            r.raise_for_status()
            return r.content
        except Exception as e:
            last_err = e
            if attempt < 3:
                time.sleep(3 * attempt)
    raise last_err


def fetch_latest_annual_pdf_meta(symbol: str) -> Optional[dict]:
    try:
        page = requests.get(
            f"{FIN_BASE}/?symbol={symbol}", headers=HTTP_HEADERS, timeout=(10, 20)
        )
        soup = BeautifulSoup(page.text, "html.parser")
        for row in soup.select("table tr"):
            text = row.get_text(" ", strip=True)
            if "Annual" in text:
                a = row.select_one("a[href*='DownloadPDF.php']")
                if a and a.get("href"):
                    href = a["href"]
                    pdf_url = href if href.startswith("http") else f"{FIN_BASE}/{href.lstrip('/')}"
                    cols = [c.get_text(" ", strip=True) for c in row.select("td")]
                    return {
                        "pdf_url": pdf_url,
                        "period": cols[1] if len(cols) > 1 else "",
                        "posting_date": cols[2] if len(cols) > 2 else "",
                        "source": "financials.psx.com.pk",
                    }
    except Exception:
        pass
    return None


def extract_investment_pages(pdf_bytes: bytes, max_pages: int = 12) -> Tuple[str, List[int], str]:
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_text_len = 0
    scored_pages: List[Tuple[int, int, str]] = []

    for idx in range(len(doc)):
        txt = doc[idx].get_text("text") or ""
        total_text_len += len(txt.strip())
        low = txt.lower()
        score = 0
        for kw, weight in INVESTMENT_KEYWORDS:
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
        return "", [], "no_investment_notes_found"

    top = sorted(scored_pages, key=lambda x: (-x[0], x[1]))[:max_pages]
    top.sort(key=lambda x: x[1])

    page_nums = [p[1] for p in top]
    combined = "\n\n".join(f"--- PAGE {p[1]} ---\n{p[2]}" for p in top)
    return combined[:55000], page_nums, "ok"


EXTRACTION_PROMPT = """You are a senior Pakistan Stock Exchange (PSX) financial analyst.
Extract ALL **Long-Term Investments** and **Short-Term Investments** disclosed in the provided Annual Report pages for **{symbol}**.

STRICT RULES:
1. Extract exact **as_of_date** (YYYY-MM-DD, e.g., "2025-06-30" or "2025-12-31") and **period_label** (e.g., "FY2025").
2. Identify the **currency_unit** shown at the top of the investment tables (e.g., "PKR in thousands", "PKR in millions", or "PKR").
3. For each holding in `long_term_investments` and `short_term_investments`, extract:
   - `investee_name`: Exact company, mutual fund, or security name (e.g., "United Bank Limited", "Meezan Cash Fund", "Market Treasury Bills").
   - `psx_symbol`: Official PSX ticker ONLY if it is a PSX-listed company (e.g., "UBL", "LUCK", "EFERT"); otherwise `null`.
   - `category`: One of `listed_equity`, `unlisted_equity`, `mutual_fund`, `govt_securities`, `sukuk_tfc`, `term_deposit`, `other`.
   - `classification`: Accounting classification if stated (e.g., `subsidiary`, `associate`, `FVTPL`, `FVOCI`, `amortized_cost`, or `null`).
   - `shares_or_units`: Exact number of shares or units as an integer (e.g., `1200000`). If not disclosed, `null`.
   - `cost_value`: Cost value in the report's `currency_unit` (number or `null`).
   - `carrying_or_market_value`: Carrying value / Fair value / Market value in the report's `currency_unit` (number or `null`).
   - `ownership_pct`: Percentage holding if disclosed (e.g., `9.61`), else `null`.
4. Do NOT invent holdings. Only extract what is explicitly printed in the text.
5. If a section has no holdings, return an empty array `[]`.

Return ONLY valid JSON matching this exact structure:
{{
  "symbol": "{symbol}",
  "company_name": "Full Legal Company Name",
  "as_of_date": "YYYY-MM-DD",
  "period_label": "FY2025",
  "currency_unit": "PKR in thousands",
  "long_term_investments": [
    {{
      "investee_name": "United Bank Limited",
      "psx_symbol": "UBL",
      "category": "listed_equity",
      "classification": "associate",
      "shares_or_units": 1200000,
      "cost_value": 150000,
      "carrying_or_market_value": 320000,
      "ownership_pct": 9.61
    }}
  ],
  "short_term_investments": [],
  "total_long_term_value": 320000,
  "total_short_term_value": 0,
  "extraction_notes": "Brief note on which note numbers were used"
}}

ANNUAL REPORT EXCERPT:
{excerpt}
"""


def parse_json_safe(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    return json.loads(txt)


def call_gemini_extract(rotator: KeyRotator, symbol: str, excerpt: str) -> dict:
    global LAST_GEMINI_CALL, CONSECUTIVE_429
    prompt = EXTRACTION_PROMPT.format(symbol=symbol, excerpt=excerpt)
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
                # Try rotating to another key first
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


def process_symbol(
    symbol: str,
    meta: Optional[dict],
    rotator: KeyRotator,
    official_dir: Dict[str, List[str]],
    dir_tokens: Dict[str, List[set]],
) -> Tuple[str, Optional[dict]]:
    if QUOTA_EXHAUSTED_EVENT.is_set():
        return symbol, None  # Do not overwrite existing entry

    now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    if not meta or not meta.get("pdf_url"):
        meta = fetch_latest_annual_pdf_meta(symbol)
    if not meta or not meta.get("pdf_url"):
        return symbol, {
            "status": "no_annual_pdf_found",
            "message": "No Annual Report PDF URL found",
            "psx_report_meta": {"pdf_url": ""},
            "updated_at": now_iso,
            "data": None,
        }

    try:
        pdf_bytes = download_pdf_with_retry(meta["pdf_url"])
        if not pdf_bytes.startswith(b"%PDF"):
            return symbol, {
                "status": "invalid_pdf",
                "message": "Downloaded file is not a valid PDF",
                "psx_report_meta": meta,
                "updated_at": now_iso,
                "data": None,
            }

        excerpt, pages, status_flag = extract_investment_pages(pdf_bytes)
        if status_flag != "ok":
            return symbol, {
                "status": status_flag,
                "message": f"Skipped: {status_flag}",
                "psx_report_meta": meta,
                "updated_at": now_iso,
                "data": None,
            }

        extracted = call_gemini_extract(rotator, symbol, excerpt)
        extracted["source_pages"] = pages

        for key in ("long_term_investments", "short_term_investments"):
            cleaned = []
            for item in extracted.get(key) or []:
                inv_name = (item.get("investee_name") or "").strip()
                if not inv_name:
                    continue
                item["investee_name"] = inv_name
                cat = item.get("category")
                if cat in ("listed_equity", "unlisted_equity"):
                    sym_match = validate_psx_symbol(
                        inv_name, item.get("psx_symbol"), official_dir, dir_tokens
                    )
                    item["psx_symbol"] = sym_match
                    if sym_match and cat == "unlisted_equity":
                        item["category"] = "listed_equity"
                else:
                    item["psx_symbol"] = None
                cleaned.append(item)
            extracted[key] = cleaned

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


def save_outputs(db: dict):
    OUTPUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    stocks = db.get("stocks", {})
    completed = sum(1 for v in stocks.values() if v.get("status") == "completed")
    db["updated_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    db["summary"] = {
        "total_stocks": len(stocks),
        "completed": completed,
        "failed_or_pending": len(stocks) - completed,
    }
    OUTPUT_JSON.write_text(json.dumps(db, indent=2), encoding="utf-8")

    fields = [
        "symbol", "status", "as_of_date", "period_label", "currency_unit",
        "long_term_count", "short_term_count",
        "total_long_term_value", "total_short_term_value", "pdf_url", "updated_at",
    ]
    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for sym in sorted(stocks.keys()):
            entry = stocks[sym]
            d = entry.get("data") or {}
            meta = entry.get("psx_report_meta") or {}
            w.writerow({
                "symbol": sym,
                "status": entry.get("status", ""),
                "as_of_date": d.get("as_of_date", ""),
                "period_label": d.get("period_label", ""),
                "currency_unit": d.get("currency_unit", ""),
                "long_term_count": len(d.get("long_term_investments") or []),
                "short_term_count": len(d.get("short_term_investments") or []),
                "total_long_term_value": d.get("total_long_term_value", ""),
                "total_short_term_value": d.get("total_short_term_value", ""),
                "pdf_url": meta.get("pdf_url", ""),
                "updated_at": entry.get("updated_at", ""),
            })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols", type=str, default="", help="Comma-separated PSX symbols")
    parser.add_argument("--limit", type=int, default=60, help="Max pending stocks to process in this run")
    parser.add_argument("--workers", type=int, default=2, help="Parallel worker threads")
    parser.add_argument("--force", action="store_true", help="Re-process already completed symbols")
    args = parser.parse_args()

    raw_keys = os.environ.get("GEMINI_API_KEYS") or os.environ.get("GEMINI_API_KEY") or ""
    keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
    if not keys:
        raise RuntimeError("GEMINI_API_KEY or GEMINI_API_KEYS environment variable is required.")

    rotator = KeyRotator(keys)
    official_dir = fetch_official_psx_directory()
    dir_tokens = {
        sym: [core_tokens(alias) for alias in aliases]
        for sym, aliases in official_dir.items()
    }
    cached_metas = get_cached_pdf_metas()

    if OUTPUT_JSON.exists():
        db = json.loads(OUTPUT_JSON.read_text(encoding="utf-8"))
    else:
        db = {"schema_version": "1.0", "updated_at": "", "summary": {}, "stocks": {}}

    stocks = db.setdefault("stocks", {})

    # Re-validate PSX symbols on already completed records (zero API calls)
    for entry in stocks.values():
        d = entry.get("data")
        if entry.get("status") == "completed" and isinstance(d, dict):
            for key in ("long_term_investments", "short_term_investments"):
                for item in d.get(key) or []:
                    cat = item.get("category")
                    if cat in ("listed_equity", "unlisted_equity"):
                        sym_match = validate_psx_symbol(
                            item.get("investee_name", ""),
                            item.get("psx_symbol"),
                            official_dir,
                            dir_tokens,
                        )
                        item["psx_symbol"] = sym_match
                        if sym_match and cat == "unlisted_equity":
                            item["category"] = "listed_equity"

    skip_statuses = ("completed", "scanned_pdf", "no_annual_pdf_found", "no_investment_notes_found")
    if args.symbols.strip():
        target_symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    else:
        all_syms = sorted(set(official_dir.keys()) | set(cached_metas.keys()))
        if args.force:
            target_symbols = all_syms[: args.limit]
        else:
            target_symbols = [
                s for s in all_syms
                if stocks.get(s, {}).get("status") not in skip_statuses
            ][: args.limit]

    print(f"Processing up to {len(target_symbols)} symbols (keys={len(keys)}, workers={args.workers}, model={GEMINI_MODEL})...")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(process_symbol, sym, cached_metas.get(sym), rotator, official_dir, dir_tokens): sym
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
            lt = len(d.get("long_term_investments") or [])
            st = len(d.get("short_term_investments") or [])
            extra = f" | {result['message']}" if result["status"] == "extraction_error" else ""
            print(f"[{done_count}/{len(target_symbols)}] {sym}: {result['status']} (LT={lt}, ST={st}){extra}")
            if done_count % 5 == 0:
                save_outputs(db)

    save_outputs(db)
    print(f"\nDone! Saved -> {OUTPUT_JSON} & {OUTPUT_CSV}")


if __name__ == "__main__":
    main()

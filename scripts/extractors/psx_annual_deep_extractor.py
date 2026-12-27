#!/usr/bin/env python3
"""
PSX Master Annual Report Deep Intelligence Extractor (v1.0)
Single-pass Gemini extractor that mines 10 institutional-grade disclosures from
official PSX Annual Report PDFs (Companies Act 2017 Fourth Schedule + IFRS):
  1. Shariah Compliance & Dividend Purification Breakdown (4 KMI-30 ratios)
  2. Pattern of Shareholding (Form 34 institutional & >=5% named owners)
  3. Installed Capacity vs. Actual Production & Plant Utilization %
  4. Debt Profile (Floating KIBOR vs. Subsidized TERF/LTFF & Maturity Buckets)
  5. Auditor Opinion, Big-4 Flag, Going-Concern & Key Audit Matters (KAMs)
  6. Contingencies, Tax/GIDC Litigations & Approved CapEx Commitments
  7. Related-Party Transactions & Inter-Company Loans/Guarantees
  8. Energy Mix (Captive Solar/Wind MW) & Imported Raw Material Cost Structure
  9. Directors' Report Management Outlook, Tone & Expansion Catalysts
 10. Sector-Specific Institutional KPIs (Banks CAR/ADR/NPL, E&P 2P Reserves, Power PPA)

Features:
  - Multi-key GEMINI_API_KEYS / GEMINI_API_KEY rotation + 429 circuit breaker
  - Smart PyMuPDF page-scoring per module (sends only the highest-signal pages)
  - Atomic JSON writes to output/psx_annual_deep_intelligence.json (resumable)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

OUTPUT_JSON = Path("output/psx_annual_deep_intelligence.json")
FUNDAMENTALS_JSON = Path("PSX_All_Fundamentals.json")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

GEMINI_LOCK = threading.Lock()
LAST_GEMINI_CALL = 0.0
MIN_SECONDS_BETWEEN_CALLS = 5.0
CONSECUTIVE_429 = 0
MAX_CONSECUTIVE_429 = 3
QUOTA_EXHAUSTED_EVENT = threading.Event()

BIG4_RE = re.compile(r"\b(kpmg|taseer\s+hadi|a\.?\s*f\.?\s*ferguson|pwc|ey\s+ford\s+rhodes|ford\s+rhodes|ernst\s*&\s*young|yousuf\s+adil|deloitte)\b", re.I)

# Module-specific page scoring keywords so we select the best ~22 pages out of a 180-page PDF
MODULE_KEYWORDS: Dict[str, List[Tuple[str, int]]] = {
    "auditor": [
        ("independent auditor's report", 12),
        ("key audit matters", 10),
        ("going concern", 8),
        ("emphasis of matter", 7),
        ("unmodified opinion", 6),
        ("qualified opinion", 8),
    ],
    "directors_outlook": [
        ("directors' report", 8),
        ("chairman's review", 7),
        ("future outlook", 8),
        ("expansion", 5),
        ("solar", 5),
        ("wind power", 5),
        ("captive power", 6),
    ],
    "shareholding": [
        ("pattern of shareholding", 14),
        ("categories of shareholders", 10),
        ("shareholders holding 5%", 8),
        ("shareholders holding 10%", 8),
        ("associated companies", 5),
        ("mutual funds", 4),
    ],
    "capacity": [
        ("plant capacity and actual production", 14),
        ("capacity and production", 12),
        ("installed capacity", 10),
        ("actual production", 8),
        ("reason for shortfall", 8),
    ],
    "debt_profile": [
        ("long term financing", 10),
        ("long-term financing", 10),
        ("short term borrowings", 10),
        ("short-term borrowings", 10),
        ("terf", 12),
        ("ltff", 10),
        ("kibor", 9),
        ("maturity analysis", 9),
        ("lease liabilities", 6),
        ("borrowings", 6),
    ],
    "shariah": [
        ("shariah compliance", 14),
        ("shariah screening", 14),
        ("islamic mode", 12),
        ("conventional loan", 12),
        ("non-compliant", 14),
        ("non compliant", 14),
        ("shariah", 9),
        ("sukuk", 7),
        ("musharakah", 8),
        ("diminishing musharakah", 10),
        ("ijarah", 7),
        ("interest income", 8),
        ("markup income", 8),
    ],
    "contingencies_rpt": [
        ("contingencies and commitments", 14),
        ("contingent liabilities", 10),
        ("capital commitments", 9),
        ("gidc", 6),
        ("super tax", 6),
        ("transactions with related parties", 12),
        ("related party transactions", 12),
    ],
    "sector_kpis": [
        ("capital adequacy ratio", 12),
        ("non-performing loans", 10),
        ("infection ratio", 10),
        ("casa", 8),
        ("proved and probable", 12),
        ("2p reserves", 12),
        ("circular debt", 10),
        ("power purchase agreement", 10),
    ],
}

SYSTEM_PROMPT = """You are a senior CFA institutional equity analyst specializing in Pakistan Stock Exchange (PSX) financial statements (IFRS & Companies Act 2017 Fourth Schedule).
Extract ONLY facts explicitly stated in the provided Annual Report excerpts. NEVER invent or hallucinate numbers. Use null for any metric not clearly disclosed.
All monetary figures MUST be normalized to **PKR Millions** (pay close attention to table headers like "Rupees in '000" -> divide by 1,000; "Rupees in million" -> keep as-is; exact Rupees -> divide by 1,000,000).
Return strictly valid JSON matching the exact requested schema."""

EXTRACTION_PROMPT_TEMPLATE = """Analyze the following PSX Annual Report excerpts for **{symbol}** ({company_name}, Sector: {sector}) and return a SINGLE JSON object with these exact top-level keys:

{{
  "fiscal_year": "FY2025 or YYYY-MM-DD",
  "reporting_currency": "PKR",
  "shariah_compliance": {{
    "conventional_debt_pkr_mln": number|null,
    "islamic_debt_pkr_mln": number|null,
    "total_assets_pkr_mln": number|null,
    "non_compliant_investments_pkr_mln": number|null,
    "non_compliant_income_pkr_mln": number|null,
    "total_revenue_pkr_mln": number|null,
    "illiquid_assets_pkr_mln": number|null,
    "shariah_disclosed_in_report": boolean
  }},
  "pattern_of_shareholding": {{
    "sponsors_directors_pct": number|null,
    "associated_companies_pct": number|null,
    "banks_dfis_pct": number|null,
    "mutual_funds_pct": number|null,
    "insurance_companies_pct": number|null,
    "foreign_investors_pct": number|null,
    "general_public_pct": number|null,
    "major_shareholders_5pct_plus": [
      {{"name": "string", "holding_pct": number}}
    ]
  }},
  "capacity_utilization": [
    {{
      "product": "string",
      "unit": "string",
      "installed_capacity": number|null,
      "actual_production": number|null,
      "prior_year_production": number|null,
      "utilization_pct": number|null,
      "shortfall_reason": "string|null"
    }}
  ],
  "debt_profile": {{
    "floating_kibor_pct": number|null,
    "fixed_subsidized_terf_pct": number|null,
    "avg_borrowing_rate_pct": number|null,
    "maturity_lt_1y_pkr_mln": number|null,
    "maturity_1_to_3y_pkr_mln": number|null,
    "maturity_3_to_5y_pkr_mln": number|null,
    "maturity_gt_5y_pkr_mln": number|null
  }},
  "auditor_governance": {{
    "auditor_firm": "string|null",
    "opinion_type": "UNQUALIFIED|QUALIFIED|ADVERSE|DISCLAIMER|UNKNOWN",
    "going_concern_warning": boolean,
    "emphasis_of_matter": "string|null",
    "key_audit_matters": ["string"]
  }},
  "contingencies_commitments": {{
    "total_contingencies_pkr_mln": number|null,
    "tax_gidc_disputes_pkr_mln": number|null,
    "total_equity_pkr_mln": number|null,
    "capital_commitments_pkr_mln": number|null,
    "key_litigation_note": "string|null"
  }},
  "related_party_transactions": {{
    "sales_pkr_mln": number|null,
    "purchases_pkr_mln": number|null,
    "loans_advances_to_associates_pkr_mln": number|null,
    "management_royalty_fees_pkr_mln": number|null
  }},
  "energy_and_cost_structure": {{
    "power_fuel_pct_of_cogs": number|null,
    "captive_solar_wind_mw": number|null,
    "captive_thermal_mw": number|null,
    "imported_raw_material_pct": number|null
  }},
  "management_outlook": {{
    "tone": "BULLISH|CAUTIOUS|DEFENSIVE|NEUTRAL",
    "executive_summary": "2 concise sentences summarizing performance & outlook",
    "expansion_projects": [
      {{"project": "string", "expected_year": "string|null", "capex_pkr_mln": number|null}}
    ],
    "growth_catalysts": ["string"],
    "key_risks": ["string"]
  }},
  "sector_kpis": {{
    "bank_car_pct": number|null,
    "bank_adr_pct": number|null,
    "bank_casa_pct": number|null,
    "bank_npl_infection_pct": number|null,
    "bank_coverage_pct": number|null,
    "ep_reserves_2p_mmboe": number|null,
    "ep_reserve_life_years": number|null,
    "circular_debt_receivables_pkr_mln": number|null,
    "power_ppa_expiry_year": number|null
  }}
}}

ANNUAL REPORT EXCERPTS:
{excerpts}
"""


def load_api_keys() -> List[str]:
    keys_raw = os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")
    keys = [k.strip() for k in re.split(r"[,;\n]+", keys_raw) if k.strip()]
    return list(dict.fromkeys(keys))


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_master_universe() -> Dict[str, Dict[str, str]]:
    if not FUNDAMENTALS_JSON.exists():
        return {}
    raw = json.loads(FUNDAMENTALS_JSON.read_text(encoding="utf-8"))
    stocks = raw["stocks"] if isinstance(raw, dict) and isinstance(raw.get("stocks"), list) else (raw if isinstance(raw, list) else [])
    universe: Dict[str, Dict[str, str]] = {}
    for rec in stocks:
        if not isinstance(rec, dict) or rec.get("is_delisted"):
            continue
        sym = str(rec.get("symbol") or "").strip().upper()
        if not sym:
            continue
        sa = rec.get("saCompany") or rec.get("sa_company") or {}
        sector = str(rec.get("sector") or (sa.get("Sector") if isinstance(sa, dict) else "") or "Unknown")
        universe[sym] = {
            "symbol": sym,
            "name": str(rec.get("name") or sym),
            "sector": sector,
        }
    return universe


def load_cached_pdf_metas() -> Dict[str, Tuple[str, str]]:
    """Reuses already-verified PSX Annual Report PDF URLs from corporate graph / revenue / investments JSONs."""
    cached: Dict[str, Tuple[str, str]] = {}
    for src_rel in (
        "output/psx_corporate_graph.json",
        "output/psx_revenue_breakdowns.json",
        "output/psx_investments_portfolio.json",
    ):
        p = Path(src_rel)
        if not p.exists():
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            for sym, entry in (doc.get("stocks") or {}).items():
                if not isinstance(entry, dict):
                    continue
                meta = entry.get("psx_report_meta")
                if isinstance(meta, dict) and meta.get("pdf_url"):
                    sym_u = sym.upper().strip()
                    period = str(meta.get("period") or "")
                    url = str(meta["pdf_url"]).strip()
                    if sym_u not in cached or period > cached[sym_u][0]:
                        cached[sym_u] = (period, url)
        except Exception:
            pass
    return cached


CACHED_PDF_METAS: Dict[str, Tuple[str, str]] = {}


def fetch_latest_annual_pdf_url(symbol: str, timeout: int = 25) -> Optional[Tuple[str, str]]:
    """Fetches latest Annual Report PDF URL via cached PSX metas or live financials.psx.com.pk/annQtrStmts.php."""
    sym_u = symbol.upper().strip()
    if sym_u in CACHED_PDF_METAS:
        return CACHED_PDF_METAS[sym_u]

    url = f"{FIN_BASE}/annQtrStmts.php"
    headers = {
        **HTTP_HEADERS,
        "Referer": f"{FIN_BASE}/",
        "Origin": FIN_BASE,
        "X-Requested-With": "XMLHttpRequest",
    }
    for attempt in range(3):
        try:
            r = requests.post(
                url,
                data={"name": "get_comp_data", "smbCode": sym_u},
                headers=headers,
                timeout=(10, timeout),
            )
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code != 200 or not r.text.strip():
                return None
            rows = r.json()
            if not isinstance(rows, list):
                return None
            candidates: List[Tuple[str, str]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                rep_html = str(row.get("Reports", ""))
                soup = BeautifulSoup(rep_html, "html.parser")
                a = soup.find("a", href=True)
                if not a:
                    continue
                link_text = a.get_text(" ", strip=True).lower()
                href = a["href"].strip()
                if "annual" not in link_text and "annual" not in href.lower():
                    continue
                period = str(row.get("period_ended", "")).strip()
                candidates.append((period, urljoin(f"{FIN_BASE}/", href)))
            if candidates:
                candidates.sort(key=lambda x: x[0], reverse=True)
                return candidates[0]
            return None
        except Exception as exc:
            print(f"[{sym_u}] PSX financials lookup warning (attempt {attempt + 1}): {exc}")
            time.sleep(1.5)
    return None


def download_and_extract_targeted_excerpts(
    pdf_url: str,
    max_pages_total: int = 24,
    timeout: int = 360,
    max_mb: int = 60,
    symbol: str = "",
) -> Tuple[str, int, str]:
    """Downloads PDF in-memory using DPS + Financials mirrors with retry and selects top-scoring pages across 10 modules."""
    urls_to_try = [pdf_url]
    m_id = re.search(r"id=(\d+)", pdf_url)
    if m_id:
        dps_url = f"https://dps.psx.com.pk/download/document/{m_id.group(1)}.pdf"
        if dps_url not in urls_to_try:
            # Prefer DPS mirror first (same strategy as psx_corporate_graph_extractor.py)
            urls_to_try.insert(0, dps_url)

    pdf_bytes = b""
    last_status = "download_failed"
    for try_url in urls_to_try:
        for attempt in range(1, 3):
            try:
                t0 = time.time()
                req_headers = {**HTTP_HEADERS, "Referer": f"{FIN_BASE}/", "Connection": "close"}
                with requests.get(try_url, headers=req_headers, timeout=(15, 35), stream=True) as resp:
                    if resp.status_code in (502, 503, 504):
                        last_status = f"http_{resp.status_code}"
                        time.sleep(2 * attempt)
                        continue
                    if resp.status_code != 200:
                        last_status = f"http_{resp.status_code}"
                        break
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and (int(cl) / (1024 * 1024)) > max_mb:
                        return "", 0, f"pdf_too_large_{int(cl) // (1024 * 1024)}mb"

                    chunks_buf: List[bytes] = []
                    total_bytes = 0
                    first = True
                    aborted = False
                    for chunk in resp.iter_content(chunk_size=131072):
                        if not chunk:
                            continue
                        if first:
                            first = False
                            if not chunk.lstrip().startswith(b"%PDF"):
                                last_status = "not_a_pdf"
                                aborted = True
                                break
                        chunks_buf.append(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > max_mb * 1024 * 1024:
                            return "", 0, f"pdf_too_large_gt_{max_mb}mb"
                        if (time.time() - t0) > timeout:
                            last_status = "download_timeout"
                            aborted = True
                            break
                    if not aborted and chunks_buf:
                        pdf_bytes = b"".join(chunks_buf)
                        mb = total_bytes / (1024 * 1024)
                        print(f"    [{symbol}] Downloaded {mb:.1f} MB in {time.time() - t0:.1f}s")
                        break
            except Exception as exc:
                last_status = f"download_err_{type(exc).__name__}"
                if attempt < 2:
                    time.sleep(2 * attempt)
        if pdf_bytes.startswith(b"%PDF"):
            break

    if not pdf_bytes.startswith(b"%PDF"):
        return "", 0, last_status

    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        return "", 0, f"pymupdf_open_err_{type(exc).__name__}"
    total_pages = len(doc)
    page_texts: List[str] = []
    non_empty_pages = 0
    for i in range(total_pages):
        txt = (doc[i].get_text("text") or "").strip()
        if len(txt) >= 80:
            non_empty_pages += 1
        page_texts.append(txt)
    doc.close()

    if non_empty_pages < 3:
        return "", total_pages, "scanned_pdf"

    # Balanced round-robin selection across ALL modules so no rear-of-report section gets truncated
    selected_by_mod: List[Tuple[str, int]] = []
    seen_pages: set[int] = set()
    per_module_cap = 3
    mod_ranked: Dict[str, List[int]] = {}
    for mod_name, kw_weights in MODULE_KEYWORDS.items():
        scored: List[Tuple[int, int]] = []
        for idx, txt in enumerate(page_texts):
            if len(txt) < 60:
                continue
            low = txt.lower()
            score = sum(w for kw, w in kw_weights if kw in low)
            if score > 0:
                scored.append((score, idx))
        scored.sort(key=lambda x: (-x[0], x[1]))
        mod_ranked[mod_name] = [idx for _, idx in scored[:per_module_cap]]

    # Round-robin pick: rank 0 of every module, then rank 1, then rank 2
    for rank in range(per_module_cap):
        for mod_name in MODULE_KEYWORDS.keys():
            cands = mod_ranked.get(mod_name) or []
            if rank < len(cands) and cands[rank] not in seen_pages:
                seen_pages.add(cands[rank])
                selected_by_mod.append((mod_name, cands[rank]))
                if len(selected_by_mod) >= max_pages_total:
                    break
        if len(selected_by_mod) >= max_pages_total:
            break

    if not selected_by_mod:
        selected_by_mod = [("general", i) for i in range(min(15, total_pages))]

    # Guarantee per-module representation within total character budget (~112,000 chars)
    max_total_chars = 112000
    per_page_cap = max(3200, min(5200, max_total_chars // max(1, len(selected_by_mod))))
    chunks = []
    used = 0
    for mod_name, idx in sorted(selected_by_mod, key=lambda pair: pair[1]):
        snippet = page_texts[idx][:per_page_cap]
        block = f"\n--- [{mod_name.upper()}] PAGE {idx + 1} OF {total_pages} ---\n{snippet}"
        if used + len(block) > max_total_chars:
            break
        chunks.append(block)
        used += len(block)
    return "\n".join(chunks), total_pages, "ok"


BANK_SECTOR_RE = re.compile(r"\b(bank|banking|islamic bank|dfi)\b", re.I)


def enrich_computed_fields(data: Dict[str, Any], sector: str = "") -> Dict[str, Any]:
    """Deterministically computes KMI-30 Shariah ratios, purification %, Big-4 flag, and sector-aware contingency %."""
    sh = data.get("shariah_compliance") or {}
    if isinstance(sh, dict):
        assets = sh.get("total_assets_pkr_mln")
        conv_debt = sh.get("conventional_debt_pkr_mln")
        nc_inv = sh.get("non_compliant_investments_pkr_mln")
        nc_inc = sh.get("non_compliant_income_pkr_mln")
        rev = sh.get("total_revenue_pkr_mln")
        illiq = sh.get("illiquid_assets_pkr_mln")

        ratios: Dict[str, Any] = {}
        passes = []
        if isinstance(conv_debt, (int, float)) and isinstance(assets, (int, float)) and assets > 0:
            r = round((conv_debt / assets) * 100.0, 2)
            ratios["debt_to_assets_pct"] = r
            ratios["debt_pass_lt_37"] = r < 37.0
            passes.append(r < 37.0)
        if isinstance(nc_inv, (int, float)) and isinstance(assets, (int, float)) and assets > 0:
            r = round((nc_inv / assets) * 100.0, 2)
            ratios["non_compliant_inv_to_assets_pct"] = r
            ratios["inv_pass_lt_33"] = r < 33.0
            passes.append(r < 33.0)
        if isinstance(nc_inc, (int, float)) and isinstance(rev, (int, float)) and rev > 0:
            r = round((nc_inc / rev) * 100.0, 2)
            ratios["non_compliant_income_to_rev_pct"] = r
            ratios["income_pass_lt_5"] = r < 5.0
            ratios["dividend_purification_pct"] = max(0.0, r)
            passes.append(r < 5.0)
        if isinstance(illiq, (int, float)) and isinstance(assets, (int, float)) and assets > 0:
            r = round((illiq / assets) * 100.0, 2)
            ratios["illiquid_assets_pct"] = r
            ratios["illiquid_pass_gte_25"] = r >= 25.0
            passes.append(r >= 25.0)
        if passes:
            ratios["kmi_ratios_passed"] = sum(1 for p in passes if p)
            ratios["kmi_ratios_evaluated"] = len(passes)
            ratios["shariah_compliant_estimate"] = all(passes)
        sh["computed_kmi_screening"] = ratios
        data["shariah_compliance"] = sh

    ag = data.get("auditor_governance") or {}
    if isinstance(ag, dict):
        firm = str(ag.get("auditor_firm") or "")
        ag["is_big4"] = bool(BIG4_RE.search(firm))
        data["auditor_governance"] = ag

    cc = data.get("contingencies_commitments") or {}
    if isinstance(cc, dict):
        sk = data.get("sector_kpis") or {}
        is_bank = bool(BANK_SECTOR_RE.search(sector or "")) or (
            isinstance(sk, dict) and (sk.get("bank_car_pct") is not None or sk.get("bank_adr_pct") is not None)
        )
        cc["contingency_kind"] = "BANK_OFF_BALANCE_SHEET" if is_bank else "CORPORATE_LITIGATION"
        cont = cc.get("total_contingencies_pkr_mln")
        eq = cc.get("total_equity_pkr_mln")
        if is_bank:
            # Banks report LCs & guarantees under contingencies; omit corporate litigation % red flag
            cc["contingencies_to_equity_pct"] = None
        elif isinstance(cont, (int, float)) and isinstance(eq, (int, float)) and eq > 0:
            cc["contingencies_to_equity_pct"] = round((cont / eq) * 100.0, 2)
        data["contingencies_commitments"] = cc

    return data


def call_gemini_extract(prompt: str, api_keys: List[str], key_idx: int) -> Tuple[Optional[Dict[str, Any]], int]:
    global LAST_GEMINI_CALL, CONSECUTIVE_429
    if QUOTA_EXHAUSTED_EVENT.is_set():
        return None, key_idx

    for offset in range(len(api_keys)):
        idx = (key_idx + offset) % len(api_keys)
        api_key = api_keys[idx]
        with GEMINI_LOCK:
            wait = MIN_SECONDS_BETWEEN_CALLS - (time.time() - LAST_GEMINI_CALL)
            if wait > 0:
                time.sleep(wait)
            LAST_GEMINI_CALL = time.time()

        try:
            client = genai.Client(api_key=api_key)
            resp = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            CONSECUTIVE_429 = 0
            text = (resp.text or "").strip()
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed, (idx + 1) % len(api_keys)
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                CONSECUTIVE_429 += 1
                print(f"[Gemini] 429 quota hit on key #{idx + 1} (consecutive={CONSECUTIVE_429})")
                if CONSECUTIVE_429 >= MAX_CONSECUTIVE_429 * max(1, len(api_keys)):
                    QUOTA_EXHAUSTED_EVENT.set()
                    return None, idx
                time.sleep(12)
            else:
                print(f"[Gemini] Error on key #{idx + 1}: {exc}")
                return None, idx
    return None, key_idx


def process_symbol(meta: Dict[str, str], api_keys: List[str], key_idx: int, dl_timeout: int = 360) -> Dict[str, Any]:
    sym = meta["symbol"]
    now_iso = datetime.now(timezone.utc).isoformat()
    found = fetch_latest_annual_pdf_url(sym)
    if not found:
        return {"symbol": sym, "status": "no_annual_pdf_found", "updated_at_utc": now_iso}

    period, pdf_url = found
    excerpts, total_pages, st = download_and_extract_targeted_excerpts(pdf_url, timeout=dl_timeout, symbol=sym)
    if st != "ok" or not excerpts:
        return {
            "symbol": sym,
            "status": st,
            "period_ended": period,
            "pdf_url": pdf_url,
            "total_pages": total_pages,
            "updated_at_utc": now_iso,
        }

    prompt = EXTRACTION_PROMPT_TEMPLATE.format(
        symbol=sym,
        company_name=meta["name"],
        sector=meta["sector"],
        excerpts=excerpts[:112000],
    )
    extracted, _ = call_gemini_extract(prompt, api_keys, key_idx)
    if not extracted:
        return {
            "symbol": sym,
            "status": "quota_or_extract_failed",
            "period_ended": period,
            "pdf_url": pdf_url,
            "updated_at_utc": now_iso,
        }

    enriched = enrich_computed_fields(extracted, sector=meta["sector"])
    return {
        "symbol": sym,
        "company_name": meta["name"],
        "sector": meta["sector"],
        "status": "completed",
        "period_ended": period,
        "pdf_url": pdf_url,
        "total_pages": total_pages,
        "updated_at_utc": now_iso,
        "intelligence": enriched,
    }


def load_priority_symbols() -> List[str]:
    """Prioritize KSE-100 & KMI-30 flagship stocks before smaller tickers."""
    dp_path = Path("data/psx_daily_prices.json")
    if not dp_path.exists():
        return []
    try:
        dp = json.loads(dp_path.read_text(encoding="utf-8"))
        kmi30, kse100 = [], []
        for sym, info in (dp.get("stocks") or {}).items():
            listed = [str(x).upper() for x in (info.get("listed_in") or [])]
            if "KMI30" in listed:
                kmi30.append(sym.upper())
            elif "KSE100" in listed:
                kse100.append(sym.upper())
        return sorted(kmi30) + sorted(kse100)
    except Exception:
        return []


def main() -> None:
    global CACHED_PDF_METAS
    parser = argparse.ArgumentParser(description="Extract 10 deep institutional modules from PSX Annual Reports")
    parser.add_argument("--symbols", type=str, default="", help="Comma-separated PSX symbols")
    parser.add_argument("--limit", type=int, default=40, help="Max pending stocks to process in this run")
    parser.add_argument("--workers", type=int, default=3, help="Parallel workers")
    parser.add_argument("--dl-timeout", type=int, default=360, help="Max download seconds per PDF mirror")
    parser.add_argument("--force", action="store_true", help="Re-process already completed symbols")
    args = parser.parse_args()

    api_keys = load_api_keys()
    if not api_keys:
        raise SystemExit("ERROR: GEMINI_API_KEYS or GEMINI_API_KEY environment variable is required.")

    CACHED_PDF_METAS = load_cached_pdf_metas()
    universe = load_master_universe()
    db: Dict[str, Any] = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "schema_version": "1.0",
        "model": GEMINI_MODEL,
        "companies": {},
    }
    if OUTPUT_JSON.exists():
        try:
            loaded = json.loads(OUTPUT_JSON.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("companies"), dict):
                db = loaded
        except Exception as exc:
            print(f"Warning loading existing {OUTPUT_JSON}: {exc}")

    companies: Dict[str, Any] = db.setdefault("companies", {})
    skip_statuses = {"completed", "scanned_pdf"}

    requested = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if requested:
        targets = [universe.get(s, {"symbol": s, "name": s, "sector": "Unknown"}) for s in requested]
    else:
        prio = load_priority_symbols()
        prio_rank = {s: i for i, s in enumerate(prio)}
        ordered_universe = sorted(
            universe.items(),
            key=lambda kv: (prio_rank.get(kv[0], 99999), kv[0]),
        )
        targets = [
            meta for sym, meta in ordered_universe
            if args.force or companies.get(sym, {}).get("status") not in skip_statuses
        ][: args.limit]

    print(
        f"[AnnualDeep] Processing {len(targets)} symbols "
        f"(cached_pdf_urls={len(CACHED_PDF_METAS)}, workers={args.workers}, dl_timeout={args.dl_timeout}s, keys={len(api_keys)}, model={GEMINI_MODEL})"
    )
    completed_this_run = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(process_symbol, meta, api_keys, i % len(api_keys), args.dl_timeout): meta["symbol"] for i, meta in enumerate(targets)}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                res = fut.result()
                if res.get("status") != "quota_or_extract_failed":
                    companies[sym] = res
                    completed_this_run += 1
                    if completed_this_run % 5 == 0:
                        db["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
                        db["completed_count"] = sum(1 for v in companies.values() if v.get("status") == "completed")
                        atomic_write_json(OUTPUT_JSON, db)
                print(f"  -> {sym}: {res.get('status')}")
            except Exception as exc:
                print(f"  -> {sym}: unexpected error {exc}")
            if QUOTA_EXHAUSTED_EVENT.is_set():
                print("[AnnualDeep] Daily Gemini quota exhausted — saving checkpoint and stopping cleanly.")
                break

    db["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    db["completed_count"] = sum(1 for v in companies.values() if v.get("status") == "completed")
    db["total_tracked"] = len(companies)
    atomic_write_json(OUTPUT_JSON, db)
    print(f"Done! Saved {OUTPUT_JSON} (completed={db['completed_count']}/{db['total_tracked']})")


if __name__ == "__main__":
    main()

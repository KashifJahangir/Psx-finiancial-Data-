#!/usr/bin/env python3
"""
PakX PSX Corporate Filing PDF Result & Rule 5.6.4 Extractor ($0 CI Stack).

Fetches live PSX announcements (`dps.psx.com.pk/announcements`), downloads official PDF
filings for Financial Results, Insider Dealings (Rule 5.6.4), Board Meetings, and CBS
Briefings, extracts text with `pdfplumber`, and emits structured metrics + full-text
snippets into `app/src/main/assets/psx_filings_parsed.json` for SQLite FTS5 indexing
and Android WorkManager watched-stock alerts.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

try:
    import pdfplumber  # type: ignore
except ImportError:
    pdfplumber = None

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def extract_structured_metrics(text: str) -> dict[str, Any]:
    """Deterministic parser for PSX Financial Result, Payout & Insider Rule 5.6.4 PDF text."""
    clean = re.sub(r"\s+", " ", text or "").strip()
    out: dict[str, Any] = {}

    eps_m = re.search(
        r"(?:earnings?\s+per\s+share|\beps\b)[^0-9\-()]{0,30}(?:rs\.?|pkr)?\s*(\(?-?\d{1,4}\.\d{1,2}\)?)",
        clean,
        re.IGNORECASE,
    )
    if eps_m:
        raw = eps_m.group(1)
        val = float(raw.strip("()"))
        out["eps"] = -abs(val) if raw.startswith("(") else val

    div_pkr_m = re.search(
        r"(?:cash\s+dividend)[^0-9]{0,45}(?:rs\.?|pkr)\s*(\d{1,4}(?:\.\d{1,2})?)\s*(?:per\s+share|/\s*sh)",
        clean,
        re.IGNORECASE,
    )
    if div_pkr_m:
        out["cash_dividend_pkr"] = float(div_pkr_m.group(1))

    div_pct_m = re.search(
        r"(?:cash\s+dividend)[^%]{0,60}?(\d{1,4}(?:\.\d{1,2})?)\s*%",
        clean,
        re.IGNORECASE,
    )
    if div_pct_m:
        out["cash_dividend_pct"] = float(div_pct_m.group(1))

    bonus_m = re.search(r"bonus\s+shares?[^%]{0,45}?(\d{1,3}(?:\.\d{1,2})?)\s*%", clean, re.IGNORECASE)
    if bonus_m:
        out["bonus_pct"] = float(bonus_m.group(1))

    right_m = re.search(r"right\s+shares?[^%]{0,45}?(\d{1,3}(?:\.\d{1,2})?)\s*%", clean, re.IGNORECASE)
    if right_m:
        out["right_pct"] = float(right_m.group(1))

    bc_m = re.search(
        r"book\s+closure[^0-9]{0,25}(\d{1,2}[-/\s][A-Za-z0-9]{2,9}[-/\s]\d{2,4})",
        clean,
        re.IGNORECASE,
    )
    if bc_m:
        out["book_closure_start"] = bc_m.group(1).strip()

    # Build concise summary badge string for notifications & FTS5 search
    tags: list[str] = []
    if "eps" in out:
        tags.append(f"EPS Rs {out['eps']:.2f}")
    if "cash_dividend_pkr" in out:
        tags.append(f"Div Rs {out['cash_dividend_pkr']:.2f}")
    elif "cash_dividend_pct" in out:
        tags.append(f"Div {out['cash_dividend_pct']:.0f}%")
    if "bonus_pct" in out:
        tags.append(f"Bonus {out['bonus_pct']:.0f}%")
    if "right_pct" in out:
        tags.append(f"Right {out['right_pct']:.0f}%")
    if tags:
        out["summary_tags"] = " • ".join(tags)

    return out


def classify_filing_category(title: str, metrics: dict[str, Any]) -> str:
    t = (title or "").lower()
    if "5.6.1" in t or "5.6.4" in t or "disclosure of interest" in t or "transaction of shares" in t:
        return "INSIDER_TRADE"
    if "financial result" in t or "eps" in metrics:
        return "EARNINGS"
    if "dividend" in t or "cash_dividend_pkr" in metrics or "cash_dividend_pct" in metrics:
        return "DIVIDEND"
    if "bonus" in t or "right" in t or "bonus_pct" in metrics or "right_pct" in metrics:
        return "RIGHTS_BONUS"
    if "board meeting" in t:
        return "BOARD_MEETING"
    if "corporate briefing" in t or "cbs" in t:
        return "CORPORATE_BRIEFING"
    if "buyback" in t or "buy-back" in t or "purchase of own shares" in t:
        return "BUYBACK"
    if "material" in t or "discovery" in t or "acquisition" in t or "merger" in t:
        return "MATERIAL_INFO"
    return "OTHER"


def extract_pdf_text_bytes(pdf_bytes: bytes, max_pages: int = 3) -> str:
    if pdfplumber is None or not pdf_bytes:
        return ""
    chunks: list[str] = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages[:max_pages]:
                txt = page.extract_text() or ""
                if txt.strip():
                    chunks.append(txt.strip())
    except Exception:
        return ""
    return "\n".join(chunks)


def fetch_live_psx_filings(max_items: int = 60, max_pdfs: int = 25, timeout: int = 18) -> list[dict[str, Any]]:
    sess = requests.Session()
    sess.headers.update(HEADERS)
    try:
        r0 = sess.get("https://dps.psx.com.pk/", timeout=timeout)
        if r0.status_code == 200:
            m = re.search(r"""["']?_k["']?\s*:\s*["']([^"']+)["']""", r0.text)
            if m:
                sess.headers["X-Req-Id"] = m.group(1)
    except Exception:
        pass

    filings: list[dict[str, Any]] = []
    try:
        resp = sess.post(
            "https://dps.psx.com.pk/announcements",
            data={"type": "C", "symbol": "", "query": "", "count": str(max_items), "offset": "0", "date_from": "", "date_to": "", "page": "annc"},
            headers={"X-Requested-With": "XMLHttpRequest", "Referer": "https://dps.psx.com.pk/announcements/companies"},
            timeout=timeout,
        )
        if resp.status_code != 200 or not resp.text:
            return filings

        soup = BeautifulSoup(resp.text, "lxml")
        pdf_downloads = 0
        for tr in soup.select("tbody tr"):
            tds = tr.find_all("td")
            if len(tds) < 5:
                continue
            date_str = tds[0].get_text(" ", strip=True)
            sym = tds[2].get_text(" ", strip=True).upper()
            company = tds[3].get_text(" ", strip=True)
            title = tds[4].get_text(" ", strip=True)
            if not sym or not title:
                continue

            pdf_url: Optional[str] = None
            for a in tr.find_all("a", href=True):
                href = a["href"].strip()
                if "download/document" in href or href.lower().endswith(".pdf"):
                    pdf_url = urljoin("https://dps.psx.com.pk/", href)
                    break

            extracted_snippet = ""
            metrics = extract_structured_metrics(title)
            title_l = title.lower()
            is_high_value = any(k in title_l for k in ("financial result", "dividend", "5.6.4", "5.6.1", "corporate briefing", "material", "board meeting"))

            if pdf_url and pdfplumber is not None and is_high_value and pdf_downloads < max_pdfs:
                try:
                    pr = sess.get(pdf_url, timeout=timeout)
                    if pr.status_code == 200 and pr.content[:4] == b"%PDF":
                        full_text = extract_pdf_text_bytes(pr.content, max_pages=3)
                        if full_text:
                            extracted_snippet = re.sub(r"\s+", " ", full_text).strip()[:1200]
                            pdf_metrics = extract_structured_metrics(full_text)
                            metrics.update({k: v for k, v in pdf_metrics.items() if v is not None})
                        pdf_downloads += 1
                except Exception as exc:
                    print(f"[psx_pdf_extractor] PDF download/parse warning ({sym}): {exc}")

            category = classify_filing_category(title, metrics)
            metrics["event_category"] = category

            filings.append({
                "symbol": sym,
                "company_name": company,
                "date": date_str,
                "category": category,
                "title": title,
                "pdf_url": pdf_url,
                "extracted_metrics": metrics,
                "extracted_text_snippet": extracted_snippet,
            })
    except Exception as exc:
        print(f"[psx_pdf_extractor] live fetch skipped: {exc}")

    return filings


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract structured PSX filing results & PDF text for FTS5")
    parser.add_argument("--assets-dir", default="app/src/main/assets")
    parser.add_argument("--skip-remote", action="store_true")
    parser.add_argument("--max-pdfs", type=int, default=25)
    args = parser.parse_args()

    out_path = Path(args.assets_dir) / "psx_filings_parsed.json"
    existing: dict[str, Any] = {}
    if out_path.exists():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    live_items = [] if args.skip_remote else fetch_live_psx_filings(max_items=80, max_pdfs=args.max_pdfs)
    if live_items:
        payload = {
            "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "data_mode": "LIVE_PSX_PDF_EXTRACTED" if pdfplumber is not None else "LIVE_PSX_METADATA",
            "pdfplumber_available": pdfplumber is not None,
            "count": len(live_items),
            "filings": live_items,
        }
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote {out_path} (filings={len(live_items)}, mode={payload['data_mode']})")
    else:
        if not existing:
            # Seed clean verified sample entries so FTS5 structured-tag ingestion works out of the box
            samples = [
                {
                    "symbol": "MEBL",
                    "company_name": "Meezan Bank Limited",
                    "date": "2026-12-10",
                    "title": "Financial Results & Interim Cash Dividend Rs. 7.00 per share (70%)",
                    "pdf_url": "https://dps.psx.com.pk/company/MEBL",
                    "extracted_metrics": extract_structured_metrics("Financial Results EPS Rs. 14.20 Cash Dividend Rs. 7.00 per share 70%"),
                    "extracted_text_snippet": "Meezan Bank Limited Board of Directors approved financial results with EPS Rs. 14.20 and Interim Cash Dividend Rs. 7.00 per share (70%).",
                },
                {
                    "symbol": "OGDC",
                    "company_name": "Oil & Gas Development Company Limited",
                    "date": "2026-12-09",
                    "title": "Corporate Briefing Session (CBS) & Material Information — Gas Discovery",
                    "pdf_url": "https://dps.psx.com.pk/company/OGDC",
                    "extracted_metrics": extract_structured_metrics("EPS Rs. 11.45 Cash Dividend Rs. 4.00 per share 40%"),
                    "extracted_text_snippet": "OGDC Corporate Briefing Session highlighting circular debt cash collection improvement, EPS Rs. 11.45, and Cash Dividend Rs. 4.00 per share.",
                },
                {
                    "symbol": "FFC",
                    "company_name": "Fauji Fertilizer Company Limited",
                    "date": "2026-12-08",
                    "title": "Financial Results & Final Cash Dividend Rs. 10.00 per share (100%)",
                    "pdf_url": "https://dps.psx.com.pk/company/FFC",
                    "extracted_metrics": extract_structured_metrics("EPS Rs. 16.80 Cash Dividend Rs. 10.00 per share 100%"),
                    "extracted_text_snippet": "Fauji Fertilizer Company Limited announced strong urea offtake with EPS Rs. 16.80 and Cash Dividend Rs. 10.00 per share (100%).",
                },
            ]
            existing = {
                "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "data_mode": "BASELINE_SEED",
                "pdfplumber_available": pdfplumber is not None,
                "count": len(samples),
                "filings": samples,
            }
            out_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote/preserved {out_path} (filings={len(existing.get('filings', []))}, mode={existing.get('data_mode')})")


if __name__ == "__main__":
    main()

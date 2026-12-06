import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

import fitz  # PyMuPDF
import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

# Words that indicate a matched line is NOT a subsidiary/associate company name
NOISE_WORDS = {
    "total", "sub-total", "subtotal", "balance", "carrying", "cost", "rupees",
    "assets", "liabilities", "equity", "shareholding", "percentage", "holding",
    "effective", "direct", "indirect", "note", "notes", "annexure", "schedule",
    "particulars", "description", "country", "incorporation", "nature", "business",
    "principal", "activity", "status", "audited", "unaudited", "march", "june",
    "september", "december", "january", "february", "april", "may", "july",
    "august", "october", "november", "page", "report", "annual", "financial",
    "statements", "consolidated", "unconsolidated", "separate", "group", "parent",
    "subsidiary", "subsidiaries", "associate", "associates", "associated",
    "undertaking", "undertakings", "joint venture", "investment", "investments",
    "shares", "ordinary", "voting", "interest", "ownership", "control", "board",
    "directors", "auditors", "chartered", "accountants", "pakistan", "karachi",
    "lahore", "islamabad", "peshawar", "rawalpindi", "faisalabad", "multan",
}

# Suffixes that strongly confirm a real corporate entity name
ENTITY_SUFFIXES = re.compile(
    r"\b(?:Limited|Ltd\.?|Corporation|Corp\.?|Company|Co\.?|Holdings?|Industries|"
    r"Bank|Modaraba|Fund|REIT|Trust|Enterprises|Ventures|Energy|Power|Cement|"
    r"Textiles?|Mills|Chemicals?|Pharma(?:ceuticals)?|Insurance|Technologies|"
    r"Systems|Telecom(?:munications)?|Logistics|Properties|Developers|Foods|"
    r"Motors|Automobiles|Steel|Refinery|Petroleum|Fertilizers?|PLC|LLC|Inc\.?|GmbH)\b",
    re.I,
)


def normalize_name(name: str) -> str:
    name = name.lower()
    name = re.sub(r"\(.*?\)", " ", name)
    for token in [
        "limited", "ltd.", "ltd", "private", "pvt.", "pvt", "(pvt)",
        "corporation", "corp.", "corp", "company", "co.", "the ",
        "&", "and", ".", ",", "-", "/"
    ]:
        name = name.replace(token, " ")
    return re.sub(r"\s+", " ", name).strip()


def fetch_all_psx_symbols() -> tuple[dict, dict]:
    """Maps normalized company names -> PSX symbol so listed subsidiaries are cross-linked."""
    norm_to_symbol = {}
    symbol_to_name = {}
    try:
        resp = SESSION.get("https://dps.psx.com.pk/symbols", timeout=25, verify=False)
        for item in resp.json():
            if item.get("isDebt"):
                continue
            sym = item.get("symbol", "").strip().upper()
            comp_name = item.get("name", "").strip()
            if sym and comp_name and "-" not in sym:
                symbol_to_name[sym] = comp_name
                norm = normalize_name(comp_name)
                if len(norm) >= 4:
                    norm_to_symbol[norm] = sym
    except Exception as e:
        print(f"[WARN] Could not fetch full PSX symbol directory: {e}")
    return norm_to_symbol, symbol_to_name


def fetch_kse100_constituents(symbol_to_name: dict) -> list[dict]:
    """Scrapes live KSE-100 constituents from PSX Data Portal."""
    constituents = []
    seen = set()

    for url in ["https://dps.psx.com.pk/indices/KSE100", "https://dps.psx.com.pk/indices"]:
        try:
            resp = SESSION.get(url, timeout=25, verify=False)
            soup = BeautifulSoup(resp.text, "lxml")

            for row in soup.select("table tr"):
                cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
                if len(cols) >= 2:
                    sym = cols[0].strip().upper()
                    name = cols[1].strip()
                    if re.fullmatch(r"[A-Z0-9]{2,10}", sym) and sym not in {"SYMBOL", "INDEX", "KSE100"}:
                        if sym not in seen and len(name) >= 4:
                            seen.add(sym)
                            constituents.append({
                                "symbol": sym,
                                "company_name": symbol_to_name.get(sym, name),
                            })
            if len(constituents) >= 90:
                break
        except Exception as e:
            print(f"[WARN] Failed fetching KSE-100 from {url}: {e}")

    return constituents[:100]


def fetch_annual_report_index() -> dict[str, list[dict]]:
    """
    Crawls financials.psx.com.pk across recent years to map each PSX symbol
    to its latest Annual Report PDF URLs.
    """
    symbol_reports: dict[str, list[dict]] = {}

    for year in [2026, 2025, 2024]:
        try:
            # PSX Financials accepts POST with year filter or default GET
            resp = SESSION.post(
                "https://financials.psx.com.pk/",
                data={"year": str(year), "report_type": "Annual"},
                timeout=30,
                verify=False,
            )
            if resp.status_code != 200 or "DownloadPDF.php" not in resp.text:
                resp = SESSION.get("https://financials.psx.com.pk/", timeout=30, verify=False)

            soup = BeautifulSoup(resp.text, "lxml")
            for row in soup.select("table tr"):
                cells = row.find_all("td")
                if len(cells) < 3:
                    continue

                row_text = [c.get_text(" ", strip=True) for c in cells]
                sym = ""
                for cell_txt in row_text[:3]:
                    candidate = cell_txt.strip().upper()
                    if re.fullmatch(r"[A-Z0-9]{2,10}", candidate) and not candidate.isdigit():
                        sym = candidate
                        break
                if not sym:
                    continue

                for a in row.find_all("a", href=True):
                    href = a["href"].strip()
                    link_txt = a.get_text(" ", strip=True)
                    if "DownloadPDF.php" in href or ".pdf" in href.lower():
                        full_url = urljoin("https://financials.psx.com.pk/", href)
                        is_annual = bool(re.search(r"annual|20\d{2}", link_txt, re.I)) and not re.search(
                            r"quarter|1q|2q|3q|half|9m|6m|3m", link_txt, re.I
                        )
                        symbol_reports.setdefault(sym, []).append({
                            "url": full_url,
                            "label": link_txt or f"Report {year}",
                            "is_annual": is_annual,
                            "year": year,
                        })
        except Exception as e:
            print(f"[WARN] Financials portal fetch failed for {year}: {e}")

    # Prioritize Annual reports, newest first
    for sym, reports in symbol_reports.items():
        dedup = {}
        for r in reports:
            dedup.setdefault(r["url"], r)
        sorted_reps = sorted(
            dedup.values(),
            key=lambda x: (x["is_annual"], x["year"]),
            reverse=True,
        )
        symbol_reports[sym] = sorted_reps

    return symbol_reports


def fallback_company_page_pdfs(symbol: str) -> list[dict]:
    """Fallback: checks dps.psx.com.pk/company/<SYMBOL> for financial report PDFs."""
    reports = []
    try:
        url = f"https://dps.psx.com.pk/company/{symbol}"
        resp = SESSION.get(url, timeout=20, verify=False)
        soup = BeautifulSoup(resp.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            txt = a.get_text(" ", strip=True)
            if ("DownloadPDF.php" in href or ".pdf" in href.lower()) and re.search(
                r"annual|financial|2026|2025", txt, re.I
            ):
                if not re.search(r"quarter|1q|2q|3q", txt, re.I):
                    reports.append({
                        "url": urljoin(url, href),
                        "label": txt,
                        "is_annual": True,
                        "year": 2026,
                    })
    except Exception:
        pass
    return reports[:2]


def clean_entity_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw).strip(" :-–—•*·|0123456789.)(")
    # Remove leading bullet/numbering artifacts like "i)", "a.", "(1)", "1."
    name = re.sub(r"^(?:[ivx]+|[a-z]|\d+)\s*[\)\.\-:]\s*", "", name, flags=re.I).strip()
    return name


def is_valid_entity_name(name: str, parent_name: str) -> bool:
    if len(name) < 6 or len(name) > 95:
        return False
    if name.lower() == parent_name.lower():
        return False

    words = [w.lower() for w in re.findall(r"[A-Za-z]+", name)]
    if len(words) < 2:
        return False
    if sum(1 for w in words if w in NOISE_WORDS) > len(words) * 0.45:
        return False

    return bool(ENTITY_SUFFIXES.search(name))


def resolve_listed_ticker(entity_name: str, norm_to_symbol: dict) -> str | None:
    norm = normalize_name(entity_name)
    if norm in norm_to_symbol:
        return norm_to_symbol[norm]
    for known_norm, sym in norm_to_symbol.items():
        if len(known_norm) >= 8 and (norm == known_norm or norm.startswith(known_norm + " ")):
            return sym
    return None


def classify_relationship(holding_pct: float, context_snippet: str) -> str:
    if re.search(r"\bjoint\s+venture\b", context_snippet, re.I):
        return "Joint Venture"
    if holding_pct > 50.0 or re.search(r"\bsubsidiar(?:y|ies)\b|\bwholly\s+owned\b", context_snippet, re.I):
        return "Subsidiary"
    return "Associate"


def extract_holdings_from_page(
    page_text: str,
    parent_symbol: str,
    parent_name: str,
    norm_to_symbol: dict,
) -> list[dict]:
    """
    Parses Note 1 (Legal Status) and Long-Term Investment tables for
    Subsidiaries, Associates, and Holding %.
    """
    results = []
    seen_entities = set()

    # Focus on windows around subsidiary / associate / shareholding sections
    section_triggers = list(
        re.finditer(
            r"(?:subsidiar(?:y|ies)|associated\s+(?:compan(?:y|ies)|undertakings?)|"
            r"effective\s+holding|percentage\s+of\s+holding|long[\s\-]term\s+investments)",
            page_text,
            re.I,
        )
    )
    if not section_triggers:
        return []

    # Merge overlapping text windows around triggers
    windows = []
    for m in section_triggers:
        start = max(0, m.start() - 250)
        end = min(len(page_text), m.end() + 2200)
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))

    for start, end in windows:
        block = page_text[start:end]

        # Pattern A: Tabular row -> "Entity Name ... 100.00%" or "Entity Name ... Pakistan ... 56.27%"
        tabular_matches = re.finditer(
            r"([A-Z][A-Za-z0-9\s\(\)\.\-&',]{5,90}?)"
            r"(?:\s+(?:Pakistan|UAE|U\.A\.E\.|UK|U\.K\.|USA|U\.S\.A\.|Mauritius|Netherlands|Singapore|Bahrain|Oman|Saudi Arabia|Subsidiary|Associate|Unquoted|Quoted))?"
            r"\s+(\d{1,3}(?:\.\d{1,2})?)\s*%",
            block,
        )
        for m in tabular_matches:
            raw_entity = clean_entity_name(m.group(1))
            pct = float(m.group(2))
            if pct <= 0.0 or pct > 100.0:
                continue
            if not is_valid_entity_name(raw_entity, parent_name):
                continue

            norm_key = normalize_name(raw_entity)
            if not norm_key or norm_key in seen_entities or norm_key == normalize_name(parent_name):
                continue

            listed_sym = resolve_listed_ticker(raw_entity, norm_to_symbol)
            if listed_sym == parent_symbol:
                continue

            seen_entities.add(norm_key)
            ctx = block[max(0, m.start() - 120): min(len(block), m.end() + 120)]
            results.append({
                "name": raw_entity,
                "listed_symbol": listed_sym,
                "relationship": classify_relationship(pct, ctx),
                "holding_pct": round(pct, 2),
            })

        # Pattern B: Narrative disclosure -> "wholly owned subsidiary, ABC (Private) Limited"
        narrative_matches = re.finditer(
            r"(?:wholly[\s\-]owned\s+subsidiary|100%\s+(?:owned\s+)?subsidiary)[^A-Z]{0,25}"
            r"([A-Z][A-Za-z0-9\s\(\)\.\-&',]{5,90}?(?:Limited|Ltd\.?|Corporation|Holdings?|Bank|Company))",
            block,
        )
        for m in narrative_matches:
            raw_entity = clean_entity_name(m.group(1))
            if not is_valid_entity_name(raw_entity, parent_name):
                continue
            norm_key = normalize_name(raw_entity)
            if not norm_key or norm_key in seen_entities:
                continue
            listed_sym = resolve_listed_ticker(raw_entity, norm_to_symbol)
            if listed_sym == parent_symbol:
                continue

            seen_entities.add(norm_key)
            results.append({
                "name": raw_entity,
                "listed_symbol": listed_sym,
                "relationship": "Subsidiary",
                "holding_pct": 100.0,
            })

    return results


def parse_company_annual_report(
    pdf_url: str,
    symbol: str,
    company_name: str,
    norm_to_symbol: dict,
) -> tuple[list[dict], str]:
    """Streams an Annual Report PDF in RAM and extracts all subsidiaries & holding %."""
    merged: dict[str, dict] = {}
    report_period = ""

    try:
        resp = SESSION.get(pdf_url, timeout=45, verify=False)
        resp.raise_for_status()
        if b"%PDF" not in resp.content[:1024]:
            return [], ""

        doc = fitz.open(stream=resp.content, filetype="pdf")

        # Extract report period from first 3 pages
        cover_text = " ".join(doc[i].get_text("text") for i in range(min(3, len(doc))))
        period_match = re.search(
            r"(?:year|period)\s+ended\s+([A-Za-z]+\s+\d{1,2},?\s+20\d{2}|\d{1,2}[\-/][A-Za-z0-9]+[\-/]20\d{2})",
            cover_text,
            re.I,
        )
        if period_match:
            report_period = re.sub(r"\s+", " ", period_match.group(1)).strip()

        # Scan pages that mention subsidiaries or percentage holdings (skip irrelevant pages for speed)
        for page_idx in range(len(doc)):
            page_text = doc[page_idx].get_text("text")
            lower_txt = page_text.lower()
            if "%" not in lower_txt and "wholly" not in lower_txt:
                continue
            if not any(kw in lower_txt for kw in ("subsidiar", "associated", "effective holding", "percentage of holding")):
                continue

            extracted = extract_holdings_from_page(page_text, symbol, company_name, norm_to_symbol)
            for item in extracted:
                key = normalize_name(item["name"])
                if key not in merged:
                    merged[key] = item
                else:
                    # Prefer explicit non-100% precision or higher confidence match
                    if merged[key]["listed_symbol"] is None and item["listed_symbol"]:
                        merged[key]["listed_symbol"] = item["listed_symbol"]

        doc.close()
    except Exception as e:
        print(f"   [WARN] Failed parsing PDF for {symbol} ({pdf_url}): {e}")

    holdings_list = sorted(merged.values(), key=lambda x: x["holding_pct"], reverse=True)
    return holdings_list, report_period


def main():
    print("1. Fetching PSX symbol directory & KSE-100 index constituents...")
    norm_to_symbol, symbol_to_name = fetch_all_psx_symbols()
    kse100 = fetch_kse100_constituents(symbol_to_name)
    print(f"   Found {len(kse100)} KSE-100 constituents.")

    print("2. Indexing latest Annual Report PDFs from financials.psx.com.pk...")
    report_index = fetch_annual_report_index()
    print(f"   Indexed reports for {len(report_index)} PSX companies.")

    companies_output = {}
    companies_with_subsidiaries = 0
    total_entities_extracted = 0

    for idx, comp in enumerate(kse100, start=1):
        sym = comp["symbol"]
        comp_name = comp["company_name"]
        print(f"[{idx}/{len(kse100)}] Processing {sym} - {comp_name}...")

        candidates = report_index.get(sym) or fallback_company_page_pdfs(sym)
        if not candidates:
            print(f"   No Annual Report PDF found for {sym}.")
            companies_output[sym] = {
                "symbol": sym,
                "company_name": comp_name,
                "report_period": "",
                "source_pdf": "",
                "total_holdings_count": 0,
                "subsidiaries_and_associates": [],
            }
            continue

        best_holdings = []
        used_pdf = candidates[0]["url"]
        used_period = ""

        # Try up to 2 most recent annual reports if the newest one is a scanned image PDF
        for rep in candidates[:2]:
            holdings, period = parse_company_annual_report(rep["url"], sym, comp_name, norm_to_symbol)
            if holdings:
                best_holdings = holdings
                used_pdf = rep["url"]
                used_period = period
                break

        if best_holdings:
            companies_with_subsidiaries += 1
            total_entities_extracted += len(best_holdings)
            print(f"   Extracted {len(best_holdings)} subsidiaries/associates for {sym}.")

        companies_output[sym] = {
            "symbol": sym,
            "company_name": comp_name,
            "report_period": used_period,
            "source_pdf": used_pdf,
            "total_holdings_count": len(best_holdings),
            "subsidiaries_and_associates": best_holdings,
        }
        time.sleep(0.35)

    os.makedirs("data", exist_ok=True)
    payload = {
        "last_updated_utc": datetime.now(timezone.utc).isoformat(),
        "index": "KSE-100",
        "total_kse100_companies": len(kse100),
        "companies_with_subsidiaries": companies_with_subsidiaries,
        "total_subsidiaries_and_associates": total_entities_extracted,
        "companies": companies_output,
    }

    out_path = "data/kse100_subsidiaries.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    print(
        f"\nDone! Saved {out_path}: {companies_with_subsidiaries}/{len(kse100)} KSE-100 companies "
        f"with {total_entities_extracted} subsidiaries/associates."
    )


if __name__ == "__main__":
    main()

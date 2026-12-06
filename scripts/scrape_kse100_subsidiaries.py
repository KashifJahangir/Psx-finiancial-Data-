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
    "undertaking", "undertakings", "joint", "venture", "investment", "investments",
    "shares", "ordinary", "voting", "interest", "ownership", "control", "board",
    "directors", "auditors", "chartered", "accountants", "pakistan", "karachi",
    "lahore", "islamabad", "peshawar", "rawalpindi", "faisalabad", "multan",
    "impairment", "provision", "dividend", "profit", "loss", "capital", "paid",
}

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
                    if re.fullmatch(r"[A-Z0-9]{2,12}", sym) and sym not in {"SYMBOL", "INDEX", "KSE100"}:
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


def extract_year_from_text(text: str) -> int:
    years = [int(y) for y in re.findall(r"\b(202[0-9])\b", text)]
    return max(years) if years else 0


def parse_report_links_from_html(html: str, base_url: str) -> list[dict]:
    """Extracts Annual Report PDF links by inspecting the entire <tr> row text."""
    soup = BeautifulSoup(html, "lxml")
    found = []

    for row in soup.select("table tr"):
        row_text = re.sub(r"\s+", " ", row.get_text(" ", strip=True))
        if not row_text:
            continue

        # Must be an Annual report (exclude Quarterly / Half-Yearly)
        if not re.search(r"\bAnnual\b", row_text, re.I):
            continue
        if re.search(r"\b(?:Quarterly|Half[\s\-]?Yearly|1Q|2Q|3Q|9M|6M|3M)\b", row_text, re.I):
            continue

        for a in row.find_all("a", href=True):
            href = a["href"].strip()
            if "DownloadPDF.php" in href or ".pdf" in href.lower():
                full_url = urljoin(base_url, href)
                year = extract_year_from_text(row_text)
                found.append({
                    "url": full_url,
                    "label": row_text[:120],
                    "year": year,
                })

    dedup = {}
    for item in found:
        dedup.setdefault(item["url"], item)
    return sorted(dedup.values(), key=lambda x: x["year"], reverse=True)


def fetch_company_annual_pdfs(symbol: str, company_name: str) -> list[dict]:
    """
    Fetches Annual Report PDFs for a KSE-100 company from:
    1) dps.psx.com.pk/company/<SYMBOL>
    2) dps.psx.com.pk/company/reports/<SYMBOL>
    3) financials.psx.com.pk search POST
    """
    urls_to_try = [
        f"https://dps.psx.com.pk/company/{symbol}",
        f"https://dps.psx.com.pk/company/reports/{symbol}",
    ]

    for url in urls_to_try:
        try:
            resp = SESSION.get(url, timeout=25, verify=False)
            if resp.status_code == 200:
                reports = parse_report_links_from_html(resp.text, url)
                if reports:
                    return reports
        except Exception:
            pass

    # Fallback: query financials.psx.com.pk directly
    try:
        resp = SESSION.post(
            "https://financials.psx.com.pk/",
            data={"company_name": symbol, "report_type": "Annual"},
            timeout=25,
            verify=False,
        )
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "lxml")
            matched_rows_html = []
            norm_target = normalize_name(company_name)
            for row in soup.select("table tr"):
                txt = row.get_text(" ", strip=True)
                if f"({symbol})" in txt.upper() or (norm_target and norm_target in normalize_name(txt)):
                    matched_rows_html.append(str(row))
            if matched_rows_html:
                reports = parse_report_links_from_html(
                    "<table>" + "".join(matched_rows_html) + "</table>",
                    "https://financials.psx.com.pk/",
                )
                if reports:
                    return reports
    except Exception:
        pass

    return []


def clean_entity_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", raw).strip(" :-–—•*·|0123456789.)(")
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
    results = []
    seen_entities = set()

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

    windows = []
    for m in section_triggers:
        start = max(0, m.start() - 250)
        end = min(len(page_text), m.end() + 2500)
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))

    for start, end in windows:
        block = page_text[start:end]
        header_has_pct = bool(re.search(r"(?:%|percentage|effective\s+holding|holding\s*%)", block[:500], re.I))

        # Pattern A1: Explicit % sign -> "Entity Name ... 55.00%"
        matches_with_pct = list(
            re.finditer(
                r"([A-Z][A-Za-z0-9\s\(\)\.\-&',]{5,90}?)"
                r"(?:\s+(?:Pakistan|UAE|U\.A\.E\.|UK|U\.K\.|USA|U\.S\.A\.|Mauritius|Netherlands|Singapore|Bahrain|Oman|Saudi Arabia|Subsidiary|Associate|Unquoted|Quoted))?"
                r"\s+(\d{1,3}(?:\.\d{1,2})?)\s*%",
                block,
            )
        )

        # Pattern A2: Column header has "%" -> "Entity Name ... 100.00" (2-decimal percentage without trailing %)
        matches_no_pct = []
        if header_has_pct:
            matches_no_pct = list(
                re.finditer(
                    r"([A-Z][A-Za-z0-9\s\(\)\.\-&',]{5,90}?)"
                    r"(?:\s+(?:Pakistan|UAE|U\.A\.E\.|UK|U\.K\.|USA|U\.S\.A\.|Mauritius|Netherlands|Singapore|Bahrain|Oman|Saudi Arabia|Subsidiary|Associate|Unquoted|Quoted))?"
                    r"\s+(100\.00|[1-9]?\d\.\d{2})(?:\s|\n|$)",
                    block,
                )
            )

        for m in matches_with_pct + matches_no_pct:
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
    merged: dict[str, dict] = {}
    report_period = ""

    try:
        resp = SESSION.get(pdf_url, timeout=45, verify=False)
        resp.raise_for_status()
        if b"%PDF" not in resp.content[:1024]:
            return [], ""

        doc = fitz.open(stream=resp.content, filetype="pdf")

        cover_text = " ".join(doc[i].get_text("text") for i in range(min(3, len(doc))))
        period_match = re.search(
            r"(?:year|period)\s+ended\s+([A-Za-z]+\s+\d{1,2},?\s+20\d{2}|\d{1,2}[\-/][A-Za-z0-9]+[\-/]20\d{2})",
            cover_text,
            re.I,
        )
        if period_match:
            report_period = re.sub(r"\s+", " ", period_match.group(1)).strip()

        for page_idx in range(len(doc)):
            page_text = doc[page_idx].get_text("text")
            lower_txt = page_text.lower()
            if not any(kw in lower_txt for kw in ("subsidiar", "associated", "effective holding", "percentage of holding", "long-term investment", "long term investment")):
                continue

            extracted = extract_holdings_from_page(page_text, symbol, company_name, norm_to_symbol)
            for item in extracted:
                key = normalize_name(item["name"])
                if key not in merged:
                    merged[key] = item
                elif merged[key]["listed_symbol"] is None and item["listed_symbol"]:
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

    companies_output = {}
    companies_with_subsidiaries = 0
    total_entities_extracted = 0

    for idx, comp in enumerate(kse100, start=1):
        sym = comp["symbol"]
        comp_name = comp["company_name"]
        print(f"[{idx}/{len(kse100)}] Processing {sym} - {comp_name}...")

        candidates = fetch_company_annual_pdfs(sym, comp_name)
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

        print(f"   Found {len(candidates)} annual report PDFs (latest: {candidates[0]['url']})")
        best_holdings = []
        used_pdf = candidates[0]["url"]
        used_period = ""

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

import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

import fitz  # PyMuPDF
import requests
import urllib3
from bs4 import BeautifulSoup

# Many Pakistani AMC websites have misconfigured intermediate SSL certificates
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}

# Major Pakistani AMCs representing >90% of PSX equity mutual fund AUM
AMC_SOURCES = [
    {"amc": "NBP Funds", "url": "https://www.nbpfunds.com/type/fund-manager-reports/"},
    {"amc": "UBL Funds", "url": "https://www.ublfunds.com.pk/download/performance-reports/"},
    {"amc": "MCB Funds", "url": "https://www.mcbfunds.com/downloads-2-2/fund-managers-reports/"},
    {"amc": "Alhamra Islamic (MCB)", "url": "https://alhamra.mcbfunds.com/downloads/fund-managers-reports/"},
    {"amc": "HBL Asset Management", "url": "https://hblasset.com/downloadcategories/fund-manager-report/"},
    {"amc": "ABL Funds", "url": "https://ablfunds.com/type/fund-manager-reports"},
    {"amc": "Alfalah Investments", "url": "https://alfalahamc.com/downloads/fund-manager-reports/"},
    {"amc": "AL Habib Funds", "url": "https://alhabibfunds.com/fmr"},
    {"amc": "Atlas Asset Management", "url": "https://www.atlasfunds.com.pk/downloads/fmr/"},
    {"amc": "AKD Investment Management", "url": "https://www.akdinvestment.com/Home/FundManagerReports"},
    {"amc": "Al Meezan Investments", "url": "https://www.almeezangroup.com/investor-education/fund-managers-report/"},
    {"amc": "Faysal Funds", "url": "https://www.faysalfunds.com/"},
]


def normalize_company_name(name: str) -> str:
    """Normalizes legal company names for reliable PSX ticker matching."""
    name = name.lower()
    name = re.sub(r"\(.*?\)", "", name)  # Remove parentheticals like (Pvt) or XD
    replacements = [
        "limited", "ltd.", "ltd", "corporation", "corp.", "corp",
        "company", "co.", "pakistan", "industries", "mills",
        "holdings", "enterprises", "the ", "&", "and", ".", ","
    ]
    for word in replacements:
        name = name.replace(word, " ")
    return re.sub(r"\s+", " ", name).strip()


def fetch_psx_symbol_map() -> dict:
    """
    Fetches live PSX listed company names & tickers from PSX Data Portal
    so legal names in PDFs (e.g., 'Meezan Bank Limited') map to 'MEBL'.
    """
    symbol_map = {}
    try:
        resp = requests.get("https://dps.psx.com.pk/market-watch", headers=HEADERS, timeout=25, verify=False)
        soup = BeautifulSoup(resp.text, "html.parser")
        for row in soup.select("table tbody tr"):
            cols = [c.get_text(" ", strip=True) for c in row.find_all("td")]
            if len(cols) >= 2:
                ticker = cols[0].split()[0].strip().upper()
                full_name = cols[1].strip()
                if ticker.isalnum() and len(ticker) <= 10 and full_name:
                    norm = normalize_company_name(full_name)
                    symbol_map[norm] = {"symbol": ticker, "company_name": full_name}
    except Exception as e:
        print(f"[WARN] Could not fetch live PSX symbol map: {e}")
    return symbol_map


def match_ticker(raw_company_name: str, symbol_map: dict) -> tuple[str, str]:
    """Matches an extracted FMR company name to its PSX ticker."""
    norm = normalize_company_name(raw_company_name)
    if norm in symbol_map:
        return symbol_map[norm]["symbol"], symbol_map[norm]["company_name"]

    # Partial token overlap fallback
    raw_tokens = set(norm.split())
    if len(raw_tokens) >= 2:
        for known_norm, meta in symbol_map.items():
            known_tokens = set(known_norm.split())
            if raw_tokens.issubset(known_tokens) or known_tokens.issubset(raw_tokens):
                return meta["symbol"], meta["company_name"]

    return "UNKNOWN", raw_company_name.strip()


def discover_latest_fmr_pdfs(amc_name: str, page_url: str, max_pdfs: int = 4) -> list[str]:
    """Finds the most recent FMR PDF links on an AMC's downloads page without downloading them."""
    pdf_urls = []
    try:
        resp = requests.get(page_url, headers=HEADERS, timeout=25, verify=False)
        html = resp.text
        soup = BeautifulSoup(html, "html.parser")

        candidates = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            text = a.get_text(" ", strip=True).lower()
            if ".pdf" in href.lower():
                full_url = urljoin(page_url, href)
                # Filter out non-FMR files (e.g., offering documents, financial statements)
                if any(k in full_url.lower() or k in text for k in ["fmr", "fund-manager", "fund_manager", "performance", "conventional", "islamic", "equity", "stock"]):
                    candidates.append(full_url)

        # Fallback regex for JS-rendered links
        if not candidates:
            raw_links = re.findall(r'https?://[^\s"\'<>]+?\.pdf', html, re.I)
            candidates = [u for u in raw_links if any(k in u.lower() for k in ["fmr", "report", "2026", "2025"])]

        # Deduplicate preserving top-of-page order (AMCs list newest reports first)
        seen = set()
        for url in candidates:
            if url not in seen:
                seen.add(url)
                pdf_urls.append(url)
            if len(pdf_urls) >= max_pdfs:
                break
    except Exception as e:
        print(f"[WARN] Failed crawling {amc_name}: {e}")

    return pdf_urls


def parse_fund_size_pkr(text: str) -> float:
    """Extracts Fund Size / Net Assets in PKR (handles both 'million' and 'Crore' units)."""
    m_million = re.search(r"(?:Fund Size|Net Assets)[^\d]{0,25}(?:Rs\.?|PKR)?\s*([\d,\.]+)\s*(?:mn|million)", text, re.I)
    if m_million:
        return float(m_million.group(1).replace(",", "")) * 1_000_000

    m_crore = re.search(r"(?:Fund Size|Net Assets)[^\d]{0,25}(?:Rs\.?|PKR)?\s*([\d,\.]+)\s*crore", text, re.I)
    if m_crore:
        return float(m_crore.group(1).replace(",", "")) * 10_000_000

    return 0.0


def extract_fund_name(page_text: str, amc_name: str) -> str:
    """Extracts the specific mutual fund name from the top lines of an FMR page."""
    lines = [ln.strip() for ln in page_text.splitlines() if ln.strip()]
    for line in lines[:12]:
        if re.search(r"\b(Fund|ETF|Plan|Scheme)\b", line, re.I) and len(line) < 95:
            if not any(skip in line.lower() for skip in ["fund manager", "monthly report", "objective", "benchmark"]):
                return re.sub(r"\s+", " ", line)
    return f"{amc_name} Equity Fund"


def parse_pdf_in_memory(pdf_url: str, amc_name: str, symbol_map: dict) -> list[dict]:
    """
    Streams a PDF into RAM and parses equity holdings page-by-page.
    Nothing is written to disk.
    """
    extracted_funds = []
    try:
        resp = requests.get(pdf_url, headers=HEADERS, timeout=35, verify=False)
        resp.raise_for_status()
        if b"%PDF" not in resp.content[:1024]:
            return []

        doc = fitz.open(stream=resp.content, filetype="pdf")
        for page_num in range(len(doc)):
            page_text = doc[page_num].get_text("text")

            # Only process pages containing Top 10 Equity Holdings
            header_match = re.search(
                r"Top\s+(?:Ten|10)\s+(?:Equity\s+|Stock\s+)?Holdings",
                page_text,
                re.I
            )
            if not header_match:
                continue

            fund_name = extract_fund_name(page_text, amc_name)
            fund_size_pkr = parse_fund_size_pkr(page_text)
            is_shariah = bool(re.search(r"\b(Islamic|Shariah|Meezan|Alhamra|Al-Ameen)\b", fund_name + " " + amc_name, re.I))

            # Slice text immediately following the Top Ten Holdings heading
            section_text = page_text[header_match.end(): header_match.end() + 1800]

            # Match rows like: "Meezan Bank Limited   14.25%" or "14.25%   Meezan Bank Limited"
            pattern_name_first = re.findall(
                r"([A-Za-z][A-Za-z0-9\s\(\)\.\-&',]{3,65}?)\s+(\d{1,2}\.\d{1,2})\s*%",
                section_text
            )
            pattern_pct_first = re.findall(
                r"(\d{1,2}\.\d{1,2})\s*%\s+([A-Za-z][A-Za-z0-9\s\(\)\.\-&',]{3,65}?)(?:\n|$)",
                section_text
            )

            raw_pairs = [(n, p) for n, p in pattern_name_first] if len(pattern_name_first) >= len(pattern_pct_first) else [(n, p) for p, n in pattern_pct_first]

            holdings = []
            seen_companies = set()
            for raw_name, pct_str in raw_pairs:
                clean_name = re.sub(r"\s+", " ", raw_name).strip(" -–:•\t\n")
                weight_pct = float(pct_str)

                # Filter out non-company table headers/footers and unrealistic weights
                if weight_pct <= 0 or weight_pct > 35 or len(clean_name) < 4:
                    continue
                if any(bad in clean_name.lower() for bad in ["total", "asset", "cash", "bank balance", "sukuk", "t-bill", "pib", "others", "sector"]):
                    continue
                if clean_name.lower() in seen_companies:
                    continue

                seen_companies.add(clean_name.lower())
                ticker, official_name = match_ticker(clean_name, symbol_map)
                est_value_pkr = round(fund_size_pkr * (weight_pct / 100.0), 2) if fund_size_pkr > 0 else 0.0

                holdings.append({
                    "symbol": ticker,
                    "company_name": official_name,
                    "weight_pct": weight_pct,
                    "est_value_pkr": est_value_pkr,
                })

                if len(holdings) >= 10:
                    break

            if holdings:
                extracted_funds.append({
                    "amc": amc_name,
                    "fund_name": fund_name,
                    "is_shariah": is_shariah,
                    "fund_size_pkr": fund_size_pkr,
                    "source_pdf": pdf_url,
                    "holdings": holdings,
                })

        doc.close()
    except Exception as e:
        print(f"[WARN] Error parsing PDF {pdf_url}: {e}")

    return extracted_funds


def build_stock_centric_index(all_funds: list[dict]) -> dict:
    """Inverts Fund -> Stocks into Stock Ticker -> Mutual Funds for your Android app."""
    stocks_index = {}
    seen_fund_stock = set()

    for fund in all_funds:
        for h in fund["holdings"]:
            key = h["symbol"] if h["symbol"] != "UNKNOWN" else h["company_name"]
            dedup_id = f"{fund['amc']}::{fund['fund_name']}::{key}"
            if dedup_id in seen_fund_stock:
                continue
            seen_fund_stock.add(dedup_id)

            if key not in stocks_index:
                stocks_index[key] = {
                    "symbol": h["symbol"],
                    "company_name": h["company_name"],
                    "total_funds_holding": 0,
                    "total_est_value_pkr": 0.0,
                    "funds": [],
                }

            stocks_index[key]["funds"].append({
                "amc": fund["amc"],
                "fund_name": fund["fund_name"],
                "is_shariah": fund["is_shariah"],
                "portfolio_weight_pct": h["weight_pct"],
                "fund_size_pkr": fund["fund_size_pkr"],
                "est_value_pkr": h["est_value_pkr"],
            })
            stocks_index[key]["total_funds_holding"] += 1
            stocks_index[key]["total_est_value_pkr"] = round(
                stocks_index[key]["total_est_value_pkr"] + h["est_value_pkr"], 2
            )

    # Sort each stock's holders by estimated PKR exposure descending
    for stock in stocks_index.values():
        stock["funds"].sort(key=lambda x: (x["est_value_pkr"], x["portfolio_weight_pct"]), reverse=True)

    return dict(sorted(stocks_index.items(), key=lambda item: item[1]["total_funds_holding"], reverse=True))


def main():
    print("1. Fetching live PSX symbol lookup table...")
    symbol_map = fetch_psx_symbol_map()
    print(f"   Loaded {len(symbol_map)} PSX tickers.")

    all_funds = []
    for source in AMC_SOURCES:
        amc = source["amc"]
        print(f"2. Discovering FMR PDFs for {amc}...")
        pdf_urls = discover_latest_fmr_pdfs(amc, source["url"], max_pdfs=3)
        for pdf_url in pdf_urls:
            print(f"   Streaming in-memory: {pdf_url}")
            funds = parse_pdf_in_memory(pdf_url, amc, symbol_map)
            all_funds.extend(funds)

    stocks_index = build_stock_centric_index(all_funds)

    os.makedirs("data", exist_ok=True)
    output_payload = {
        "last_updated_utc": datetime.now(timezone.utc).isoformat(),
        "total_equity_funds_parsed": len(all_funds),
        "total_stocks_covered": len(stocks_index),
        "stocks": stocks_index,
    }

    output_path = "data/fund_holdings.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, indent=2, ensure_ascii=False)

    print(f"Done! Extracted {len(all_funds)} funds covering {len(stocks_index)} stocks -> {output_path}")


if __name__ == "__main__":
    main()

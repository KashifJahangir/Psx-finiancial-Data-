import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

import fitz  # PyMuPDF
import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}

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

OFFICIAL_NAMES = {
    "OGDC": "Oil & Gas Development Company Limited",
    "PPL": "Pakistan Petroleum Limited",
    "PSO": "Pakistan State Oil Company Limited",
    "POL": "Pakistan Oilfields Limited",
    "MARI": "Mari Energies Limited",
    "APL": "Attock Petroleum Limited",
    "ATRL": "Attock Refinery Limited",
    "NRL": "National Refinery Limited",
    "PRL": "Pakistan Refinery Limited",
    "CNERGY": "Cynergyico PK Limited",
    "HUBC": "The Hub Power Company Limited",
    "KEL": "K-Electric Limited",
    "SNGP": "Sui Northern Gas Pipelines Limited",
    "SSGC": "Sui Southern Gas Company Limited",
    "FFC": "Fauji Fertilizer Company Limited",
    "EFERT": "Engro Fertilizers Limited",
    "ENGROH": "Engro Holdings Limited",
    "FATIMA": "Fatima Fertilizer Company Limited",
    "MEBL": "Meezan Bank Limited",
    "UBL": "United Bank Limited",
    "HBL": "Habib Bank Limited",
    "MCB": "MCB Bank Limited",
    "NBP": "National Bank of Pakistan",
    "BAFL": "Bank Alfalah Limited",
    "BAHL": "Bank AL Habib Limited",
    "FABL": "Faysal Bank Limited",
    "AKBL": "Askari Bank Limited",
    "BOP": "The Bank of Punjab",
    "LUCK": "Lucky Cement Limited",
    "MLCF": "Maple Leaf Cement Factory Limited",
    "DGKC": "D.G. Khan Cement Company Limited",
    "CHCC": "Cherat Cement Company Limited",
    "FCCL": "Fauji Cement Company Limited",
    "PIOC": "Pioneer Cement Limited",
    "KOHC": "Kohat Cement Company Limited",
    "SYS": "Systems Limited",
    "TRG": "TRG Pakistan Limited",
    "NETSOL": "NetSol Technologies Limited",
    "AVN": "Avanceon Limited",
    "AIRLINK": "Air Link Communication Limited",
    "ILP": "Interloop Limited",
    "NML": "Nishat Mills Limited",
    "NCL": "Nishat (Chunian) Limited",
    "KTML": "Kohinoor Textile Mills Limited",
    "GATM": "Gul Ahmed Textile Mills Limited",
    "INDU": "Indus Motor Company Limited",
    "MTL": "Millat Tractors Limited",
    "SAZEW": "Sazgar Engineering Works Limited",
    "GAL": "Ghandhara Automobiles Limited",
    "GHNI": "Ghandhara Industries Limited",
    "SEARL": "The Searle Company Limited",
    "GLAXO": "GlaxoSmithKline Pakistan Limited",
    "FEROZ": "Ferozsons Laboratories Limited",
    "HINOON": "Highnoon Laboratories Limited",
    "AGP": "AGP Limited",
    "BFBIO": "BF Biosciences Limited",
    "AICL": "Adamjee Insurance Company Limited",
    "PAKRI": "Pakistan Reinsurance Company Limited",
    "GCIL": "Ghani Chemical Industries Limited",
    "ISL": "International Steels Limited",
    "INIL": "International Industries Limited",
    "MUGHAL": "Mughal Iron & Steel Industries Limited",
    "PAEL": "Pak Elektron Limited",
    "TPLT": "TPL Trakker Limited",
    "TPLP": "TPL Properties Limited",
    "TPL": "TPL Corp Limited",
    "TPLI": "TPL Insurance Limited",
    "TPLRF1": "TPL REIT Fund I",
}

COMPANY_ALIASES = {
    "mari petroleum": "MARI",
    "mari energies": "MARI",
    "engro holdings": "ENGROH",
    "engro corporation": "ENGROH",
    "engro corp": "ENGROH",
    "hub power": "HUBC",
    "oil gas development": "OGDC",
    "oil gas dev": "OGDC",
    "pakistan petroleum": "PPL",
    "pak petroleum": "PPL",
    "pakistan state oil": "PSO",
    "pak state oil": "PSO",
    "pakistan oilfields": "POL",
    "pak oilfields": "POL",
    "attock petroleum": "APL",
    "fauji fertilizer": "FFC",
    "fauji fert": "FFC",
    "fauji fertilizer bin qasim": "FFC",
    "engro fertilizers": "EFERT",
    "engro fert": "EFERT",
    "fatima fertilizer": "FATIMA",
    "meezan bank": "MEBL",
    "united bank": "UBL",
    "habib bank": "HBL",
    "mcb bank": "MCB",
    "national bank of pakistan": "NBP",
    "national bank": "NBP",
    "bank al falah": "BAFL",
    "bank alfalah": "BAFL",
    "bank al habib": "BAHL",
    "faysal bank": "FABL",
    "askari bank": "AKBL",
    "bank of punjab": "BOP",
    "lucky cement": "LUCK",
    "maple leaf cement": "MLCF",
    "maple leaf": "MLCF",
    "d g khan cement": "DGKC",
    "dg khan cement": "DGKC",
    "cherat cement": "CHCC",
    "fauji cement": "FCCL",
    "pioneer cement": "PIOC",
    "kohat cement": "KOHC",
    "systems": "SYS",
    "trg pakistan": "TRG",
    "air link communication": "AIRLINK",
    "sui northern gas pipelines": "SNGP",
    "sui northern gas": "SNGP",
    "sui southern gas": "SSGC",
    "attock refinery": "ATRL",
    "national refinery": "NRL",
    "pakistan refinery": "PRL",
    "cynergyico pk": "CNERGY",
    "k electric": "KEL",
    "nishat mills": "NML",
    "nishat chunian": "NCL",
    "kohinoor textile": "KTML",
    "gul ahmed textile": "GATM",
    "interloop": "ILP",
    "indus motor": "INDU",
    "millat tractors": "MTL",
    "sazgar engineering": "SAZEW",
    "ferozsons laboratories": "FEROZ",
    "glaxosmithkline": "GLAXO",
    "searle": "SEARL",
    "highnoon laboratories": "HINOON",
    "bf biosciences": "BFBIO",
    "adamjee insurance": "AICL",
    "pakistan reinsurance": "PAKRI",
    "ghani chemical": "GCIL",
    "international steels": "ISL",
    "international industries": "INIL",
    "mughal iron steel": "MUGHAL",
    "pak elektron": "PAEL",
    "tpl trakker": "TPLT",
    "tpl properties": "TPLP",
    "tpl corp": "TPL",
    "tpl life insurance": "TPLI",
    "tpl insurance": "TPLI",
    "tpl reit fund i": "TPLRF1",
}


def normalize_company_name(name: str) -> str:
    name = name.lower()
    name = re.sub(r"^.*?\b20\d{2}\b\s*", "", name)
    name = re.sub(r"\(.*?\)", " ", name)
    replacements = [
        "limited", "ltd.", "ltd", "corporation", "corp.", "corp",
        "company", "co.", "industries", "mills", "factory",
        "holdings", "enterprises", "the ", "&", "and", ".", ",", "-", "/"
    ]
    for word in replacements:
        name = name.replace(word, " ")
    return re.sub(r"\s+", " ", name).strip()


def fetch_psx_symbol_map() -> tuple[dict, dict]:
    norm_to_symbol = dict(COMPANY_ALIASES)
    symbol_to_name = dict(OFFICIAL_NAMES)

    try:
        resp = requests.get("https://dps.psx.com.pk/symbols", headers=HEADERS, timeout=25, verify=False)
        data = resp.json()
        for item in data:
            if item.get("isDebt"):
                continue
            sym = item.get("symbol", "").strip().upper()
            comp_name = item.get("name", "").strip()
            if sym and comp_name and "-" not in sym:
                symbol_to_name.setdefault(sym, comp_name)
                norm = normalize_company_name(comp_name)
                if norm:
                    norm_to_symbol[norm] = sym
    except Exception as e:
        print(f"[WARN] Using built-in PSX symbol map (endpoint fallback): {e}")

    return norm_to_symbol, symbol_to_name


def match_ticker(raw_text: str, norm_to_symbol: dict, symbol_to_name: dict) -> tuple[str | None, str]:
    cleaned_raw = re.sub(r"\s+", " ", raw_text).strip()

    upper_token = cleaned_raw.upper()
    if upper_token in symbol_to_name:
        return upper_token, symbol_to_name[upper_token]

    norm = normalize_company_name(cleaned_raw)
    if not norm or len(norm) < 3:
        return None, ""

    if norm in norm_to_symbol:
        sym = norm_to_symbol[norm]
        return sym, symbol_to_name.get(sym, cleaned_raw)

    for known_norm, sym in sorted(norm_to_symbol.items(), key=lambda x: len(x[0]), reverse=True):
        if len(known_norm) >= 6 and (norm == known_norm or norm.endswith(" " + known_norm)):
            return sym, symbol_to_name.get(sym, cleaned_raw)

    return None, ""


def discover_latest_fmr_pdfs(amc_name: str, page_url: str, max_pdfs: int = 2) -> list[str]:
    pdf_urls = []
    report_keywords = [
        "fmr", "fund-manager", "fund_manager", "performance", "report",
        "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
        "2025", "2026"
    ]
    exclude_keywords = ["offering", "trust-deed", "financial-statement", "annual", "half-yearly", "proxy"]

    try:
        resp = requests.get(page_url, headers=HEADERS, timeout=25, verify=False)
        soup = BeautifulSoup(resp.text, "lxml")

        candidates = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            text = a.get_text(" ", strip=True).lower()
            if ".pdf" in href.lower():
                full_url = urljoin(page_url, href)
                combined = (full_url + " " + text).lower()
                if any(ex in combined for ex in exclude_keywords):
                    continue
                if any(k in combined for k in report_keywords):
                    candidates.append(full_url)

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
    m_mn = re.search(
        r"(?:Fund Size|Net Assets)[^\d]{0,45}?(?:Rs\.?|PKR)?\s*([\d,\.]+)\s*(?:mn|million)?",
        text,
        re.I
    )
    if m_mn:
        val = float(m_mn.group(1).replace(",", ""))
        snippet = text[m_mn.start(): m_mn.end() + 15].lower()
        if "billion" in snippet or " bn" in snippet:
            return round(val * 1_000_000_000, 2)
        if "crore" in snippet:
            return round(val * 10_000_000, 2)
        if val > 10:
            return round(val * 1_000_000, 2)
    return 0.0


def extract_fund_name(page_text: str, amc_name: str) -> str:
    bad_phrases = [
        "fund manager", "fund management", "asset management", "investment management",
        "monthly report", "objective", "benchmark", "fund type",
        "open end", "closed end", "scheme", "category", "risk profile"
    ]
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in page_text.splitlines() if ln.strip()]
    header_blob = " ".join(lines[:18])

    for line in lines[:15]:
        if re.search(r"\b(Fund|ETF|Plan)\b", line, re.I) and 6 <= len(line) <= 85:
            if not any(bad in line.lower() for bad in bad_phrases):
                if re.search(r"\s*-\s*NBP ISLAMIC$", line, flags=re.I):
                    plan_match = re.search(r"\bPlan\s*[-–]?\s*(I{1,3}|IV|V|[1-5])\b", header_blob, re.I)
                    suffix = f" ({plan_match.group(0).strip()})" if plan_match else ""
                    line = re.sub(r"\s*-\s*NBP ISLAMIC$", suffix, line, flags=re.I)
                return f"ABL {line}" if amc_name == "ABL Funds" and line == "Stock Fund" else line

    return f"{amc_name} Equity Fund"


def parse_pdf_in_memory(pdf_url: str, amc_name: str, norm_to_symbol: dict, symbol_to_name: dict) -> list[dict]:
    extracted_funds = []
    try:
        resp = requests.get(pdf_url, headers=HEADERS, timeout=35, verify=False)
        resp.raise_for_status()
        if b"%PDF" not in resp.content[:1024]:
            return []

        doc = fitz.open(stream=resp.content, filetype="pdf")
        seen_names_in_pdf = {}

        for page_num in range(len(doc)):
            page_text = doc[page_num].get_text("text")

            header_match = re.search(
                r"Top\s+(?:Ten|10)\s+(?:Equity\s+|Stock\s+|Scrip\s+|Script\s+)?Holdings",
                page_text,
                re.I
            )
            if not header_match:
                continue

            fund_name = extract_fund_name(page_text, amc_name)
            seen_names_in_pdf[fund_name] = seen_names_in_pdf.get(fund_name, 0) + 1
            if seen_names_in_pdf[fund_name] > 1:
                fund_name = f"{fund_name} (Plan {seen_names_in_pdf[fund_name]})"

            fund_size_pkr = parse_fund_size_pkr(page_text)
            is_shariah = bool(re.search(r"\b(Islamic|Shariah|Meezan|Alhamra|Al-Ameen)\b", fund_name + " " + amc_name, re.I))

            section_text = page_text[header_match.end(): header_match.end() + 1200]

            pattern_name_first = re.findall(
                r"([A-Za-z][A-Za-z0-9\s\(\)\.\-&',]{1,65}?)\s+(\d{1,2}\.\d{1,2})\s*%?(?:\s|\n|$)",
                section_text
            )
            pattern_pct_first = re.findall(
                r"(\d{1,2}\.\d{1,2})\s*%\s+([A-Za-z][A-Za-z0-9\s\(\)\.\-&',]{1,65}?)(?:\n|$)",
                section_text
            )

            raw_pairs = [(n, p) for n, p in pattern_name_first] if pattern_name_first else [(n, p) for p, n in pattern_pct_first]

            holdings = []
            seen_symbols = set()
            for raw_name, pct_str in raw_pairs:
                weight_pct = float(pct_str)
                if weight_pct <= 0 or weight_pct > 30:
                    continue

                ticker, official_name = match_ticker(raw_name, norm_to_symbol, symbol_to_name)
                if not ticker or ticker in seen_symbols:
                    continue

                seen_symbols.add(ticker)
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


def build_stock_centric_index(all_funds: list[dict]) -> tuple[dict, int]:
    stocks_index = {}
    seen_fund_pages = set()

    for fund in all_funds:
        fund_uid = f"{fund['amc']}::{fund['fund_name']}"
        if fund_uid in seen_fund_pages:
            continue
        seen_fund_pages.add(fund_uid)

        for h in fund["holdings"]:
            sym = h["symbol"]
            if sym not in stocks_index:
                stocks_index[sym] = {
                    "symbol": sym,
                    "company_name": h["company_name"],
                    "total_funds_holding": 0,
                    "total_est_value_pkr": 0.0,
                    "funds": [],
                }

            stocks_index[sym]["funds"].append({
                "amc": fund["amc"],
                "fund_name": fund["fund_name"],
                "is_shariah": fund["is_shariah"],
                "portfolio_weight_pct": h["weight_pct"],
                "fund_size_pkr": fund["fund_size_pkr"],
                "est_value_pkr": h["est_value_pkr"],
            })
            stocks_index[sym]["total_funds_holding"] += 1
            stocks_index[sym]["total_est_value_pkr"] = round(
                stocks_index[sym]["total_est_value_pkr"] + h["est_value_pkr"], 2
            )

    for stock in stocks_index.values():
        stock["funds"].sort(key=lambda x: (x["est_value_pkr"], x["portfolio_weight_pct"]), reverse=True)

    sorted_index = dict(sorted(stocks_index.items(), key=lambda item: item[1]["total_funds_holding"], reverse=True))
    return sorted_index, len(seen_fund_pages)


def main():
    print("1. Loading PSX symbols & official names...")
    norm_to_symbol, symbol_to_name = fetch_psx_symbol_map()
    print(f"   Loaded {len(symbol_to_name)} PSX symbols.")

    all_funds = []
    for source in AMC_SOURCES:
        amc = source["amc"]
        print(f"2. Discovering latest FMR PDFs for {amc}...")
        pdf_urls = discover_latest_fmr_pdfs(amc, source["url"], max_pdfs=2)
        for pdf_url in pdf_urls:
            print(f"   Streaming in-memory: {pdf_url}")
            funds = parse_pdf_in_memory(pdf_url, amc, norm_to_symbol, symbol_to_name)
            all_funds.extend(funds)

    stocks_index, unique_fund_count = build_stock_centric_index(all_funds)

    os.makedirs("data", exist_ok=True)
    output_payload = {
        "last_updated_utc": datetime.now(timezone.utc).isoformat(),
        "total_equity_funds_parsed": unique_fund_count,
        "total_stocks_covered": len(stocks_index),
        "stocks": stocks_index,
    }

    with open("data/fund_holdings.json", "w", encoding="utf-8") as f:
        json.dump(output_payload, f, indent=2, ensure_ascii=False)

    print(f"Done! Parsed {unique_fund_count} unique equity funds across {len(stocks_index)} verified PSX tickers.")


if __name__ == "__main__":
    main()

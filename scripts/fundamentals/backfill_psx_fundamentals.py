import argparse
import json
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

PKT = timezone(timedelta(hours=5))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

KNOWN_HISTORICAL_TICKERS = {
    "FFBL": {"name": "Fauji Fertilizer Bin Qasim Limited (Merged into FFC)", "sector": "Fertilizer", "delisted_date": "2024-12-31"},
    "BYCO": {"name": "Byco Petroleum Pakistan Limited (Renamed CNERGY)", "sector": "Refinery", "delisted_date": "2021-11-15"},
    "HASCOL": {"name": "Hascol Petroleum Limited", "sector": "Oil & Gas Marketing Companies", "delisted_date": None},
    "SHELL": {"name": "Shell Pakistan Limited (Renamed WAFI)", "sector": "Oil & Gas Marketing Companies", "delisted_date": "2025-01-15"},
    "KTML": {"name": "Kohinoor Textile Mills Limited", "sector": "Textile Composite", "delisted_date": None},
    "NML": {"name": "Nishat Mills Limited", "sector": "Textile Composite", "delisted_date": None},
    "NCL": {"name": "Nishat (Chunian) Limited", "sector": "Textile Composite", "delisted_date": None},
    "ASTL": {"name": "Amreli Steels Limited", "sector": "Engineering", "delisted_date": None},
    "MUGHAL": {"name": "Mughal Iron & Steel Industries Limited", "sector": "Engineering", "delisted_date": None},
    "ISL": {"name": "International Steels Limited", "sector": "Engineering", "delisted_date": None},
    "INIL": {"name": "International Industries Limited", "sector": "Engineering", "delisted_date": None},
    "EPCL": {"name": "Engro Polymer & Chemicals Limited", "sector": "Chemical", "delisted_date": None},
    "LOTCHEM": {"name": "Lotte Chemical Pakistan Limited", "sector": "Chemical", "delisted_date": None},
    "KAPCO": {"name": "Kot Addu Power Company Limited", "sector": "Power Generation & Distribution", "delisted_date": None},
    "NPL": {"name": "Nishat Power Limited", "sector": "Power Generation & Distribution", "delisted_date": None},
    "NCPL": {"name": "Nishat Chunian Power Limited", "sector": "Power Generation & Distribution", "delisted_date": None},
    "SPWL": {"name": "Saif Power Limited", "sector": "Power Generation & Distribution", "delisted_date": None},
    "LPL": {"name": "Lalpir Power Limited", "sector": "Power Generation & Distribution", "delisted_date": None},
    "PKGS": {"name": "Packages Limited", "sector": "Paper & Board", "delisted_date": None},
    "CHCC": {"name": "Cherat Cement Company Limited", "sector": "Cement", "delisted_date": None},
    "PIOC": {"name": "Pioneer Cement Limited", "sector": "Cement", "delisted_date": None},
    "DGKC": {"name": "D.G. Khan Cement Company Limited", "sector": "Cement", "delisted_date": None},
    "MLCF": {"name": "Maple Leaf Cement Factory Limited", "sector": "Cement", "delisted_date": None},
    "KOHC": {"name": "Kohat Cement Company Limited", "sector": "Cement", "delisted_date": None},
    "FCCL": {"name": "Fauji Cement Company Limited", "sector": "Cement", "delisted_date": None},
    "PAEL": {"name": "Pak Elektron Limited", "sector": "Cable & Electrical Goods", "delisted_date": None},
    "GHNI": {"name": "Ghandhara Industries Limited", "sector": "Automobile Assembler", "delisted_date": None},
    "HCAR": {"name": "Honda Atlas Cars (Pakistan) Limited", "sector": "Automobile Assembler", "delisted_date": None},
    "INDU": {"name": "Indus Motor Company Limited", "sector": "Automobile Assembler", "delisted_date": None},
    "PSMC": {"name": "Pak Suzuki Motor Company Limited (Delisted)", "sector": "Automobile Assembler", "delisted_date": "2024-04-26"},
}


def create_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=1,
        connect=1,
        read=1,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=12, pool_maxsize=12)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)
    return s


SESSION = create_session()
STATE_LOCK = threading.Lock()
SA_CONSECUTIVE_BLOCKS = 0
SA_BLOCKED = False


def safe_get(url: str, timeout: tuple[int, int] = (6, 12)) -> tuple[requests.Response | None, int]:
    try:
        r = SESSION.get(url, headers=HEADERS, timeout=timeout, verify=False)
        return (r if r.status_code == 200 else None), r.status_code
    except Exception:
        return None, 0


def parse_num(raw: str | float | int | None) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    txt = str(raw).strip()
    if not txt or txt in ("-", "—", "N/A", "n/a", "null", "None"):
        return None
    neg = txt.startswith("(") and txt.endswith(")")
    txt = txt.strip("()").replace(",", "").replace("%", "").replace("PKR", "").replace("Rs.", "").strip()
    mult = 1.0
    if txt.endswith("T"):
        mult, txt = 1e12, txt[:-1]
    elif txt.endswith("B"):
        mult, txt = 1e9, txt[:-1]
    elif txt.endswith("M"):
        mult, txt = 1e6, txt[:-1]
    elif txt.endswith("K"):
        mult, txt = 1e3, txt[:-1]
    try:
        val = float(txt) * mult
        return -val if neg else val
    except ValueError:
        return None


def standardize_date(raw: str | None) -> str | None:
    if not raw:
        return None
    txt = re.sub(r"\s+", " ", str(raw)).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt):
        return txt
    formats = (
        "%b %d, %Y", "%B %d, %Y", "%d-%b-%Y", "%d %b %Y", "%d %B %Y",
        "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%d-%m-%Y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(txt, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def prev_business_day(date_str: str, offset_days: int = 1) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    remaining = offset_days
    while remaining > 0:
        dt -= timedelta(days=1)
        if dt.weekday() < 5:
            remaining -= 1
    return dt.strftime("%Y-%m-%d")


def detect_schema_keys(records: list[dict]) -> dict[str, str]:
    sample_keys = set()
    for r in records[:25]:
        sample_keys.update(r.keys())

    use_camel = any(
        k in sample_keys
        for k in ("incomeStatementQuarterly", "balanceSheetQuarterly", "totalShares", "freeFloat", "marketCap000s")
    )
    if use_camel:
        return {
            "market_cap_000s": "marketCap000s",
            "total_shares": "totalShares",
            "free_float": "freeFloat",
            "free_float_pct": "freeFloatPct",
            "quarterly": "quarterly",
            "income_statement_quarterly": "incomeStatementQuarterly",
            "balance_sheet_quarterly": "balanceSheetQuarterly",
            "cash_flow_quarterly": "cashFlowQuarterly",
            "ratios_quarterly": "ratiosQuarterly",
            "dividends": "dividendDetails" if "dividendDetails" in sample_keys else "dividends",
            "payouts": "payouts",
            "sa_company": "saCompany" if "saCompany" in sample_keys else "sa_company",
        }
    return {
        "market_cap_000s": "market_cap_000s",
        "total_shares": "total_shares",
        "free_float": "free_float",
        "free_float_pct": "free_float_pct",
        "quarterly": "quarterly",
        "income_statement_quarterly": "income_statement_quarterly",
        "balance_sheet_quarterly": "balance_sheet_quarterly",
        "cash_flow_quarterly": "cash_flow_quarterly",
        "ratios_quarterly": "ratios_quarterly",
        "dividends": "dividends",
        "payouts": "payouts",
        "sa_company": "sa_company",
    }


def parse_stockanalysis_table(html: str, max_quarters: int = 24) -> dict[str, dict[str, float]]:
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table")
    if not table:
        return {}

    headers = []
    thead = table.find("thead")
    if thead:
        headers = [th.get_text(" ", strip=True) for th in thead.find_all("th")]
    if len(headers) < 2:
        return {}

    q_cols: list[tuple[int, str]] = []
    for idx, h in enumerate(headers[1:], start=1):
        clean_h = h.strip()
        if not clean_h or clean_h.upper() == "TTM":
            continue
        q_cols.append((idx, clean_h))
        if len(q_cols) >= max_quarters:
            break
    if not q_cols:
        return {}

    result: dict[str, dict[str, float]] = {}
    tbody = table.find("tbody") or table
    for tr in tbody.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        metric = re.sub(r"\s+", " ", cells[0].get_text(" ", strip=True)).strip()
        if not metric or metric.lower() in ("fiscal year", "period ending", "upgrade"):
            continue

        row_map: dict[str, float] = {}
        for col_idx, q_label in q_cols:
            if col_idx < len(cells):
                val = parse_num(cells[col_idx].get_text(" ", strip=True))
                if val is not None:
                    row_map[q_label] = val
        if row_map:
            result[metric] = row_map

    return result


def fetch_stockanalysis_quarterly(symbol: str) -> dict:
    global SA_CONSECUTIVE_BLOCKS, SA_BLOCKED
    if SA_BLOCKED:
        return {}

    sym_lower = symbol.lower()
    endpoints = {
        "income": f"https://stockanalysis.com/quote/psx/{sym_lower}/financials/?p=quarterly",
        "balance": f"https://stockanalysis.com/quote/psx/{sym_lower}/financials/balance-sheet/?p=quarterly",
        "cashflow": f"https://stockanalysis.com/quote/psx/{sym_lower}/financials/cash-flow-statement/?p=quarterly",
        "ratios": f"https://stockanalysis.com/quote/psx/{sym_lower}/financials/ratios/?p=quarterly",
    }

    parsed = {}
    for key, url in endpoints.items():
        if SA_BLOCKED:
            break
        resp, status = safe_get(url, timeout=(6, 12))
        if status in (429, 403):
            with STATE_LOCK:
                SA_CONSECUTIVE_BLOCKS += 1
                if SA_CONSECUTIVE_BLOCKS >= 4 and not SA_BLOCKED:
                    SA_BLOCKED = True
                    print("   [CIRCUIT BREAKER] StockAnalysis rate-limited (429/403); using PSX DPS fallback for remaining batch.")
            break
        if resp:
            with STATE_LOCK:
                SA_CONSECUTIVE_BLOCKS = 0
            tbl = parse_stockanalysis_table(resp.text, max_quarters=24)
            if tbl:
                parsed[key] = tbl
        elif status == 404:
            # Symbol not listed on StockAnalysis; skip remaining 3 tabs immediately
            break
        time.sleep(random.uniform(0.15, 0.35))

    return parsed


def build_quarterly_summary_list(inc_q: dict[str, dict[str, float]]) -> list[dict]:
    if not inc_q:
        return []

    def find_series(keywords: tuple[str, ...]) -> dict[str, float]:
        for k, v in inc_q.items():
            kl = k.lower()
            if any(kw in kl for kw in keywords):
                return v
        return {}

    rev_s = find_series(("revenue", "sales", "total revenue", "interest income"))
    gp_s = find_series(("gross profit",))
    op_s = find_series(("operating income", "ebit"))
    ni_s = find_series(("net income", "profit after tax"))
    eps_s = find_series(("eps (diluted)", "eps (basic)", "eps"))

    all_quarters = list(rev_s.keys() or ni_s.keys() or eps_s.keys())
    out = []
    for q in all_quarters[:24]:
        entry = {"period": q}
        if q in rev_s:
            entry["revenue"] = rev_s[q]
        if q in gp_s:
            entry["gross_profit"] = gp_s[q]
        if q in op_s:
            entry["operating_income"] = op_s[q]
        if q in ni_s:
            entry["net_income"] = ni_s[q]
        if q in eps_s:
            entry["eps"] = eps_s[q]
        if len(entry) > 1:
            out.append(entry)
    return out


def parse_payout_announcement(title: str, posting_date: str | None) -> dict | None:
    div_m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*\(?\s*D\s*\)?", title, re.I)
    bon_m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*\(?\s*B\s*\)?", title, re.I)
    rgt_m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*\(?\s*R\s*\)?", title, re.I)

    if not (div_m or bon_m or rgt_m or re.search(r"book\s+closure|dividend|bonus|right\s+issue", title, re.I)):
        return None

    bc_m = re.search(
        r"(?:book\s+closure|from)\s*:?\s*(\d{1,2}[-/][A-Za-z0-9]{2,3}[-/]\d{4}|\d{4}-\d{2}-\d{2})",
        title,
        re.I,
    )
    bc_start = standardize_date(bc_m.group(1)) if bc_m else None
    ex_date = prev_business_day(bc_start, 1) if bc_start else posting_date

    payout_parts = []
    if div_m:
        payout_parts.append(f"{div_m.group(1)}%(D)")
    if bon_m:
        payout_parts.append(f"{bon_m.group(1)}%(B)")
    if rgt_m:
        payout_parts.append(f"{rgt_m.group(1)}%(R)")

    return {
        "ex_date": ex_date,
        "book_closure_from": bc_start,
        "announcement_date": posting_date,
        "payout_text": " ".join(payout_parts) if payout_parts else title[:120],
        "cash_dividend_pct": float(div_m.group(1)) if div_m else 0.0,
        "bonus_pct": float(bon_m.group(1)) if bon_m else 0.0,
        "right_pct": float(rgt_m.group(1)) if rgt_m else 0.0,
        "raw_title": title.strip(),
    }


def scrape_psx_company_page(symbol: str) -> dict:
    url = f"https://dps.psx.com.pk/company/{symbol.upper()}"
    resp, _ = safe_get(url, timeout=(6, 12))
    if not resp:
        return {}

    soup = BeautifulSoup(resp.text, "lxml")
    full_text = soup.get_text("\n", strip=True)
    result: dict = {}

    m_mcap = re.search(r"Market\s+Cap\s*\(000'?s\)\s*([\d,]+(?:\.\d+)?)", full_text, re.I)
    if m_mcap:
        val = parse_num(m_mcap.group(1))
        if val and val > 0:
            result["market_cap_000s"] = val

    m_shares = re.search(r"(?:Total\s+)?Shares\s*([\d,]{5,})", full_text, re.I)
    if m_shares:
        val = parse_num(m_shares.group(1))
        if val and val > 1000:
            result["total_shares"] = val

    m_ff = re.search(r"Free\s+Float(?:\s+of\s+Shares)?\s*([\d,]{4,})", full_text, re.I)
    if m_ff:
        val = parse_num(m_ff.group(1))
        if val and val >= 0:
            result["free_float"] = val

    m_ff_pct = re.search(r"Free\s+Float\s*(?:\(%\))?\s*(\d{1,3}(?:\.\d+)?)\s*%", full_text, re.I)
    if m_ff_pct:
        pct = float(m_ff_pct.group(1))
        if 0.0 <= pct <= 100.0:
            result["free_float_pct"] = pct

    if result.get("total_shares") and result.get("free_float") and "free_float_pct" not in result:
        result["free_float_pct"] = round((result["free_float"] / result["total_shares"]) * 100.0, 2)
    elif result.get("total_shares") and result.get("free_float_pct") and "free_float" not in result:
        result["free_float"] = round(result["total_shares"] * (result["free_float_pct"] / 100.0))

    payouts = []
    for tr in soup.find_all("tr"):
        cols = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
        if len(cols) < 2:
            continue
        row_joined = " | ".join(cols)
        dt_std = standardize_date(cols[0])
        if dt_std and re.search(r"%\s*\([DBR]\)|dividend|bonus|right|book\s+closure", row_joined, re.I):
            parsed_p = parse_payout_announcement(row_joined, dt_std)
            if parsed_p:
                payouts.append(parsed_p)

    seen_p = set()
    unique_payouts = []
    for p in payouts:
        key = (p.get("ex_date"), p.get("payout_text"))
        if key not in seen_p:
            seen_p.add(key)
            unique_payouts.append(p)
    unique_payouts.sort(key=lambda x: str(x.get("ex_date") or ""), reverse=True)
    if unique_payouts:
        result["payouts"] = unique_payouts

    dps_quarters = []
    for tbl in soup.find_all("table"):
        ths = [th.get_text(" ", strip=True) for th in tbl.find_all("th")]
        if len(ths) >= 2 and any(re.match(r"^Q[1-4]\s+20\d{2}$", h) for h in ths[1:]):
            q_headers = ths[1:]
            q_buckets = {qh: {"period": qh} for qh in q_headers}
            for tr in tbl.find_all("tr")[1:]:
                tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                if len(tds) < 2:
                    continue
                label = tds[0].lower()
                field = None
                if "sale" in label or "revenue" in label:
                    field = "revenue"
                elif "profit after tax" in label or "net profit" in label:
                    field = "net_income"
                elif "eps" in label:
                    field = "eps"
                if field:
                    for idx, qh in enumerate(q_headers, start=1):
                        if idx < len(tds):
                            num = parse_num(tds[idx])
                            if num is not None:
                                q_buckets[qh][field] = num
            dps_quarters = [v for v in q_buckets.values() if len(v) > 1]
            if dps_quarters:
                break

    if dps_quarters:
        result["dps_quarterly"] = dps_quarters

    return result


def fetch_psx_screener_bulk() -> dict[str, dict]:
    resp, _ = safe_get("https://dps.psx.com.pk/screener", timeout=(6, 15))
    if not resp:
        return {}

    soup = BeautifulSoup(resp.text, "lxml")
    bulk: dict[str, dict] = {}
    table = soup.find("table")
    if not table:
        return bulk

    headers = [th.get_text(" ", strip=True).lower() for th in table.find_all("th")]
    sym_idx = next((i for i, h in enumerate(headers) if "symbol" in h), 0)
    mcap_idx = next((i for i, h in enumerate(headers) if "market cap" in h), -1)
    ff_idx = next((i for i, h in enumerate(headers) if "free float" in h), -1)

    for tr in table.find_all("tr")[1:]:
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) <= sym_idx:
            continue
        sym = re.sub(r"[^A-Z0-9]", "", tds[sym_idx].upper())
        if not sym:
            continue
        entry = {}
        if mcap_idx != -1 and mcap_idx < len(tds):
            v = parse_num(tds[mcap_idx])
            if v and v > 0:
                entry["market_cap_000s"] = v
        if ff_idx != -1 and ff_idx < len(tds):
            v = parse_num(tds[ff_idx])
            if v and v > 0:
                if v <= 100.0:
                    entry["free_float_pct"] = v
                else:
                    entry["free_float"] = v
        if entry:
            bulk[sym] = entry

    print(f"   PSX Screener bulk snapshot parsed: {len(bulk)} symbols.")
    return bulk


def scrape_index_rebalancing_history(
    out_path: str = "data/index_constituents_history.json",
    valid_symbols: set[str] | None = None,
) -> dict:
    # Skip if already refreshed within the last 7 days to keep batch runs fast
    if os.path.exists(out_path):
        age_days = (time.time() - os.path.getmtime(out_path)) / 86400.0
        if age_days < 7.0:
            print(f"[Index History] Skipping (cached {age_days:.1f}d ago).")
            return {}

    print("[Index History] Checking PSX index recomposition notices...")
    index_pages = {
        "KSE100": "https://www.psx.com.pk/psx/product-and-services/indices/kse-100-index",
        "KSE30": "https://www.psx.com.pk/psx/product-and-services/indices/kse-30-index",
        "KMI30": "https://www.psx.com.pk/psx/product-and-services/indices/kmi-30-index",
    }
    stop_words = {
        "THE", "AND", "FOR", "WITH", "FROM", "THAT", "THIS", "INTO", "OVER", "UNDER",
        "PSX", "KSE", "KMI", "ALL", "INDEX", "NOTICE", "REVIEW", "PERIOD", "CLOSE",
        "END", "DATE", "LIST", "OF", "IN", "ON", "TO", "AT", "BY", "AS", "OR", "AN",
        "BANKS", "BOARD", "CEMENT", "FOOD", "FUND", "GAS", "MUTUAL", "OIL", "POWER",
        "SHARE", "SHARES", "TOTAL", "MARKET", "CAPITAL", "FREE", "FLOAT", "SECTOR",
        "LIMITED", "LTD", "PAKISTAN", "STOCK", "EXCHANGE", "RECOMPOSITION", "EFFECT",
        "EFFECTIVE", "ADDED", "REMOVED", "INCOMING", "OUTGOING", "INCLUDED", "EXCLUDED",
    }
    valid_set = {s.upper() for s in valid_symbols} if valid_symbols else None

    def extract_valid_tickers(segment: str) -> list[str]:
        raw = set(re.findall(r"\b[A-Z][A-Z0-9]{1,9}\b", segment or ""))
        if valid_set:
            return sorted(tok for tok in raw if tok in valid_set and tok not in stop_words)[:35]
        return sorted(tok for tok in raw if tok not in stop_words and len(tok) >= 2)[:35]

    history: dict = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "indices": {},
    }

    for idx_name, page_url in index_pages.items():
        resp, _ = safe_get(page_url, timeout=(6, 12))
        if not resp:
            continue
        soup = BeautifulSoup(resp.text, "lxml")
        pdf_notices = []
        for a in soup.find_all("a", href=True):
            label = a.get_text(" ", strip=True)
            href = a["href"].strip()
            if ".pdf" in href.lower() and re.search(r"recomposition|rebalanc|review", label + href, re.I):
                pdf_notices.append((label, urljoin(page_url, href)))

        events = []
        for label, pdf_url in pdf_notices[:4]:
            dt_m = re.search(r"(\d{1,2}[-/\s][A-Za-z]{3,9}[-/\s]20\d{2}|[A-Za-z]{3,9}[-/\s]20\d{2})", f"{label} {pdf_url}")
            eff_date = standardize_date(dt_m.group(1)) if dt_m else None
            added, removed = [], []

            if fitz:
                pdf_r, _ = safe_get(pdf_url, timeout=(6, 12))
                if pdf_r and b"%PDF" in pdf_r.content[:1024]:
                    try:
                        doc = fitz.open(stream=pdf_r.content, filetype="pdf")
                        txt = "\n".join(doc[i].get_text("text") for i in range(min(3, len(doc))))
                        doc.close()
                        if not eff_date:
                            pdf_dt = re.search(
                                r"(?:w\.e\.f\.?|effective\s+(?:from)?|as\s+of)\s*[:\-]?\s*(\d{1,2}[-/\s][A-Za-z]{3,9}[-/\s]20\d{2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2})",
                                txt,
                                re.I,
                            )
                            if pdf_dt:
                                eff_date = standardize_date(pdf_dt.group(1))
                        inc_m = re.search(r"(?:Incoming|Added|Included)(.*?)(?:Outgoing|Excluded|Removed|$)", txt, re.I | re.S)
                        out_m = re.search(r"(?:Outgoing|Excluded|Removed)(.*?)$", txt, re.I | re.S)
                        if inc_m:
                            added = extract_valid_tickers(inc_m.group(1))
                        if out_m:
                            removed = extract_valid_tickers(out_m.group(1))
                    except Exception as exc:
                        print(f"[Index History] PDF parse warning ({idx_name}): {exc}")

            events.append({
                "notice_title": label,
                "effective_date": eff_date,
                "pdf_url": pdf_url,
                "added_symbols": added,
                "removed_symbols": removed,
            })

        history["indices"][idx_name] = events
        print(f"   {idx_name}: cataloged {len(events)} recomposition notices.")

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)
    return history


def needs_backfill(rec: dict, keys: dict[str, str], stale_days: int) -> tuple[int, bool]:
    score = 0
    if not rec.get(keys["income_statement_quarterly"]):
        score += 40
    if not rec.get(keys["quarterly"]):
        score += 30
    if not rec.get(keys["free_float"]) or not rec.get(keys["total_shares"]):
        score += 20
    if not rec.get(keys["payouts"]):
        score += 10

    last_ts = rec.get("backfill_updated_utc")
    if not last_ts:
        return score + 50, True
    try:
        dt = datetime.fromisoformat(str(last_ts).replace("Z", "+00:00"))
        age_days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
        if age_days >= stale_days:
            return score + int(age_days), True
    except Exception:
        return score + 50, True

    return score, False


def scrape_single_symbol(sym: str) -> tuple[str, dict, dict]:
    dps_data = scrape_psx_company_page(sym)
    sa_q = fetch_stockanalysis_quarterly(sym)
    return sym, dps_data, sa_q


def save_checkpoint(path: str, container, stocks: list[dict], is_wrapped: bool, now_iso: str) -> None:
    if is_wrapped:
        container["updated_at_utc"] = now_iso
        container["stocks"] = stocks
        payload = container
    else:
        payload = stocks

    tmp_out = path + ".tmp"
    with open(tmp_out, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp_out, path)


def main():
    t_start = time.time()
    parser = argparse.ArgumentParser(description="Backfill quarterly statements, ex-dividends, free-float & delisted tickers.")
    parser.add_argument("--input", default="PSX_All_Fundamentals.json", help="Path to PSX_All_Fundamentals.json")
    parser.add_argument("--batch-size", type=int, default=65, help="Max symbols to scrape per run")
    parser.add_argument("--stale-days", type=int, default=14, help="Re-scrape symbols older than N days")
    parser.add_argument("--max-minutes", type=float, default=18.0, help="Graceful runtime cutoff in minutes")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent worker threads")
    parser.add_argument("--symbols", default="", help="Optional comma-separated symbols (e.g. FFC,SYS,OGDC)")
    args = parser.parse_args()

    if not os.path.exists(args.input):
        raise FileNotFoundError(f"Missing {args.input}")

    with open(args.input, "r", encoding="utf-8") as f:
        container = json.load(f)

    is_wrapped = isinstance(container, dict) and isinstance(container.get("stocks"), list)
    stocks: list[dict] = container["stocks"] if is_wrapped else container
    keys = detect_schema_keys(stocks)
    print(f"Loaded {len(stocks)} records from {args.input}.")

    by_sym: dict[str, dict] = {}
    for rec in stocks:
        sym = str(rec.get("symbol") or "").replace(".PSX", "").strip().upper()
        if sym:
            rec["symbol"] = sym
            by_sym[sym] = rec

    # 1. Survivorship-free historical/delisted tickers
    added_hist = 0
    for h_sym, meta in KNOWN_HISTORICAL_TICKERS.items():
        if h_sym not in by_sym:
            new_rec = {
                "symbol": h_sym,
                "name": meta["name"],
                keys["sa_company"]: {"Sector": meta["sector"]},
                "is_delisted": bool(meta["delisted_date"]),
                "delisted_date": meta["delisted_date"],
            }
            stocks.append(new_rec)
            by_sym[h_sym] = new_rec
            added_hist += 1
        elif meta["delisted_date"]:
            by_sym[h_sym]["is_delisted"] = True
            by_sym[h_sym]["delisted_date"] = meta["delisted_date"]
    if added_hist:
        print(f"Added {added_hist} historical/delisted tickers.")

    # 2. Index rebalancing history (cached 7 days)
    scrape_index_rebalancing_history("data/index_constituents_history.json", valid_symbols=set(by_sym.keys()))

    # 3. Bulk PSX Screener snapshot
    screener_map = fetch_psx_screener_bulk()
    for sym, sc_data in screener_map.items():
        if sym in by_sym:
            rec = by_sym[sym]
            if sc_data.get("market_cap_000s") and not rec.get(keys["market_cap_000s"]):
                rec[keys["market_cap_000s"]] = sc_data["market_cap_000s"]
            if sc_data.get("free_float") and not rec.get(keys["free_float"]):
                rec[keys["free_float"]] = sc_data["free_float"]
            if sc_data.get("free_float_pct") and not rec.get(keys["free_float_pct"]):
                rec[keys["free_float_pct"]] = sc_data["free_float_pct"]

    # 4. Select prioritized batch
    forced = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if forced:
        targets = [s for s in forced if s in by_sym]
    else:
        candidates = []
        for sym, rec in by_sym.items():
            if rec.get("is_delisted"):
                continue
            prio, should_run = needs_backfill(rec, keys, args.stale_days)
            if should_run:
                candidates.append((prio, sym))
        candidates.sort(key=lambda x: (-x[0], x[1]))
        targets = [sym for _, sym in candidates[: args.batch_size]]

    print(f"Deep-scraping {len(targets)} symbols with {args.workers} workers (soft limit {args.max_minutes}m)...")
    budget_sec = args.max_minutes * 60.0
    completed = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        future_map = {pool.submit(scrape_single_symbol, sym): sym for sym in targets}
        for future in as_completed(future_map):
            sym, dps_data, sa_q = future.result()
            rec = by_sym[sym]
            now_iso = datetime.now(timezone.utc).isoformat()

            if dps_data.get("market_cap_000s"):
                rec[keys["market_cap_000s"]] = dps_data["market_cap_000s"]
            if dps_data.get("total_shares"):
                rec[keys["total_shares"]] = dps_data["total_shares"]
            if dps_data.get("free_float"):
                rec[keys["free_float"]] = dps_data["free_float"]
            if dps_data.get("free_float_pct") is not None:
                rec[keys["free_float_pct"]] = dps_data["free_float_pct"]

            if dps_data.get("payouts"):
                rec[keys["payouts"]] = dps_data["payouts"]
                ex_dates = [p["ex_date"] for p in dps_data["payouts"] if p.get("ex_date")]
                div_block = rec.get(keys["dividends"]) if isinstance(rec.get(keys["dividends"]), dict) else {}
                summary = div_block.get("summary") if isinstance(div_block.get("summary"), dict) else {}
                if ex_dates:
                    summary["last_ex_dividend_date"] = ex_dates[0]
                div_block["summary"] = summary
                div_block["history"] = [
                    {
                        "ex_date": p["ex_date"],
                        "book_closure_from": p["book_closure_from"],
                        "cash_dividend_pct": p["cash_dividend_pct"],
                        "bonus_pct": p["bonus_pct"],
                        "right_pct": p["right_pct"],
                        "payout_text": p["payout_text"],
                    }
                    for p in dps_data["payouts"]
                ]
                rec[keys["dividends"]] = div_block

            if sa_q.get("income"):
                rec[keys["income_statement_quarterly"]] = sa_q["income"]
                q_summary = build_quarterly_summary_list(sa_q["income"])
                if q_summary:
                    rec[keys["quarterly"]] = q_summary
            elif dps_data.get("dps_quarterly") and not rec.get(keys["quarterly"]):
                rec[keys["quarterly"]] = dps_data["dps_quarterly"]

            if sa_q.get("balance"):
                rec[keys["balance_sheet_quarterly"]] = sa_q["balance"]
            if sa_q.get("cashflow"):
                rec[keys["cash_flow_quarterly"]] = sa_q["cashflow"]
            if sa_q.get("ratios"):
                rec[keys["ratios_quarterly"]] = sa_q["ratios"]

            rec["backfill_updated_utc"] = now_iso
            completed += 1

            if completed % 15 == 0 or completed == len(targets):
                elapsed_m = (time.time() - t_start) / 60.0
                print(f"   Progress: {completed}/{len(targets)} symbols ({elapsed_m:.1f}m elapsed)")
                save_checkpoint(args.input, container, stocks, is_wrapped, now_iso)

            if (time.time() - t_start) >= budget_sec:
                print(f"   Reached {args.max_minutes}m soft time limit at {completed}/{len(targets)} symbols. Stopping gracefully.")
                for pending in future_map:
                    pending.cancel()
                break

    final_iso = datetime.now(timezone.utc).isoformat()
    save_checkpoint(args.input, container, stocks, is_wrapped, final_iso)
    print(f"Done! Saved {args.input} ({completed} symbols updated in {(time.time() - t_start) / 60.0:.1f}m).")


if __name__ == "__main__":
    main()

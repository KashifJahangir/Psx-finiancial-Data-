import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import pymupdf as fitz
except ImportError:
    import fitz

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

TOP_PSX_SYMBOLS = [
    "OGDC", "PPL", "MARI", "POL", "HUBC", "KAPCO", "MEBL", "MCB", "UBL", "HBL",
    "BAHL", "BAFL", "ABL", "NBP", "FABL", "FFC", "EFERT", "ENGRO", "FATIMA",
    "LUCK", "MLCF", "DGKC", "FCCL", "CHCC", "PIOC", "KOHC", "SYS", "TRG",
    "PSO", "APL", "SNGP", "SSGC", "ATRL", "NRL", "PRL", "INDU", "HCAR",
    "MTL", "SAZEW", "ILP", "NML", "KTML", "GATM", "ISL", "MUGHAL", "INIL",
    "EPCL", "COLG", "NESTLE", "UNITY", "PAEL", "HALEON", "GHGL", "TGL", "CPHL",
]

BROKER_SIGNATURES = [
    ("Arif Habib Limited", re.compile(r"arif\s+habib|ahl\s+research", re.I)),
    ("BMA Capital", re.compile(r"bma\s+capital|bma\s+research", re.I)),
    ("AKD Securities", re.compile(r"akd\s+securities|akd\s+research", re.I)),
    ("JS Global", re.compile(r"js\s+global|jsgcl", re.I)),
    ("Topline Securities", re.compile(r"topline\s+securities|topline\s+research", re.I)),
    ("Taurus Securities", re.compile(r"taurus\s+securities|tsl\s+research", re.I)),
    ("Ismail Iqbal Securities", re.compile(r"ismail\s+iqbal|iis\s+research", re.I)),
    ("Intermarket Securities", re.compile(r"intermarket\s+securities|ims\s+research", re.I)),
    ("Foundation Securities", re.compile(r"foundation\s+securities|fsl\s+research", re.I)),
    ("Next Capital", re.compile(r"next\s+capital", re.I)),
    ("SCSTrade Research", re.compile(r"standard\s+capital|scstrade|scs\s+research", re.I)),
]


def create_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        backoff_factor=0.7,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=12, pool_maxsize=12)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)
    return s


SESSION = create_session()


def safe_get(url: str, timeout: tuple[int, int] = (6, 15)) -> requests.Response | None:
    try:
        r = SESSION.get(url, headers=HEADERS, timeout=timeout, verify=False)
        return r if r.status_code == 200 else None
    except Exception:
        return None


def load_json_safe(path: str, default: dict) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return json.loads(json.dumps(default))


def atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def detect_broker_name(text: str, default_broker: str = "PSX Brokerage Research") -> str:
    for name, pattern in BROKER_SIGNATURES:
        if pattern.search(text):
            return name
    return default_broker


def extract_target_from_text(text: str) -> dict | None:
    """Extracts target price (PKR), rating, and target horizon from report title or PDF text."""
    clean = re.sub(r"\s+", " ", text)

    tp_patterns = [
        r"(?:target\s+price|fair\s+value|\bTP\b)\s*(?:of|at|stands\s+at|arrives\s+at|:|-)?\s*(?:PKR|PkR|Rs\.?)\s*([\d,]+(?:\.\d+)?)",
        r"(?:Jun|June|Dec|December|CY|FY)\s*202[6-8]\s*(?:target\s+price|\bTP\b)\s*(?:of|at|:)?\s*(?:PKR|PkR|Rs\.?)\s*([\d,]+(?:\.\d+)?)",
        r"(?:PKR|PkR|Rs\.?)\s*([\d,]+(?:\.\d+)?)\s*/\s*(?:sh|share)\s*(?:target\s+price|\bTP\b)",
    ]

    tp_val = None
    for pat in tp_patterns:
        m = re.search(pat, clean, re.I)
        if m:
            try:
                candidate = float(m.group(1).replace(",", ""))
                if 1.0 <= candidate <= 50000.0:
                    tp_val = round(candidate, 2)
                    break
            except ValueError:
                continue

    if not tp_val:
        return None

    rating_m = re.search(
        r"\b(STRONG\s+BUY|BUY|ACCUMULATE|OUTPERFORM|HOLD|NEUTRAL|UNDERPERFORM|SELL)\b",
        clean,
        re.I,
    )
    horizon_m = re.search(
        r"\b((?:Jan|Feb|Mar|Apr|May|Jun|June|Jul|Aug|Sep|Oct|Nov|Dec|December)\s*202[6-8]|(?:CY|FY)2[6-8])\b",
        clean,
        re.I,
    )
    upside_m = re.search(r"(?:upside|potential\s+return)\s*(?:of)?\s*([+-]?\d{1,3}(?:\.\d+)?)\s*%", clean, re.I)

    return {
        "target_price_pkr": tp_val,
        "rating": rating_m.group(1).upper() if rating_m else "BUY",
        "target_horizon": horizon_m.group(1).title() if horizon_m else "12M / CY26-27",
        "implied_upside_pct": float(upside_m.group(1)) if upside_m else None,
    }


def parse_pdf_report(pdf_url: str, symbol: str, report_date: str, default_broker: str) -> dict | None:
    resp = safe_get(pdf_url, timeout=(8, 18))
    if not resp or b"%PDF" not in resp.content[:1024]:
        return None

    try:
        doc = fitz.open(stream=resp.content, filetype="pdf")
        pages_text = "\n".join(doc[i].get_text("text") for i in range(min(2, len(doc))))
        doc.close()
    except Exception:
        return None

    extracted = extract_target_from_text(pages_text)
    if not extracted:
        return None

    broker = detect_broker_name(pages_text, default_broker=default_broker)
    return {
        "symbol": symbol,
        "broker": broker,
        "target_price_pkr": extracted["target_price_pkr"],
        "rating": extracted["rating"],
        "target_horizon": extracted["target_horizon"],
        "implied_upside_pct": extracted["implied_upside_pct"],
        "report_date": report_date,
        "pdf_url": pdf_url,
    }


def scrape_scstrade_symbol_reports(symbol: str) -> list[dict]:
    url = f"https://www.scstrade.com/stockscreening/SS_ResearchReports.aspx?symbol={symbol}"
    resp = safe_get(url, timeout=(6, 14))
    if not resp:
        return []

    soup = BeautifulSoup(resp.text, "lxml")
    found: list[dict] = []

    for tr in soup.find_all("tr")[1:8]:
        tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
        if len(tds) < 3:
            continue

        row_text = " ".join(tds)
        date_m = re.search(r"(\d{1,2}[-/][A-Za-z0-9]{2,3}[-/]20\d{2}|20\d{2}-\d{2}-\d{2})", row_text)
        rep_date = date_m.group(1) if date_m else datetime.now(timezone.utc).strftime("%Y-%m-%d")

        pdf_url = None
        for a in tr.find_all("a", href=True):
            if ".pdf" in a["href"].lower():
                pdf_url = urljoin(url, a["href"].strip())
                break

        title_hit = extract_target_from_text(row_text)
        if title_hit:
            found.append({
                "symbol": symbol,
                "broker": detect_broker_name(row_text, default_broker="SCSTrade Research"),
                "target_price_pkr": title_hit["target_price_pkr"],
                "rating": title_hit["rating"],
                "target_horizon": title_hit["target_horizon"],
                "implied_upside_pct": title_hit["implied_upside_pct"],
                "report_date": rep_date,
                "pdf_url": pdf_url,
            })
        elif pdf_url:
            pdf_hit = parse_pdf_report(pdf_url, symbol, rep_date, default_broker="SCSTrade Research")
            if pdf_hit:
                found.append(pdf_hit)

    return found


def scrape_direct_broker_portals(valid_symbols: set[str]) -> list[dict]:
    portals = [
        ("Arif Habib Limited", "https://www.arifhabibltd.com/research"),
        ("BMA Capital", "https://www.bmacapital.com/research/"),
        ("AKD Securities", "https://www.akdsl.com/research"),
    ]
    results: list[dict] = []
    seen_pdfs: set[str] = set()

    for broker_name, page_url in portals:
        resp = safe_get(page_url, timeout=(8, 15))
        if not resp:
            continue
        soup = BeautifulSoup(resp.text, "lxml")

        pdf_candidates = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if ".pdf" not in href.lower() and "/api/research/open" not in href.lower():
                continue
            full_pdf = urljoin(page_url, href)
            if full_pdf in seen_pdfs:
                continue

            context_txt = re.sub(
                r"\s+", " ", (a.parent.get_text(" ", strip=True) if a.parent else a.get_text(" ", strip=True))
            )
            matched_sym = None
            for token in re.findall(r"\b[A-Z]{2,7}\b", context_txt.upper()):
                if token in valid_symbols and token not in {"THE", "FOR", "AND", "BUY", "SELL", "HOLD", "PKR", "PSX", "KSE"}:
                    matched_sym = token
                    break

            if matched_sym:
                seen_pdfs.add(full_pdf)
                pdf_candidates.append((matched_sym, full_pdf))

        for sym, pdf_url in pdf_candidates[:10]:
            rep = parse_pdf_report(
                pdf_url,
                symbol=sym,
                report_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                default_broker=broker_name,
            )
            if rep:
                results.append(rep)

    return results


def main():
    t0 = time.time()
    print("[Broker Research] Crawling Pakistani brokerage research reports...")

    fundamentals = load_json_safe("PSX_All_Fundamentals.json", {"stocks": []})
    stocks = fundamentals.get("stocks") if isinstance(fundamentals.get("stocks"), list) else []
    valid_symbols = {str(s.get("symbol") or "").upper() for s in stocks if s.get("symbol")}
    if not valid_symbols:
        valid_symbols = set(TOP_PSX_SYMBOLS)

    all_reports: list[dict] = []

    targets = [s for s in TOP_PSX_SYMBOLS if s in valid_symbols]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(scrape_scstrade_symbol_reports, sym): sym for sym in targets}
        for fut in as_completed(futs):
            all_reports.extend(fut.result())

    all_reports.extend(scrape_direct_broker_portals(valid_symbols))

    by_symbol: dict[str, list[dict]] = {}
    seen_keys: set[tuple] = set()
    for rep in all_reports:
        sym = rep["symbol"]
        key = (sym, rep["broker"], rep["target_price_pkr"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        by_symbol.setdefault(sym, []).append(rep)

    consensus_path = "data/consensus_estimates.json"
    consensus_data = load_json_safe(consensus_path, {"estimates": {}})
    estimates = consensus_data.get("estimates")
    if not isinstance(estimates, dict):
        estimates = {}

    now_iso = datetime.now(timezone.utc).isoformat()
    merged_symbols = 0

    for sym, new_reps in by_symbol.items():
        existing = estimates.get(sym, {"symbol": sym})
        old_bt = existing.get("broker_targets") if isinstance(existing.get("broker_targets"), list) else []

        combined_map = {
            str(r.get("broker")).strip(): r
            for r in old_bt
            if isinstance(r, dict) and r.get("broker")
        }
        for r in new_reps:
            b_name = r["broker"]
            cur = combined_map.get(b_name, {"broker": b_name})
            cur["target_price_pkr"] = r["target_price_pkr"]
            cur["rating"] = r["rating"]
            cur["target_horizon"] = r["target_horizon"]
            if r.get("implied_upside_pct") is not None:
                cur["implied_upside_pct"] = r["implied_upside_pct"]
            cur["report_date"] = r["report_date"]
            if r.get("pdf_url"):
                cur["pdf_url"] = r["pdf_url"]
            combined_map[b_name] = cur

        combined_list = sorted(
            combined_map.values(),
            key=lambda x: (x.get("target_price_pkr") is None, -(x.get("target_price_pkr") or 0.0), x["broker"]),
        )
        tps = [float(r["target_price_pkr"]) for r in combined_list if isinstance(r.get("target_price_pkr"), (int, float))]

        existing["symbol"] = sym
        existing["target_price_pkr"] = round(sum(tps) / len(tps), 2) if tps else existing.get("target_price_pkr")
        existing["min_target_pkr"] = round(min(tps), 2) if tps else existing.get("min_target_pkr")
        existing["max_target_pkr"] = round(max(tps), 2) if tps else existing.get("max_target_pkr")
        existing["broker_targets"] = combined_list
        brokers_list = [r["broker"] for r in combined_list[:3]]
        if not existing.get("broker_picks_count"):
            existing["source"] = f"Multi-Broker ({', '.join(brokers_list)})"
        existing["updated_at_utc"] = now_iso
        estimates[sym] = existing
        merged_symbols += 1

    consensus_data["updated_at_utc"] = now_iso
    consensus_data["covered_symbols"] = len(estimates)
    consensus_data["estimates"] = dict(sorted(estimates.items()))

    atomic_write_json(consensus_path, consensus_data)
    print(
        f"Done in {time.time() - t0:.1f}s! Extracted {len(seen_keys)} broker report targets "
        f"across {merged_symbols} symbols into {consensus_path}."
    )


if __name__ == "__main__":
    main()

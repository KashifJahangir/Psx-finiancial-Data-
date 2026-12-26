import json
import os
import re
import time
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
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)
    return s


SESSION = create_session()


def safe_get(url: str, timeout: tuple[int, int] = (8, 18)) -> requests.Response | None:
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


def detect_broker_name(text: str, default_broker: str) -> str:
    for name, pattern in BROKER_SIGNATURES:
        if pattern.search(text):
            return name
    return default_broker


def extract_targets_from_pdf_text(text: str, valid_symbols: set[str], default_broker: str, pdf_url: str) -> list[dict]:
    clean = re.sub(r"\s+", " ", text)
    broker = detect_broker_name(clean, default_broker)
    rep_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    rating_m = re.search(
        r"\b(STRONG\s+BUY|BUY|ACCUMULATE|OUTPERFORM|HOLD|NEUTRAL|UNDERPERFORM|SELL)\b",
        clean,
        re.I,
    )
    rating = rating_m.group(1).upper() if rating_m else "BUY"

    horizon_m = re.search(
        r"\b((?:Jan|Feb|Mar|Apr|May|Jun|June|Jul|Aug|Sep|Oct|Nov|Dec|December)['’\s]*202[6-8]|(?:CY|FY)2[6-8])\b",
        clean,
        re.I,
    )
    horizon = horizon_m.group(1).title() if horizon_m else "Dec 2026"

    results: list[dict] = []

    # 1. Multi-ticker slash-separated targets (e.g., "OGDC, PPL, MARI, and POL, with Dec'26 target prices of PkR522/412/935/850")
    multi_m = re.search(
        r"\b([A-Z]{2,7}(?:\s*,\s*(?:and\s+)?[A-Z]{2,7}){1,6})[^.]{0,80}?target\s+prices?\s+(?:of\s+)?(?:PKR|PkR|Rs\.?)\s*([\d,]+(?:\.\d+)?(?:\s*/\s*[\d,]+(?:\.\d+)?){1,6})",
        clean,
        re.I,
    )
    if multi_m:
        syms = [s.strip().upper() for s in re.split(r",|\band\b", multi_m.group(1)) if s.strip()]
        tps = [float(x.replace(",", "").strip()) for x in multi_m.group(2).split("/") if x.strip()]
        if len(syms) == len(tps):
            for sym, tp_val in zip(syms, tps):
                if sym in valid_symbols and 1.0 <= tp_val <= 50000.0:
                    results.append({
                        "symbol": sym,
                        "broker": broker,
                        "target_price_pkr": round(tp_val, 2),
                        "rating": rating,
                        "target_horizon": horizon,
                        "report_date": rep_date,
                        "pdf_url": pdf_url,
                    })
            if results:
                return results

    # 2. Single-ticker target price extraction
    sym_candidates = [
        tok for tok in re.findall(r"\b([A-Z]{2,7})\b", clean[:1500])
        if tok in valid_symbols and tok not in {"THE", "FOR", "AND", "BUY", "SELL", "HOLD", "PKR", "PSX", "KSE", "REP", "DCF", "DDM"}
    ]
    if not sym_candidates:
        return []
    primary_sym = sym_candidates[0]

    tp_patterns = [
        r"(?:target\s+price|fair\s+value|\bTP\b)\s*(?:of|at|stands\s+at|:|-)?\s*(?:PKR|PkR|Rs\.?)\s*([\d,]+(?:\.\d+)?)",
        r"(?:Jun|June|Dec|December|CY|FY)['’\s]*202[6-8]\s*(?:target\s+price|target|\bTP\b)\s*(?:of|at|:)?\s*(?:PKR|PkR|Rs\.?)\s*([\d,]+(?:\.\d+)?)",
        r"Target\s+Price\s+([\d,]+(?:\.\d+)?)",
    ]
    for pat in tp_patterns:
        m = re.search(pat, clean, re.I)
        if m:
            try:
                tp_val = float(m.group(1).replace(",", ""))
                if 1.0 <= tp_val <= 50000.0:
                    results.append({
                        "symbol": primary_sym,
                        "broker": broker,
                        "target_price_pkr": round(tp_val, 2),
                        "rating": rating,
                        "target_horizon": horizon,
                        "report_date": rep_date,
                        "pdf_url": pdf_url,
                    })
                    break
            except ValueError:
                continue

    return results


def parse_pdf_url(pdf_url: str, valid_symbols: set[str], default_broker: str) -> list[dict]:
    resp = safe_get(pdf_url, timeout=(8, 18))
    if not resp or b"%PDF" not in resp.content[:1024]:
        return []
    try:
        doc = fitz.open(stream=resp.content, filetype="pdf")
        pages_text = "\n".join(doc[i].get_text("text") for i in range(min(2, len(doc))))
        doc.close()
        return extract_targets_from_pdf_text(pages_text, valid_symbols, default_broker, pdf_url)
    except Exception:
        return []


def crawl_broker_portals(valid_symbols: set[str]) -> list[dict]:
    portals = [
        ("Arif Habib Limited", "https://www.arifhabibltd.com/services/research"),
        ("BMA Capital", "https://res.bmacapital.com/"),
        ("AKD Securities", "https://www.akdsl.com/Services/AKDSLResearch"),
    ]
    all_hits: list[dict] = []
    seen_pdfs: set[str] = set()

    for broker_name, page_url in portals:
        resp = safe_get(page_url, timeout=(8, 16))
        if not resp:
            print(f"   [WARN] Could not reach {page_url}")
            continue

        # Collect PDF links from both href attributes and raw HTML/JSON script blobs
        pdf_urls: list[str] = []
        soup = BeautifulSoup(resp.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if ".pdf" in href.lower() or "/api/research/open" in href.lower():
                pdf_urls.append(urljoin(page_url, href))

        for raw_m in re.findall(r'(https?://[^\s"\'<>]+?\.pdf|/api/research/open\?path=[^\s"\'<>]+?\.pdf)', resp.text, re.I):
            pdf_urls.append(urljoin(page_url, raw_m))

        unique_pdfs = []
        for u in pdf_urls:
            if u not in seen_pdfs:
                seen_pdfs.add(u)
                unique_pdfs.append(u)

        print(f"   {broker_name}: found {len(unique_pdfs)} PDF links on research portal.")
        for pdf_u in unique_pdfs[:15]:
            all_hits.extend(parse_pdf_url(pdf_u, valid_symbols, broker_name))

    return all_hits


def main():
    t0 = time.time()
    print("[Broker Research] Crawling Pakistani brokerage research reports...")

    fundamentals = load_json_safe("PSX_All_Fundamentals.json", {"stocks": []})
    stocks = fundamentals.get("stocks") if isinstance(fundamentals.get("stocks"), list) else []
    valid_symbols = {str(s.get("symbol") or "").upper() for s in stocks if s.get("symbol")}

    all_reports = crawl_broker_portals(valid_symbols)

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

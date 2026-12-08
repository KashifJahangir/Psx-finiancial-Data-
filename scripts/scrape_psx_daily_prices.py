import json
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

PKT = timezone(timedelta(hours=5))
OUTPUT_PATH = "data/psx_daily_prices.json"
MAX_WORKERS = 10

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://dps.psx.com.pk/",
}

_thread_local = threading.local()


def get_session() -> requests.Session:
    if not hasattr(_thread_local, "session"):
        session = requests.Session()
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=1.2,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=16, pool_maxsize=16)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(BASE_HEADERS)
        _thread_local.session = session
    return _thread_local.session


def safe_get(url: str, timeout: int = 25, extra_headers: dict | None = None) -> requests.Response | None:
    session = get_session()
    headers = dict(BASE_HEADERS)
    if extra_headers:
        headers.update(extra_headers)

    for attempt in range(1, 4):
        try:
            resp = session.get(url, headers=headers, timeout=timeout, verify=False)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.0 * attempt + random.uniform(0.1, 0.5))
                continue
            return resp
        except Exception:
            if attempt < 3:
                time.sleep(1.0 * attempt + random.uniform(0.2, 0.6))
    return None


def parse_float(val: str) -> float:
    cleaned = re.sub(r"[^0-9.\-]", "", str(val or "").replace(",", ""))
    if not cleaned or cleaned in ("-", ".", "-."):
        return 0.0
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return 0.0


def parse_int(val: str) -> int:
    cleaned = re.sub(r"[^0-9\-]", "", str(val or "").replace(",", ""))
    if not cleaned or cleaned == "-":
        return 0
    try:
        return int(cleaned)
    except ValueError:
        return 0


def load_previous_snapshot(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("stocks", {})
    except Exception:
        return {}


def fetch_symbol_directory() -> dict[str, dict]:
    """Fetches official PSX company names and sector names for metadata enrichment."""
    directory: dict[str, dict] = {}
    resp = safe_get(
        "https://dps.psx.com.pk/symbols",
        timeout=25,
        extra_headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
    )
    if resp and resp.status_code == 200 and resp.text.strip().startswith("["):
        try:
            for item in resp.json():
                if item.get("isDebt"):
                    continue
                sym = str(item.get("symbol", "")).strip().upper()
                if sym and "-" not in sym:
                    directory[sym] = {
                        "company_name": re.sub(r"\s+", " ", str(item.get("name", ""))).strip(),
                        "sector": re.sub(r"\s+", " ", str(item.get("sectorName", ""))).strip(),
                    }
        except Exception:
            pass
    return directory


def fetch_market_watch(directory: dict[str, dict]) -> dict[str, dict]:
    """Scrapes daily OHLCV, LDCP, and change stats for all PSX equities from market-watch."""
    resp = safe_get("https://dps.psx.com.pk/market-watch", timeout=35)
    if not resp or resp.status_code != 200:
        raise RuntimeError("Failed to fetch https://dps.psx.com.pk/market-watch")

    soup = BeautifulSoup(resp.text, "lxml")
    table = soup.select_one("table.tbl, table#marketWatchTable, table")
    if not table:
        raise RuntimeError("Could not locate Market Watch table in PSX HTML.")

    # Dynamically map header names -> column index
    headers: list[str] = []
    thead = table.find("thead")
    if thead:
        headers = [
            re.sub(r"\s+", " ", th.get_text(" ", strip=True)).upper()
            for th in thead.find_all("th")
        ]
    else:
        first_tr = table.find("tr")
        if first_tr:
            headers = [
                re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).upper()
                for cell in first_tr.find_all(["th", "td"])
            ]

    col_idx: dict[str, int] = {}
    for i, h in enumerate(headers):
        if "SYMBOL" in h:
            col_idx["symbol"] = i
        elif "SECTOR" in h:
            col_idx["sector"] = i
        elif "LISTED" in h:
            col_idx["listed_in"] = i
        elif "LDCP" in h:
            col_idx["ldcp"] = i
        elif "OPEN" in h:
            col_idx["open"] = i
        elif "HIGH" in h:
            col_idx["high"] = i
        elif "LOW" in h:
            col_idx["low"] = i
        elif "CURRENT" in h or "CLOSE" in h:
            col_idx["close"] = i
        elif "CHANGE" in h and "%" in h:
            col_idx["change_pct"] = i
        elif "CHANGE" in h:
            col_idx["change"] = i
        elif "VOLUME" in h:
            col_idx["volume"] = i

    stocks: dict[str, dict] = {}
    tbody = table.find("tbody") or table

    for row in tbody.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < 7:
            continue

        # Extract clean ticker from <a href="/company/SYMBOL"> to ignore XD/XR/NC badges
        sym_cell = cells[col_idx.get("symbol", 0)]
        link = sym_cell.find("a", href=re.compile(r"/company/", re.I))
        if link:
            sym = link["href"].rstrip("/").split("/")[-1].strip().upper()
            title_name = (link.get("data-title") or link.get("title") or "").strip()
        else:
            raw_sym = sym_cell.get_text(" ", strip=True).split()[0].upper()
            sym = re.sub(r"[^A-Z0-9]", "", raw_sym)
            title_name = ""

        if not sym or "-" in sym or not re.fullmatch(r"[A-Z0-9]{2,14}", sym):
            continue

        def get_cell_text(key: str) -> str:
            idx = col_idx.get(key)
            if idx is None or idx >= len(cells):
                return ""
            return cells[idx].get_text(" ", strip=True)

        meta = directory.get(sym, {})
        company_name = meta.get("company_name") or title_name or sym_cell.get("data-search", "").strip() or sym
        sector = meta.get("sector") or get_cell_text("sector")
        listed_in_raw = get_cell_text("listed_in")
        listed_in = [x.strip() for x in re.split(r"[,\s]+", listed_in_raw) if x.strip()] if listed_in_raw else []

        ldcp = parse_float(get_cell_text("ldcp"))
        open_p = parse_float(get_cell_text("open"))
        high_p = parse_float(get_cell_text("high"))
        low_p = parse_float(get_cell_text("low"))
        close_p = parse_float(get_cell_text("close"))
        change = parse_float(get_cell_text("change"))
        change_pct = parse_float(get_cell_text("change_pct"))
        volume = parse_int(get_cell_text("volume"))

        # If a stock had 0 trades today and close is 0, fall back to LDCP
        if close_p == 0.0 and ldcp > 0.0:
            close_p = ldcp

        stocks[sym] = {
            "symbol": sym,
            "company_name": company_name,
            "sector": sector,
            "listed_in": listed_in,
            "ldcp": ldcp,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "change": change,
            "change_pct": change_pct,
            "volume": volume,
            "week_52_high": 0.0,
            "week_52_low": 0.0,
        }

    return stocks


RANGE_52W_RE = re.compile(
    r"52[\s\-]*WEEK\s+RANGE[^\d]{0,40}([\d,]+(?:\.\d+)?)\s*(?:—|–|-|to)\s*([\d,]+(?:\.\d+)?)",
    re.I,
)


def fetch_52_week_range(symbol: str) -> tuple[str, float, float, str]:
    """Fetches 52-week low and high from https://dps.psx.com.pk/company/<SYMBOL>."""
    url = f"https://dps.psx.com.pk/company/{symbol}"
    resp = safe_get(url, timeout=25)
    if not resp or resp.status_code != 200:
        return symbol, 0.0, 0.0, ""

    soup = BeautifulSoup(resp.text, "lxml")

    # Grab canonical company name if needed
    name_el = soup.select_one(".quote__name")
    comp_name = re.sub(r"\s+", " ", name_el.get_text(" ", strip=True)).strip() if name_el else ""

    # Method 1: Structured .stats_item DOM lookup
    for item in soup.select(".stats_item"):
        label = item.select_one(".stats_label")
        value = item.select_one(".stats_value")
        if label and value and "52-WEEK" in label.get_text(" ", strip=True).upper():
            nums = re.findall(r"[\d,]+(?:\.\d+)?", value.get_text(" ", strip=True))
            if len(nums) >= 2:
                v1, v2 = parse_float(nums[0]), parse_float(nums[1])
                low_52, high_52 = min(v1, v2), max(v1, v2)
                if high_52 > 0:
                    return symbol, low_52, high_52, comp_name

    # Method 2: Regex fallback on full page text
    page_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    m = RANGE_52W_RE.search(page_text)
    if m:
        v1, v2 = parse_float(m.group(1)), parse_float(m.group(2))
        low_52, high_52 = min(v1, v2), max(v1, v2)
        if high_52 > 0:
            return symbol, low_52, high_52, comp_name

    return symbol, 0.0, 0.0, comp_name


def main():
    start_ts = time.time()
    print("1. Loading previous snapshot (for 52-week fallback) & PSX symbol directory...")
    prev_stocks = load_previous_snapshot(OUTPUT_PATH)
    directory = fetch_symbol_directory()
    print(f"   Loaded {len(directory)} symbols from PSX directory.")

    print("2. Fetching daily OHLCV from https://dps.psx.com.pk/market-watch ...")
    stocks = fetch_market_watch(directory)
    print(f"   Parsed {len(stocks)} stocks from Market Watch.")

    if not stocks:
        raise RuntimeError("Market Watch returned 0 stocks; aborting so existing JSON is not overwritten.")

    print(f"3. Fetching 52-week high/low across {len(stocks)} stocks ({MAX_WORKERS} concurrent workers)...")
    fetched_52w = 0
    fallback_52w = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(fetch_52_week_range, sym): sym for sym in stocks}
        completed = 0
        for fut in as_completed(futures):
            completed += 1
            sym, low_52, high_52, page_name = fut.result()
            rec = stocks[sym]

            if rec["company_name"] == sym and page_name:
                rec["company_name"] = page_name

            if high_52 > 0:
                # Ensure today's intraday high/low are reflected in the 52-week range
                if rec["high"] > high_52:
                    high_52 = rec["high"]
                if rec["low"] > 0 and (low_52 == 0 or rec["low"] < low_52):
                    low_52 = rec["low"]
                rec["week_52_high"] = round(high_52, 2)
                rec["week_52_low"] = round(low_52, 2)
                fetched_52w += 1
            elif sym in prev_stocks and prev_stocks[sym].get("week_52_high", 0) > 0:
                prev_h = float(prev_stocks[sym]["week_52_high"])
                prev_l = float(prev_stocks[sym]["week_52_low"])
                rec["week_52_high"] = round(max(prev_h, rec["high"]), 2)
                rec["week_52_low"] = round(min(prev_l, rec["low"]) if rec["low"] > 0 else prev_l, 2)
                fallback_52w += 1

            if completed % 100 == 0 or completed == len(stocks):
                print(f"   Progress: {completed}/{len(stocks)} (52W fetched: {fetched_52w}, fallback: {fallback_52w})")

    now_utc = datetime.now(timezone.utc)
    now_pkt = now_utc.astimezone(PKT)

    sorted_stocks = dict(sorted(stocks.items()))
    payload = {
        "last_updated_utc": now_utc.isoformat(),
        "last_updated_pkt": now_pkt.strftime("%Y-%m-%d %I:%M %p PKT"),
        "market_date": now_pkt.strftime("%Y-%m-%d"),
        "total_stocks": len(sorted_stocks),
        "stocks_with_52w_range": fetched_52w + fallback_52w,
        "stocks": sorted_stocks,
    }

    os.makedirs(os.path.dirname(OUTPUT_PATH) or ".", exist_ok=True)
    tmp_path = OUTPUT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, OUTPUT_PATH)

    elapsed = round(time.time() - start_ts, 1)
    print(
        f"\nDone in {elapsed}s! Saved {OUTPUT_PATH}: {len(sorted_stocks)} PSX stocks "
        f"({fetched_52w} live 52W ranges, {fallback_52w} cached fallbacks)."
    )


if __name__ == "__main__":
    main()

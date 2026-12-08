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
MAX_WORKERS = 4  # Keep low to stay under PSX rate limits

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://dps.psx.com.pk/",
}

TOKEN_PATTERNS = [
    re.compile(r'window\.__ps\._k\s*=\s*["\']([^"\']+)["\']'),
    re.compile(r'__ps\s*=\s*\{[^}]*["\']?_k["\']?\s*:\s*["\']([^"\']+)["\']'),
    re.compile(r'["\']_k["\']\s*:\s*["\']([A-Za-z0-9_\-\.+/=]{8,})["\']'),
    re.compile(r'\b_k\s*[:=]\s*["\']([A-Za-z0-9_\-\.+/=]{8,})["\']'),
]

RANGE_52W_RE = re.compile(
    r"52[\s\-]*WEEK\s+RANGE[^\d]{0,40}([\d,]+(?:\.\d+)?)\s*(?:—|–|-|to)\s*([\d,]+(?:\.\d+)?)",
    re.I,
)


class PSXClient:
    """Thread-safe PSX HTTP client with automatic window.__ps._k -> X-Req-Id token handling."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._token: str = ""
        self._cookies: dict[str, str] = {}
        self._last_refresh: float = 0.0

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=1.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(BASE_HEADERS)
        return session

    def _get_thread_session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            self._local.session = self._build_session()
        if self._cookies:
            self._local.session.cookies.update(self._cookies)
        return self._local.session

    @staticmethod
    def _extract_token(html: str) -> str:
        for pat in TOKEN_PATTERNS:
            m = pat.search(html)
            if m:
                return m.group(1).strip()
        return ""

    def refresh_token(self, force: bool = False) -> str:
        with self._lock:
            now = time.time()
            if not force and self._token and (now - self._last_refresh) < 20.0:
                return self._token

            session = self._build_session()
            for url in ("https://dps.psx.com.pk/", "https://dps.psx.com.pk/market-watch"):
                try:
                    resp = session.get(url, headers=BASE_HEADERS, timeout=30, verify=False)
                    if resp.status_code == 200:
                        self._cookies = session.cookies.get_dict()
                        tok = self._extract_token(resp.text)
                        if tok:
                            self._token = tok
                            self._last_refresh = time.time()
                            print(f"   [AUTH] Acquired PSX X-Req-Id token from {url} (len={len(tok)}).")
                            return self._token
                        print(f"   [WARN] Loaded {url} (200) but window.__ps._k token was not found.")
                    else:
                        print(f"   [WARN] Token fetch from {url} returned HTTP {resp.status_code}.")
                except Exception as e:
                    print(f"   [WARN] Token fetch from {url} failed: {e}")
                time.sleep(1.0)

            self._last_refresh = time.time()
            return self._token

    def get(
        self,
        url: str,
        timeout: int = 30,
        ajax: bool = False,
        extra_headers: dict | None = None,
        log_errors: bool = True,
    ) -> requests.Response | None:
        if not self._token:
            self.refresh_token()

        for attempt in range(1, 5):
            session = self._get_thread_session()
            headers = dict(BASE_HEADERS)
            if self._token:
                headers["X-Req-Id"] = self._token
            if ajax:
                headers["X-Requested-With"] = "XMLHttpRequest"
                headers["Accept"] = "application/json, text/html, */*; q=0.01"
            if extra_headers:
                headers.update(extra_headers)

            try:
                resp = session.get(url, headers=headers, timeout=timeout, verify=False)
                if resp.status_code == 200:
                    # Keep fresh cookies if the portal rotates them
                    if resp.cookies:
                        with self._lock:
                            self._cookies.update(resp.cookies.get_dict())
                    return resp

                if resp.status_code == 403:
                    if log_errors:
                        print(f"   [WARN] HTTP 403 on {url} (attempt {attempt}/4) — refreshing X-Req-Id token...")
                    self.refresh_token(force=True)
                    time.sleep(1.2 * attempt + random.uniform(0.2, 0.7))
                    continue

                if resp.status_code in (429, 500, 502, 503, 504):
                    if log_errors:
                        print(f"   [WARN] HTTP {resp.status_code} on {url} (attempt {attempt}/4) — retrying...")
                    time.sleep(1.8 * attempt + random.uniform(0.3, 1.0))
                    continue

                if log_errors:
                    print(f"   [WARN] HTTP {resp.status_code} on {url}")
                return resp
            except Exception as e:
                if log_errors and attempt == 4:
                    print(f"   [WARN] Request failed after 4 attempts ({url}): {e}")
                time.sleep(1.5 * attempt + random.uniform(0.3, 1.0))

        return None


CLIENT = PSXClient()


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
    """Fetches official PSX company names and sector names via /symbols (requires X-Req-Id)."""
    directory: dict[str, dict] = {}
    resp = CLIENT.get(
        "https://dps.psx.com.pk/symbols",
        timeout=25,
        ajax=True,
        extra_headers={"Accept": "application/json, */*; q=0.8"},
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
        except Exception as e:
            print(f"   [WARN] Failed parsing /symbols JSON: {e}")
    return directory


def parse_board_html(html: str, directory: dict[str, dict]) -> dict[str, dict]:
    soup = BeautifulSoup(html, "lxml")
    table = soup.select_one("table.tbl, table#marketWatchTable, table")
    rows = table.find_all("tr") if table else soup.find_all("tr")
    if not rows:
        return {}

    headers: list[str] = []
    if table:
        thead = table.find("thead")
        if thead:
            headers = [
                re.sub(r"\s+", " ", th.get_text(" ", strip=True)).upper()
                for th in thead.find_all("th")
            ]
        else:
            first_tr = table.find("tr")
            if first_tr and first_tr.find_all("th"):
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
        elif "CURRENT" in h or "CLOSE" in h or "PRICE" in h:
            col_idx["close"] = i
        elif "CHANGE" in h and "%" in h:
            col_idx["change_pct"] = i
        elif "CHANGE" in h:
            col_idx["change"] = i
        elif "VOLUME" in h:
            col_idx["volume"] = i

    # Default PSX Market Watch / Trading Board column layout if fragment has no <thead>
    if "symbol" not in col_idx or "close" not in col_idx:
        col_idx = {
            "symbol": 0,
            "sector": 1,
            "listed_in": 2,
            "ldcp": 3,
            "open": 4,
            "high": 5,
            "low": 6,
            "close": 7,
            "change": 8,
            "change_pct": 9,
            "volume": 10,
        }

    stocks: dict[str, dict] = {}
    body_rows = (table.find("tbody").find_all("tr") if (table and table.find("tbody")) else rows)

    for row in body_rows:
        cells = row.find_all("td")
        if len(cells) < 7:
            continue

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


def fetch_market_watch(directory: dict[str, dict]) -> dict[str, dict]:
    """Tries PSX Market Watch and official AJAX board fallbacks with X-Req-Id authentication."""
    endpoints = [
        ("https://dps.psx.com.pk/market-watch", False),
        ("https://dps.psx.com.pk/market-watch", True),
        ("https://dps.psx.com.pk/trading-board/REG/main", True),
        ("https://dps.psx.com.pk/screener", False),
    ]

    for url, is_ajax in endpoints:
        print(f"   Trying {url} (ajax={is_ajax})...")
        resp = CLIENT.get(url, timeout=35, ajax=is_ajax)
        if not resp or resp.status_code != 200:
            continue

        stocks = parse_board_html(resp.text, directory)
        if len(stocks) >= 50:
            print(f"   Success: parsed {len(stocks)} stocks from {url}.")
            return stocks
        print(f"   [WARN] {url} returned HTTP 200 but only {len(stocks)} rows parsed.")

    raise RuntimeError("Failed to fetch daily OHLCV board from all PSX endpoints.")


def fetch_52_week_range(symbol: str) -> tuple[str, float, float, str]:
    """Fetches 52-week low and high from https://dps.psx.com.pk/company/<SYMBOL>."""
    # Gentle jitter to avoid triggering PSX burst throttling
    time.sleep(random.uniform(0.15, 0.35))
    url = f"https://dps.psx.com.pk/company/{symbol}"
    resp = CLIENT.get(url, timeout=25, ajax=False, log_errors=False)
    if not resp or resp.status_code != 200:
        return symbol, 0.0, 0.0, ""

    soup = BeautifulSoup(resp.text, "lxml")

    name_el = soup.select_one(".quote__name")
    comp_name = re.sub(r"\s+", " ", name_el.get_text(" ", strip=True)).strip() if name_el else ""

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
    print("1. Initializing PSX session & X-Req-Id token...")
    CLIENT.refresh_token(force=True)

    prev_stocks = load_previous_snapshot(OUTPUT_PATH)
    directory = fetch_symbol_directory()
    print(f"   Loaded {len(directory)} symbols from PSX directory.")

    print("2. Fetching daily OHLCV from PSX Market Watch...")
    stocks = fetch_market_watch(directory)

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

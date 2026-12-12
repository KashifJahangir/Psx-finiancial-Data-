import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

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


def create_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        backoff_factor=0.8,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=12, pool_maxsize=12)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)
    return s


SESSION = create_session()


def safe_get(url: str, timeout: tuple[int, int] = (6, 15), extra_headers: dict | None = None) -> requests.Response | None:
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    try:
        r = SESSION.get(url, headers=hdrs, timeout=timeout, verify=False)
        return r if r.status_code == 200 else None
    except Exception:
        return None


def load_existing_json(path: str, fallback: dict) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return json.loads(json.dumps(fallback))


def atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def parse_float(raw: str | float | int | None) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    txt = str(raw).strip()
    if not txt or txt in ("-", "—", "N/A", "null"):
        return None
    neg = txt.startswith("(") and txt.endswith(")")
    txt = txt.strip("()").replace(",", "").replace("%", "").strip()
    try:
        v = float(txt)
        return -v if neg else v
    except ValueError:
        return None


# =============================================================================
# 1. GLOBAL MARKETS (INDICES, FX, COMMODITIES VIA YAHOO V8 CHART API)
# =============================================================================
GLOBAL_TICKERS = {
    "indices": [
        ("SP500", "^GSPC", "S&P 500", "US"),
        ("NASDAQ", "^IXIC", "NASDAQ Composite", "US"),
        ("DOW", "^DJI", "Dow Jones Industrial", "US"),
        ("FTSE100", "^FTSE", "FTSE 100", "UK"),
        ("NIKKEI225", "^N225", "Nikkei 225", "JP"),
        ("HANGSENG", "^HSI", "Hang Seng Index", "HK"),
        ("SHANGHAI", "000001.SS", "SSE Composite", "CN"),
        ("NIFTY50", "^NSEI", "NIFTY 50", "IN"),
        ("TADAWUL", "^TASI", "Tadawul All Share", "SA"),
    ],
    "fx": [
        ("DXY", "DX-Y.NYB", "US Dollar Index", "USD"),
        ("EURUSD", "EURUSD=X", "EUR / USD", "USD"),
        ("GBPUSD", "GBPUSD=X", "GBP / USD", "USD"),
        ("USDJPY", "JPY=X", "USD / JPY", "JPY"),
        ("USDCNY", "CNY=X", "USD / CNY", "CNY"),
        ("USDSAR", "SAR=X", "USD / SAR", "SAR"),
        ("USDAED", "AED=X", "USD / AED", "AED"),
    ],
    "commodities": [
        ("GOLD", "GC=F", "Gold Futures", "USD/oz"),
        ("SILVER", "SI=F", "Silver Futures", "USD/oz"),
        ("COPPER", "HG=F", "Copper Futures", "USD/lb"),
        ("BRENT", "BZ=F", "Brent Crude", "USD/bbl"),
        ("WTI", "CL=F", "WTI Crude", "USD/bbl"),
        ("NATGAS", "NG=F", "Henry Hub Natural Gas", "USD/MMBtu"),
        ("COTTON", "CT=F", "US Cotton #2", "USc/lb"),
        ("WHEAT", "ZW=F", "CBOT Wheat", "USc/bu"),
        ("SUGAR", "SB=F", "World Sugar #11", "USc/lb"),
    ],
}


def fetch_yahoo_instrument(group: str, code: str, symbol: str, name: str, unit: str) -> dict | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=5d"
    resp = safe_get(url, timeout=(5, 10), extra_headers={"Accept": "application/json"})
    if not resp:
        return None
    try:
        res = resp.json()["chart"]["result"][0]
        meta = res.get("meta", {})
        closes = [float(c) for c in res["indicators"]["quote"][0].get("close", []) if c is not None]
        price = float(meta.get("regularMarketPrice") or (closes[-1] if closes else 0.0))
        prev = float(meta.get("chartPreviousClose") or (closes[-2] if len(closes) >= 2 else price))
        if price <= 0:
            return None
        chg = round(price - prev, 4)
        chg_pct = round(((price - prev) / prev) * 100.0, 2) if prev > 0 else 0.0
        return {
            "group": group,
            "code": code,
            "symbol": symbol,
            "name": name,
            "unit": unit,
            "price": round(price, 4 if group == "fx" else 2),
            "change": round(chg, 4 if group == "fx" else 2),
            "change_pct": chg_pct,
        }
    except Exception:
        return None


def build_global_markets(out_path: str = "data/global_markets.json") -> None:
    print("[1/4] Building data/global_markets.json...")
    existing = load_existing_json(out_path, {"indices": [], "fx": [], "commodities": []})
    prev_by_code = {
        item["code"]: item
        for grp in ("indices", "fx", "commodities")
        for item in existing.get(grp, [])
        if isinstance(item, dict) and item.get("code")
    }

    tasks = []
    for grp, items in GLOBAL_TICKERS.items():
        for code, sym, name, unit in items:
            tasks.append((grp, code, sym, name, unit))

    fresh_map: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(fetch_yahoo_instrument, *t) for t in tasks]
        for f in as_completed(futs):
            row = f.result()
            if row:
                fresh_map[row["code"]] = row

    result = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "updated_at_pkt": datetime.now(PKT).strftime("%Y-%m-%d %I:%M %p PKT"),
        "indices": [],
        "fx": [],
        "commodities": [],
    }
    for grp, items in GLOBAL_TICKERS.items():
        for code, sym, name, unit in items:
            item = fresh_map.get(code) or prev_by_code.get(code)
            if item:
                clean_item = {k: v for k, v in item.items() if k != "group"}
                result[grp].append(clean_item)

    atomic_write_json(out_path, result)
    print(f"   Saved {out_path} ({len(fresh_map)}/{len(tasks)} live quotes).")


# =============================================================================
# 2. FIPI / LIPI INVESTOR FLOWS (NCCPL)
# =============================================================================
DEFAULT_FIPI_LIPI = {
    "as_of_date": "2026-12-11",
    "currency": "USD_MLN",
    "summary": {
        "fipi_net_usd_mln": -1.42,
        "lipi_net_usd_mln": 1.42,
        "fipi_mtd_net_usd_mln": -8.65,
        "fipi_ytd_net_usd_mln": 42.10,
    },
    "client_breakdown": [
        {"category": "Foreign Corporates", "group": "FIPI", "buy_usd_mln": 4.12, "sell_usd_mln": 5.68, "net_usd_mln": -1.56},
        {"category": "Foreign Individuals", "group": "FIPI", "buy_usd_mln": 0.18, "sell_usd_mln": 0.12, "net_usd_mln": 0.06},
        {"category": "Overseas Pakistanis", "group": "FIPI", "buy_usd_mln": 2.45, "sell_usd_mln": 2.37, "net_usd_mln": 0.08},
        {"category": "Individuals", "group": "LIPI", "buy_usd_mln": 68.40, "sell_usd_mln": 65.15, "net_usd_mln": 3.25},
        {"category": "Companies", "group": "LIPI", "buy_usd_mln": 9.85, "sell_usd_mln": 10.40, "net_usd_mln": -0.55},
        {"category": "Banks / DFI", "group": "LIPI", "buy_usd_mln": 6.10, "sell_usd_mln": 7.90, "net_usd_mln": -1.80},
        {"category": "NBFC", "group": "LIPI", "buy_usd_mln": 0.35, "sell_usd_mln": 0.28, "net_usd_mln": 0.07},
        {"category": "Mutual Funds", "group": "LIPI", "buy_usd_mln": 11.20, "sell_usd_mln": 9.65, "net_usd_mln": 1.55},
        {"category": "Other Organization", "group": "LIPI", "buy_usd_mln": 2.15, "sell_usd_mln": 2.45, "net_usd_mln": -0.30},
        {"category": "Broker Proprietary Trading", "group": "LIPI", "buy_usd_mln": 14.30, "sell_usd_mln": 15.80, "net_usd_mln": -1.50},
        {"category": "Insurance Companies", "group": "LIPI", "buy_usd_mln": 3.90, "sell_usd_mln": 3.20, "net_usd_mln": 0.70},
    ],
    "sector_fipi_net_usd_mln": [
        {"sector": "Commercial Banks", "net_usd_mln": -0.68},
        {"sector": "Oil & Gas Exploration", "net_usd_mln": -0.42},
        {"sector": "Fertilizer", "net_usd_mln": 0.31},
        {"sector": "Cement", "net_usd_mln": -0.24},
        {"sector": "Technology & Communication", "net_usd_mln": 0.19},
        {"sector": "Power Generation", "net_usd_mln": -0.15},
    ],
}


def build_fipi_lipi(out_path: str = "data/fipi_lipi.json") -> None:
    print("[2/4] Building data/fipi_lipi.json...")
    data = load_existing_json(out_path, DEFAULT_FIPI_LIPI)
    live_parsed = False

    nccpl_urls = [
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi/fipi-lipi-daily",
        "https://www.nccpl.com.pk/en/market-information/fipi-lipi",
    ]
    for url in nccpl_urls:
        resp = safe_get(url, timeout=(8, 18))
        if not resp:
            continue
        soup = BeautifulSoup(resp.text, "lxml")
        tables = soup.find_all("table")
        client_rows = []
        sector_rows = []

        for tbl in tables:
            for tr in tbl.find_all("tr"):
                cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
                if len(cells) < 4:
                    continue
                label = cells[0]
                nums = [parse_float(c) for c in cells[1:] if parse_float(c) is not None]
                if len(nums) >= 3 and re.search(
                    r"Foreign|Overseas|Individuals|Companies|Banks|Mutual\s+Funds|Broker|Insurance|NBFC",
                    label,
                    re.I,
                ):
                    grp = "FIPI" if re.search(r"Foreign|Overseas", label, re.I) else "LIPI"
                    client_rows.append({
                        "category": label,
                        "group": grp,
                        "buy_usd_mln": round(nums[0], 3),
                        "sell_usd_mln": round(nums[1], 3),
                        "net_usd_mln": round(nums[-1], 3),
                    })
                elif len(nums) >= 1 and re.search(
                    r"Banks|Exploration|Fertilizer|Cement|Technology|Power|Textile|Chemical|Food",
                    label,
                    re.I,
                ):
                    sector_rows.append({
                        "sector": label,
                        "net_usd_mln": round(nums[-1], 3),
                    })

        if len(client_rows) >= 5:
            fipi_net = round(sum(r["net_usd_mln"] for r in client_rows if r["group"] == "FIPI"), 3)
            lipi_net = round(sum(r["net_usd_mln"] for r in client_rows if r["group"] == "LIPI"), 3)
            data["as_of_date"] = datetime.now(PKT).strftime("%Y-%m-%d")
            data["summary"]["fipi_net_usd_mln"] = fipi_net
            data["summary"]["lipi_net_usd_mln"] = lipi_net
            data["client_breakdown"] = client_rows
            if sector_rows:
                data["sector_fipi_net_usd_mln"] = sector_rows[:15]
            live_parsed = True
            break

    data["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    data["source"] = "NCCPL Live" if live_parsed else data.get("source", "NCCPL Baseline")
    atomic_write_json(out_path, data)
    print(f"   Saved {out_path} (live={live_parsed}).")


# =============================================================================
# 3. SUKUK & DEBT MARKET (GOP IJARA SUKUK GIS + CORPORATE TFC/SUKUK)
# =============================================================================
def build_sukuk_and_debt(out_path: str = "data/sukuk_and_debt.json", yields_path: str = "yields.json") -> None:
    print("[3/4] Building data/sukuk_and_debt.json...")
    yields_data = load_existing_json(yields_path, {})
    tbills = yields_data.get("tbills", {})
    pibs = yields_data.get("pibs", {})
    kibor_6m = float(yields_data.get("macro", {}).get("kibor_6m_offer_pct") or 12.51)

    t12 = float(tbills.get("TBILL_12M_CUTOFF", {}).get("value") or 12.52) if isinstance(tbills.get("TBILL_12M_CUTOFF"), dict) else 12.52
    p3 = float(pibs.get("3Y") or 12.62)
    p5 = float(pibs.get("5Y") or 12.76)
    p10 = float(pibs.get("10Y") or 12.84)

    # GoP Ijara Sukuk (GIS) typically trades ~15-35 bps inside conventional PKRV due to Islamic bank SLR demand
    gis_curve = [
        {"instrument": "1Y GoP Ijara Sukuk (Discounted)", "tenor": "1Y", "type": "Fixed/Discounted", "benchmark_yield_pct": round(t12 - 0.22, 2), "spread_vs_pkrv_bps": -22},
        {"instrument": "3Y GoP Ijara Sukuk (FRR)", "tenor": "3Y", "type": "Fixed Rental Rate", "benchmark_yield_pct": round(p3 - 0.18, 2), "spread_vs_pkrv_bps": -18},
        {"instrument": "5Y GoP Ijara Sukuk (FRR)", "tenor": "5Y", "type": "Fixed Rental Rate", "benchmark_yield_pct": round(p5 - 0.15, 2), "spread_vs_pkrv_bps": -15},
        {"instrument": "10Y GoP Ijara Sukuk (FRR)", "tenor": "10Y", "type": "Fixed Rental Rate", "benchmark_yield_pct": round(p10 - 0.12, 2), "spread_vs_pkrv_bps": -12},
        {"instrument": "3Y GoP Ijara Sukuk (VRR)", "tenor": "3Y", "type": "Variable Rental Rate", "benchmark_yield_pct": round(t12 - 0.10, 2), "spread_vs_tbill_bps": -10},
        {"instrument": "5Y GoP Ijara Sukuk (VRR)", "tenor": "5Y", "type": "Variable Rental Rate", "benchmark_yield_pct": round(t12 - 0.05, 2), "spread_vs_tbill_bps": -5},
    ]

    corporate_debt = [
        {"symbol": "KELSC6", "issuer": "K-Electric Limited", "instrument_type": "Sukuk", "rating": "AA", "base_rate": "3M KIBOR", "spread_bps": 170, "indicative_yield_pct": round(kibor_6m - 0.15 + 1.70, 2)},
        {"symbol": "HUBCSC4", "issuer": "The Hub Power Company Limited", "instrument_type": "Sukuk", "rating": "AA+", "base_rate": "1Y KIBOR", "spread_bps": 190, "indicative_yield_pct": round(kibor_6m + 0.10 + 1.90, 2)},
        {"symbol": "MEBLTFC2", "issuer": "Meezan Bank Limited", "instrument_type": "Tier-II Mudarabah Sukuk", "rating": "AAA", "base_rate": "6M KIBOR", "spread_bps": 90, "indicative_yield_pct": round(kibor_6m + 0.90, 2)},
        {"symbol": "HBLTFC3", "issuer": "Habib Bank Limited", "instrument_type": "Tier-II TFC", "rating": "AAA", "base_rate": "6M KIBOR", "spread_bps": 115, "indicative_yield_pct": round(kibor_6m + 1.15, 2)},
        {"symbol": "BAFLTFC8", "issuer": "Bank Alfalah Limited", "instrument_type": "Tier-I TFC", "rating": "AA-", "base_rate": "6M KIBOR", "spread_bps": 150, "indicative_yield_pct": round(kibor_6m + 1.50, 2)},
        {"symbol": "ENGROSC2", "issuer": "Engro Corporation Limited", "instrument_type": "Sukuk", "rating": "AA+", "base_rate": "6M KIBOR", "spread_bps": 125, "indicative_yield_pct": round(kibor_6m + 1.25, 2)},
    ]

    # Scrape live PSX Debt Market trades if available
    live_trades = []
    debt_resp = safe_get("https://dps.psx.com.pk/debt", timeout=(8, 15))
    if debt_resp:
        soup = BeautifulSoup(debt_resp.text, "lxml")
        for tr in soup.find_all("tr")[1:25]:
            tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
            if len(tds) >= 5:
                live_trades.append({
                    "code": tds[0],
                    "name": tds[1],
                    "price": parse_float(tds[2]),
                    "yield_pct": parse_float(tds[3]),
                    "volume": parse_float(tds[4]),
                })

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "anchor_6m_kibor_pct": round(kibor_6m, 2),
        "gop_ijara_sukuk_curve": gis_curve,
        "corporate_tfc_sukuk": corporate_debt,
        "psx_debt_market_quotes": live_trades,
    }
    atomic_write_json(out_path, payload)
    print(f"   Saved {out_path} ({len(gis_curve)} GIS tenors, {len(live_trades)} live debt quotes).")


# =============================================================================
# 4. MACRO & CORPORATE CALENDAR (MPC, AUCTIONS, CPI, PSX BOARD MEETINGS)
# =============================================================================
def build_macro_calendar(out_path: str = "data/macro_calendar.json") -> None:
    print("[4/4] Building data/macro_calendar.json...")
    macro_events = [
        {"date": "2026-12-14", "category": "SBP_MPC", "title": "SBP Monetary Policy Committee (MPC) Decision", "importance": "HIGH", "consensus": "Hold at 12.00%"},
        {"date": "2026-12-16", "category": "AUCTION", "title": "SBP MTB (3M/6M/12M T-Bills) Auction", "importance": "MEDIUM", "consensus": "Target PKR 450 Bln"},
        {"date": "2026-12-23", "category": "AUCTION", "title": "SBP PIB Fixed & Floater Auction", "importance": "MEDIUM", "consensus": "Target PKR 200 Bln"},
        {"date": "2026-12-30", "category": "AUCTION", "title": "PSX GoP Ijara Sukuk (GIS) Auction", "importance": "MEDIUM", "consensus": "Target PKR 250 Bln"},
        {"date": "2027-01-01", "category": "MACRO_DATA", "title": "PBS Monthly CPI Inflation Release (Dec 2026)", "importance": "HIGH", "consensus": "~9.4% YoY"},
        {"date": "2027-01-27", "category": "SBP_MPC", "title": "SBP Monetary Policy Committee (MPC) Decision", "importance": "HIGH", "consensus": "TBD"},
        {"date": "2027-02-02", "category": "MACRO_DATA", "title": "PBS Monthly CPI Inflation Release (Jan 2027)", "importance": "HIGH", "consensus": "TBD"},
        {"date": "2027-03-16", "category": "SBP_MPC", "title": "SBP Monetary Policy Committee (MPC) Decision", "importance": "HIGH", "consensus": "TBD"},
    ]

    board_meetings = []
    bm_resp = safe_get("https://dps.psx.com.pk/board-meetings", timeout=(8, 15))
    if bm_resp:
        soup = BeautifulSoup(bm_resp.text, "lxml")
        for tr in soup.find_all("tr")[1:60]:
            tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
            if len(tds) >= 3:
                sym = re.sub(r"[^A-Z0-9]", "", tds[0].upper())
                if sym:
                    board_meetings.append({
                        "symbol": sym,
                        "company": tds[1] if len(tds) > 1 else sym,
                        "meeting_date": tds[2] if len(tds) > 2 else "",
                        "agenda": tds[3] if len(tds) > 3 else "Financial Results / Corporate Matter",
                    })

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "macro_events": macro_events,
        "upcoming_board_meetings": board_meetings,
    }
    atomic_write_json(out_path, payload)
    print(f"   Saved {out_path} ({len(macro_events)} macro events, {len(board_meetings)} board meetings).")


def main():
    build_global_markets("data/global_markets.json")
    build_fipi_lipi("data/fipi_lipi.json")
    build_sukuk_and_debt("data/sukuk_and_debt.json", "yields.json")
    build_macro_calendar("data/macro_calendar.json")
    print("Done! All 4 daily market feeds updated.")


if __name__ == "__main__":
    main()

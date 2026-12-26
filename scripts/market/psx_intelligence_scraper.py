#!/usr/bin/env python3
"""
PakX Unified Daily Market & Intelligence Scraper ($0 CI Stack).

Single canonical writer for:
  1. data/global_markets.json        — Global indices, FX & commodities (Yahoo Finance v8 API)
  2. data/sukuk_and_debt.json        — GoP Ijara Sukuk curve + Corporate TFC/Sukuk + PSX Debt quotes
  3. data/macro_calendar.json        — SBP MPC / auctions / CPI schedule + live PSX Board Meetings
  4. data/insider_and_shareholding.json — PSX Rule 5.6.1/5.6.4 insider trades + major shareholding
  5. data/financial_news_wire.json   — Profit / Dawn / Business Recorder RSS with dynamic PSX ticker tagging

Usage:
  python scripts/psx_intelligence_scraper.py --assets-dir data --yields-path yields.json --fundamentals PSX_All_Fundamentals.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import xml.etree.ElementTree as ET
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
TIMEOUT = 18

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

ENTITY_TICKER_MAP = {
    "OGDC": ["ogdc", "oil & gas development", "oil and gas development"],
    "PPL": ["pakistan petroleum", " ppl "],
    "MARI": ["mari energies", "mari petroleum"],
    "POL": ["pakistan oilfields"],
    "PSO": ["pakistan state oil", " pso "],
    "HUBC": ["hub power", "hubco"],
    "KEL": ["k-electric", "karachi electric"],
    "MEBL": ["meezan bank"],
    "HBL": ["habib bank", " hbl "],
    "UBL": ["united bank", " ubl "],
    "MCB": ["mcb bank", "muslim commercial bank"],
    "BAHL": ["bank al habib"],
    "BAFL": ["bank alfalah"],
    "NBP": ["national bank of pakistan", " nbp "],
    "ABL": ["allied bank"],
    "LUCK": ["lucky cement", "lucky core"],
    "MLCF": ["maple leaf cement"],
    "DGKC": ["dg khan cement", "d.g. khan cement"],
    "FCCL": ["fauji cement"],
    "FFC": ["fauji fertilizer"],
    "EFERT": ["engro fertilizers"],
    "ENGROH": ["engro holdings", "engro corp", "engro corporation"],
    "SYS": ["systems limited"],
    "TRG": ["trg pakistan"],
    "INDU": ["indus motor", "toyota indus"],
    "HCAR": ["honda atlas"],
    "SAZEW": ["sazgar engineering"],
    "SNGP": ["sui northern"],
    "SSGC": ["sui southern"],
    "PAEL": ["pak elektron"],
    "SEARL": ["searle company"],
    "GLAXO": ["glaxosmithkline", "gsk pakistan"],
    "NESTLE": ["nestle pakistan"],
    "ATRL": ["attock refinery"],
    "NRL": ["national refinery"],
    "PRL": ["pakistan refinery"],
    "ISL": ["international steels"],
    "MUGHAL": ["mughal iron", "mughal steel"],
    "AIRLINK": ["air link communication", "airlink"],
}

RSS_SOURCES = [
    ("Profit by Pakistan Today", "https://profit.pakistantoday.com.pk/feed/"),
    ("Dawn Business", "https://www.dawn.com/feeds/business"),
    ("Business Recorder", "https://www.brecorder.com/feeds/latest-news"),
]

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

DEFAULT_MACRO_EVENTS = [
    {"date": "2026-12-14", "category": "SBP_MPC", "title": "SBP Monetary Policy Committee (MPC) Decision", "importance": "HIGH", "consensus": "Hold at 12.00%"},
    {"date": "2026-12-16", "category": "AUCTION", "title": "SBP MTB (3M/6M/12M T-Bills) Auction", "importance": "MEDIUM", "consensus": "Target PKR 450 Bln"},
    {"date": "2026-12-23", "category": "AUCTION", "title": "SBP PIB Fixed & Floater Auction", "importance": "MEDIUM", "consensus": "Target PKR 200 Bln"},
    {"date": "2026-12-30", "category": "AUCTION", "title": "PSX GoP Ijara Sukuk (GIS) Auction", "importance": "MEDIUM", "consensus": "Target PKR 250 Bln"},
    {"date": "2027-01-01", "category": "MACRO_DATA", "title": "PBS Monthly CPI Inflation Release (Dec 2026)", "importance": "HIGH", "consensus": "~9.4% YoY"},
    {"date": "2027-01-27", "category": "SBP_MPC", "title": "SBP Monetary Policy Committee (MPC) Decision", "importance": "HIGH", "consensus": "TBD"},
    {"date": "2027-02-02", "category": "MACRO_DATA", "title": "PBS Monthly CPI Inflation Release (Jan 2027)", "importance": "HIGH", "consensus": "TBD"},
    {"date": "2027-03-16", "category": "SBP_MPC", "title": "SBP Monetary Policy Committee (MPC) Decision", "importance": "HIGH", "consensus": "TBD"},
]


def load_json(path: str, default):
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            print(f"[psx_intel] Warning reading {path}: {exc}")
    return default


def save_json_atomic(path: str, payload) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def parse_float(raw) -> float | None:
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


def create_http_session() -> requests.Session:
    sess = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        backoff_factor=0.6,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=12, pool_maxsize=12)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    sess.headers.update(HEADERS)
    return sess


def create_dps_session() -> requests.Session:
    sess = create_http_session()
    try:
        r = sess.get("https://dps.psx.com.pk/", timeout=TIMEOUT)
        if r.status_code == 200:
            m = re.search(r"""["']?_k["']?\s*:\s*["']([^"']+)["']""", r.text)
            if m:
                sess.headers["X-Req-Id"] = m.group(1)
    except Exception as exc:
        print(f"[psx_intel] DPS session handshake warning: {exc}")
    return sess


def normalize_date(raw: str) -> str:
    s = (raw or "").strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def fetch_psx_announcements(sess: requests.Session, count: int = 200) -> list[dict]:
    rows_out = []
    html = ""
    try:
        r = sess.post(
            "https://dps.psx.com.pk/announcements",
            data={"type": "C", "symbol": "", "query": "", "count": str(count), "offset": "0", "page": "annc"},
            headers={"Referer": "https://dps.psx.com.pk/announcements/companies", "X-Requested-With": "XMLHttpRequest"},
            timeout=TIMEOUT,
        )
        if r.status_code == 200 and "<tr" in r.text:
            html = r.text
    except Exception as exc:
        print(f"[psx_intel] PSX announcements POST warning: {exc}")

    if not html:
        try:
            r = sess.get("https://dps.psx.com.pk/announcements", timeout=TIMEOUT)
            if r.status_code == 200:
                html = r.text
        except Exception as exc:
            print(f"[psx_intel] PSX announcements GET fallback warning: {exc}")
            return []

    soup = BeautifulSoup(html, "lxml")
    for tr in soup.select("tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue
        texts = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in tds]
        pdf_url = None
        for a in tr.find_all("a", href=True):
            href = a["href"].strip()
            if ".pdf" in href.lower() or "/download/document/" in href.lower():
                pdf_url = urljoin("https://dps.psx.com.pk/", href)
                break

        date_str = texts[0]
        symbol = ""
        company = ""
        title = ""
        if len(texts) >= 5:
            if re.match(r"^[A-Z0-9.-]{2,12}$", texts[2]):
                symbol, company, title = texts[2].upper(), texts[3], texts[4]
            elif re.match(r"^[A-Z0-9.-]{2,12}$", texts[1]):
                symbol, company, title = texts[1].upper(), texts[2], texts[3]
        if symbol and title:
            rows_out.append({
                "date": normalize_date(date_str),
                "symbol": symbol,
                "company": company,
                "title": title,
                "pdf_url": pdf_url,
            })
    return rows_out


def fetch_board_meetings_fallback(sess: requests.Session) -> list[dict]:
    meetings = []
    try:
        r = sess.get("https://dps.psx.com.pk/board-meetings", timeout=TIMEOUT)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "lxml")
        for tr in soup.select("table tbody tr")[:60]:
            tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
            if len(tds) >= 3:
                sym = re.sub(r"[^A-Z0-9]", "", tds[0].upper())
                if sym:
                    meetings.append({
                        "date": normalize_date(tds[2]),
                        "symbol": sym,
                        "company": tds[1] if len(tds) > 1 else sym,
                        "agenda": tds[3] if len(tds) > 3 else "Financial Results / Corporate Matter",
                    })
    except Exception as exc:
        print(f"[psx_intel] Board meetings page fallback warning: {exc}")
    return meetings


def extract_board_meetings_and_insiders(announcements: list[dict]) -> tuple[list[dict], list[dict]]:
    board_meetings = []
    insider_txs = []

    for item in announcements:
        title = item["title"]
        t_low = title.lower()

        if "board meeting" in t_low:
            board_meetings.append({
                "date": item["date"],
                "symbol": item["symbol"],
                "company": item["company"],
                "agenda": title,
            })

        if (
            "5.6.1" in t_low
            or "5.6.4" in t_low
            or "disclosure of interest by a director" in t_low
            or "transaction of shares" in t_low
            or "substantial shareholder" in t_low
        ):
            action = (
                "BUY" if ("buy" in t_low or "purchase" in t_low or "acquir" in t_low)
                else "SELL" if ("sell" in t_low or "sale" in t_low or "dispos" in t_low)
                else "DISCLOSED"
            )
            role = "Director / CEO / Executive"
            if "ceo" in t_low or "chief executive" in t_low:
                role = "CEO / Executive"
            elif "substantial" in t_low:
                role = "Substantial Shareholder (>10%)"
            elif "spouse" in t_low:
                role = "Director / Spouse"

            insider_txs.append({
                "date": item["date"],
                "symbol": item["symbol"],
                "insider_name": item["company"],
                "role": role,
                "action": action,
                "shares": None,
                "price": None,
                "post_holding_pct": None,
                "source_pdf_url": item["pdf_url"],
            })

    return board_meetings[:40], insider_txs[:60]


def extract_major_shareholding(fundamentals_path: str) -> dict[str, list[dict]]:
    if not fundamentals_path or not os.path.exists(fundamentals_path):
        return {}
    raw = load_json(fundamentals_path, {})
    stocks = raw["stocks"] if isinstance(raw, dict) and isinstance(raw.get("stocks"), list) else (raw if isinstance(raw, list) else [])
    major_holders: dict[str, list[dict]] = {}
    for rec in stocks:
        if not isinstance(rec, dict):
            continue
        sym = str(rec.get("symbol") or "").upper()
        if not sym:
            continue
        sa = rec.get("saCompany") or rec.get("sa_company") or {}
        holders = []
        if isinstance(sa, dict):
            for k, v in sa.items():
                if re.search(r"insider|institution|sponsor|major|holding", str(k), re.I) and v:
                    holders.append({"category": str(k), "value": str(v)})
        ff_pct = rec.get("freeFloatPct") if "freeFloatPct" in rec else rec.get("free_float_pct")
        if isinstance(ff_pct, (int, float)) and 0 <= ff_pct <= 100:
            holders.append({"category": "Sponsor / Non-Free-Float (>10% Block)", "pct": round(100.0 - float(ff_pct), 2)})
            holders.append({"category": "Free Float", "pct": round(float(ff_pct), 2)})
        if holders:
            major_holders[sym] = holders
    return major_holders


def build_sukuk_and_debt(sess: requests.Session, yields_path: str, existing: dict) -> dict:
    yields_doc = load_json(yields_path, {})
    macro = yields_doc.get("macro") or {}
    kibor_6m = float(macro.get("kibor_6m_offer_pct") or 12.50)

    def _pkrv(tenor: str, default: float) -> float:
        pkrv = yields_doc.get("pkrv") or {}
        val = pkrv.get(tenor)
        if isinstance(val, dict):
            val = val.get("value")
        parsed = parse_float(val)
        return parsed if parsed and parsed > 0 else default

    gis_curve = [
        {"tenor": "1Y GIS (Discounted)", "type": "Fixed / Zero-Coupon", "yield_pct": round(_pkrv("1Y", kibor_6m - 0.55), 2), "shariah_compliant": True},
        {"tenor": "3Y GIS (Fixed Rental)", "type": "Fixed Rental Rate", "yield_pct": round(_pkrv("3Y", kibor_6m - 0.30), 2), "shariah_compliant": True},
        {"tenor": "5Y GIS (Fixed Rental)", "type": "Fixed Rental Rate", "yield_pct": round(_pkrv("5Y", kibor_6m - 0.10), 2), "shariah_compliant": True},
        {"tenor": "5Y GIS (Variable Rate)", "type": "6M T-Bill Benchmark", "yield_pct": round(kibor_6m - 0.35, 2), "shariah_compliant": True},
        {"tenor": "10Y GIS (Fixed Rental)", "type": "Fixed Rental Rate", "yield_pct": round(_pkrv("10Y", kibor_6m + 0.35), 2), "shariah_compliant": True},
        {"tenor": "10Y GIS (Variable Rate)", "type": "6M T-Bill Benchmark", "yield_pct": round(kibor_6m - 0.20, 2), "shariah_compliant": True},
    ]

    corporate_debt = [
        {"symbol": "KELSC5", "issuer": "K-Electric Limited", "instrument_type": "Sukuk", "rating": "AA+", "base_rate": "3M KIBOR", "spread_bps": 170, "indicative_yield_pct": round(kibor_6m + 1.70, 2)},
        {"symbol": "MEBLSC2", "issuer": "Meezan Bank Limited", "instrument_type": "Tier-II Sukuk", "rating": "AAA", "base_rate": "6M KIBOR", "spread_bps": 90, "indicative_yield_pct": round(kibor_6m + 0.90, 2)},
        {"symbol": "HBLTFC3", "issuer": "Habib Bank Limited", "instrument_type": "Tier-II TFC", "rating": "AAA", "base_rate": "6M KIBOR", "spread_bps": 115, "indicative_yield_pct": round(kibor_6m + 1.15, 2)},
        {"symbol": "BAFLTFC8", "issuer": "Bank Alfalah Limited", "instrument_type": "Tier-I TFC", "rating": "AA-", "base_rate": "6M KIBOR", "spread_bps": 150, "indicative_yield_pct": round(kibor_6m + 1.50, 2)},
        {"symbol": "ENGROSC2", "issuer": "Engro Corporation Limited", "instrument_type": "Sukuk", "rating": "AA+", "base_rate": "6M KIBOR", "spread_bps": 125, "indicative_yield_pct": round(kibor_6m + 1.25, 2)},
    ]

    quotes = []
    for url in ("https://dps.psx.com.pk/debt-market", "https://dps.psx.com.pk/debt"):
        try:
            r = sess.get(url, timeout=TIMEOUT)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "lxml")
            for tr in soup.select("table tbody tr")[:50]:
                cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in tr.find_all("td")]
                if len(cells) >= 4 and cells[0]:
                    quotes.append({
                        "symbol": cells[0],
                        "name": cells[1],
                        "price_or_yield": cells[2],
                        "volume": cells[3],
                    })
            if quotes:
                break
        except Exception as exc:
            print(f"[psx_intel] Debt market scrape warning ({url}): {exc}")

    return {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "anchor_6m_kibor_pct": round(kibor_6m, 2),
        "gop_ijara_sukuk_curve": gis_curve,
        "corporate_tfc_sukuk": corporate_debt,
        "psx_debt_market_quotes": quotes if quotes else existing.get("psx_debt_market_quotes", []),
    }


def build_ticker_matcher(fundamentals_path: str) -> dict[str, list[str]]:
    matcher = {sym: list(kws) for sym, kws in ENTITY_TICKER_MAP.items()}
    if not fundamentals_path or not os.path.exists(fundamentals_path):
        return matcher
    raw = load_json(fundamentals_path, {})
    stocks = raw["stocks"] if isinstance(raw, dict) and isinstance(raw.get("stocks"), list) else (raw if isinstance(raw, list) else [])
    for rec in stocks:
        if not isinstance(rec, dict):
            continue
        sym = str(rec.get("symbol") or "").upper()
        name = str(rec.get("name") or "").strip().lower()
        if not sym or len(sym) < 3:
            continue
        cleaned_name = re.sub(r"\b(limited|ltd\.?|pakistan|company|corp\.?|corporation)\b", "", name).strip()
        if len(cleaned_name) >= 7:
            matcher.setdefault(sym, [])
            if cleaned_name not in matcher[sym]:
                matcher[sym].append(cleaned_name)
    return matcher


def tag_tickers(text: str, matcher: dict[str, list[str]]) -> list[str]:
    hay = f" {(text or '').lower()} "
    matched = []
    for sym, kws in matcher.items():
        if any(kw in hay for kw in kws):
            matched.append(sym)
    return sorted(set(matched))[:8]


def scrape_financial_news_rss(sess: requests.Session, matcher: dict[str, list[str]]) -> list[dict]:
    articles = []
    seen = set()
    for source_name, feed_url in RSS_SOURCES:
        try:
            r = sess.get(feed_url, timeout=TIMEOUT)
            if r.status_code != 200 or not r.text.strip():
                continue
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:25]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                desc = BeautifulSoup(item.findtext("description") or "", "lxml").get_text(" ", strip=True)[:220]
                if not title or title.lower() in seen:
                    continue
                seen.add(title.lower())
                articles.append({
                    "source": source_name,
                    "title": title,
                    "summary": desc,
                    "url": link,
                    "published_at": pub,
                    "tickers": tag_tickers(f"{title} {desc}", matcher),
                })
        except Exception as exc:
            print(f"[psx_intel] RSS fetch warning ({source_name}): {exc}")
    return articles[:100]


def fetch_yahoo_instrument(sess: requests.Session, group: str, code: str, symbol: str, name: str, unit: str) -> dict | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=5d"
    try:
        r = sess.get(url, headers={"Accept": "application/json"}, timeout=12)
        if r.status_code != 200:
            return None
        res = r.json()["chart"]["result"][0]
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


def build_global_markets(sess: requests.Session, existing: dict) -> dict:
    prev_by_code = {
        item["code"]: item
        for grp in ("indices", "fx", "commodities")
        for item in existing.get(grp, [])
        if isinstance(item, dict) and item.get("code")
    }
    tasks = [
        (grp, code, sym, name, unit)
        for grp, items in GLOBAL_TICKERS.items()
        for code, sym, name, unit in items
    ]
    fresh_map: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(fetch_yahoo_instrument, sess, *t) for t in tasks]
        for f in as_completed(futs):
            row = f.result()
            if row:
                fresh_map[row["code"]] = row

    result: dict = {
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
                result[grp].append({k: v for k, v in item.items() if k != "group"})
    print(f"[psx_intel] Global markets refreshed ({len(fresh_map)}/{len(tasks)} live quotes)")
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="PakX Unified Daily Market & Intelligence Scraper")
    ap.add_argument("--assets-dir", default="data", help="Target directory containing JSON feeds")
    ap.add_argument("--yields-path", default="yields.json", help="Canonical yields.json path")
    ap.add_argument("--fundamentals", default="PSX_All_Fundamentals.json", help="Master fundamentals JSON")
    ap.add_argument("--skip-global", action="store_true", help="Skip global markets refresh")
    args = ap.parse_args()

    out_dir = args.assets_dir
    now_iso = datetime.now(timezone.utc).isoformat()
    sess = create_dps_session()

    # 1. PSX Announcements -> Board Meetings + Rule 5.6.1/5.6.4 Insider Trades
    announcements = fetch_psx_announcements(sess, count=200)
    meetings, insiders = extract_board_meetings_and_insiders(announcements)
    if not meetings:
        meetings = fetch_board_meetings_fallback(sess)
    print(f"[psx_intel] Announcements: {len(announcements)} | board meetings: {len(meetings)} | insiders: {len(insiders)}")

    cal_path = os.path.join(out_dir, "macro_calendar.json")
    cal_data = load_json(cal_path, {"macro_events": DEFAULT_MACRO_EVENTS, "upcoming_board_meetings": []})
    cal_data["updated_at_utc"] = now_iso
    if not cal_data.get("macro_events"):
        cal_data["macro_events"] = DEFAULT_MACRO_EVENTS
    if meetings:
        cal_data["upcoming_board_meetings"] = meetings
    save_json_atomic(cal_path, cal_data)

    ins_path = os.path.join(out_dir, "insider_and_shareholding.json")
    ins_data = load_json(ins_path, {"insider_transactions": [], "major_shareholding": {}})
    ins_data["updated_at_utc"] = now_iso
    if insiders:
        ins_data["insider_transactions"] = insiders
    major_holders = extract_major_shareholding(args.fundamentals)
    if major_holders:
        ins_data["major_shareholding"] = major_holders
    save_json_atomic(ins_path, ins_data)

    # 2. Sukuk & Debt Curve + PSX Debt Market Quotes -> sukuk_and_debt.json
    sukuk_path = os.path.join(out_dir, "sukuk_and_debt.json")
    sukuk_existing = load_json(sukuk_path, {})
    sukuk_payload = build_sukuk_and_debt(sess, args.yields_path, sukuk_existing)
    save_json_atomic(sukuk_path, sukuk_payload)
    print(f"[psx_intel] Sukuk/Debt updated (quotes={len(sukuk_payload.get('psx_debt_market_quotes', []))})")

    # 3. Financial News RSS Wire -> financial_news_wire.json
    matcher = build_ticker_matcher(args.fundamentals)
    rss_articles = scrape_financial_news_rss(sess, matcher)
    rss_path = os.path.join(out_dir, "financial_news_wire.json")
    if rss_articles or not os.path.exists(rss_path):
        save_json_atomic(rss_path, {
            "updated_at_utc": now_iso,
            "count": len(rss_articles),
            "articles": rss_articles,
        })
    print(f"[psx_intel] Financial news RSS parsed: {len(rss_articles)}")

    # 4. Global Markets -> global_markets.json
    if not args.skip_global:
        gm_path = os.path.join(out_dir, "global_markets.json")
        gm_existing = load_json(gm_path, {"indices": [], "fx": [], "commodities": []})
        gm_updated = build_global_markets(sess, gm_existing)
        save_json_atomic(gm_path, gm_updated)


if __name__ == "__main__":
    main()

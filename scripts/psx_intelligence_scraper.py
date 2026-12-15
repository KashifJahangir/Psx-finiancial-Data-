#!/usr/bin/env python3
"""
PakX $0 Zero-Cost Institutional Intelligence Scraper

Populates & refreshes static JSON feeds in app/src/main/assets/ (or a target data directory)
using 100% free public Pakistan & global market sources:
  1. PSX Announcements (dps.psx.com.pk/announcements):
       - Rule 5.6.1 / 5.6.4 Director/Executive/Substantial Shareholder Insider Transactions -> insider_and_shareholding.json
       - Live Upcoming Board Meetings -> macro_calendar.json
  2. PSX Debt Market Quotes (dps.psx.com.pk/debt-market) -> sukuk_and_debt.json
  3. Pakistan Financial & Macro News RSS Wire (Profit, Dawn Business, Business Recorder)
       with automatic PSX ticker entity tagging -> financial_news_wire.json
  4. Global Indices, FX & Commodities (Yahoo Finance free feed) -> global_markets.json

Usage:
  python app/psx_intelligence_scraper.py --assets-dir app/src/main/assets
"""

import argparse
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

try:
    import yfinance as yf
except ImportError:
    yf = None

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
TIMEOUT = 18

ENTITY_TICKER_MAP = {
    "OGDC": ["ogdc", "oil & gas development", "oil and gas development"],
    "PPL": ["pakistan petroleum", " ppl "],
    "MARI": ["mari energies", "mari petroleum"],
    "POL": ["pakistan oilfields"],
    "PSO": ["pakistan state oil", " pso "],
    "HUBC": ["hub power", "hubco"],
    "KEL": ["k-electric", "ke ", "karachi electric"],
    "MEBL": ["meezan bank"],
    "HBL": ["habib bank", " hbl "],
    "UBL": ["united bank", " ubl "],
    "MCB": ["mcb bank", "muslim commercial bank"],
    "BAHL": ["bank al habib"],
    "BAFL": ["bank alfalah"],
    "NBP": ["national bank of pakistan", " nbp "],
    "LUCK": ["lucky cement", "lucky core"],
    "MLCF": ["maple leaf cement"],
    "DGKC": ["dg khan cement", "d.g. khan cement"],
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
}

RSS_SOURCES = [
    ("Profit by Pakistan Today", "https://profit.pakistantoday.com.pk/feed/"),
    ("Dawn Business", "https://www.dawn.com/feeds/business"),
    ("Business Recorder", "https://www.brecorder.com/feeds/latest-news"),
]


def load_json(path, default):
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json_atomic(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def create_dps_session():
    sess = requests.Session()
    sess.headers.update(HEADERS)
    req_id = ""
    try:
        r = sess.get("https://dps.psx.com.pk/", timeout=TIMEOUT)
        if r.status_code == 200:
            m = re.search(r"""["']?_k["']?\s*:\s*["']([^"']+)["']""", r.text)
            if m:
                req_id = m.group(1)
    except Exception:
        pass
    if req_id:
        sess.headers["X-Req-Id"] = req_id
    return sess


def fetch_psx_announcements(sess, count=200):
    rows_out = []
    html = ""
    try:
        r = sess.post(
            "https://dps.psx.com.pk/announcements",
            data={"type": "C", "symbol": "", "query": "", "count": str(count), "offset": "0", "page": "announcements"},
            headers={"Referer": "https://dps.psx.com.pk/announcements", "X-Requested-With": "XMLHttpRequest"},
            timeout=TIMEOUT,
        )
        if r.status_code == 200 and "<tr" in r.text:
            html = r.text
    except Exception:
        pass

    if not html:
        try:
            r = sess.get("https://dps.psx.com.pk/announcements", timeout=TIMEOUT)
            if r.status_code == 200:
                html = r.text
        except Exception:
            return []

    soup = BeautifulSoup(html, "lxml")
    for tr in soup.select("tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue
        texts = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in tds]
        pdf_url = None
        for a in tr.find_all("a", href=True):
            href = a["href"]
            if ".pdf" in href.lower() or "/download/document/" in href.lower():
                pdf_url = href if href.startswith("http") else f"https://dps.psx.com.pk{href}"
                break

        # Typical PSX columns: Date | Time | Symbol | Company | Title | Attachment
        date_str = texts[0]
        symbol = ""
        company = ""
        title = ""
        if len(texts) >= 5:
            if re.match(r"^[A-Z0-9.-]{2,12}$", texts[2]):
                symbol = texts[2].upper()
                company = texts[3]
                title = texts[4]
            elif re.match(r"^[A-Z0-9.-]{2,12}$", texts[1]):
                symbol = texts[1].upper()
                company = texts[2]
                title = texts[3]
        if symbol and title:
            rows_out.append({
                "date": normalize_date(date_str),
                "symbol": symbol,
                "company": company,
                "title": title,
                "pdf_url": pdf_url,
            })
    return rows_out


def normalize_date(raw):
    s = (raw or "").strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def extract_board_meetings_and_insiders(announcements):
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
            action = "BUY" if ("buy" in t_low or "purchase" in t_low or "acquir" in t_low) else (
                "SELL" if ("sell" in t_low or "sale" in t_low or "dispos" in t_low) else "DISCLOSED"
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


def scrape_psx_debt_market(sess):
    quotes = []
    try:
        r = sess.get("https://dps.psx.com.pk/debt-market", timeout=TIMEOUT)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "lxml")
        for tr in soup.select("table tbody tr"):
            cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in tr.find_all("td")]
            if len(cells) >= 4 and cells[0]:
                quotes.append({
                    "symbol": cells[0],
                    "name": cells[1] if len(cells) > 1 else cells[0],
                    "price_or_yield": cells[2] if len(cells) > 2 else "",
                    "volume": cells[3] if len(cells) > 3 else "",
                })
    except Exception:
        pass
    return quotes[:50]


def tag_tickers(text):
    hay = f" {(text or '').lower()} "
    matched = []
    for sym, kws in ENTITY_TICKER_MAP.items():
        if any(kw in hay for kw in kws):
            matched.append(sym)
    return matched


def scrape_financial_news_rss():
    articles = []
    seen = set()
    for source_name, feed_url in RSS_SOURCES:
        try:
            r = requests.get(feed_url, headers=HEADERS, timeout=TIMEOUT)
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
                tickers = tag_tickers(f"{title} {desc}")
                articles.append({
                    "source": source_name,
                    "title": title,
                    "summary": desc,
                    "url": link,
                    "published_at": pub,
                    "tickers": tickers,
                })
        except Exception:
            continue
    return articles[:100]


def refresh_global_markets(existing):
    if not yf:
        return existing
    now_utc = datetime.now(timezone.utc)
    payload = dict(existing) if existing else {}
    payload["updated_at_utc"] = now_utc.isoformat()

    for section in ("indices", "fx", "commodities"):
        items = payload.get(section) or []
        for item in items:
            sym = item.get("symbol")
            if not sym:
                continue
            try:
                hist = yf.Ticker(sym).history(period="5d")
                if hist is not None and not hist.empty and "Close" in hist:
                    closes = hist["Close"].dropna()
                    if len(closes) >= 1:
                        last_px = float(closes.iloc[-1])
                        prev_px = float(closes.iloc[-2]) if len(closes) >= 2 else last_px
                        chg = last_px - prev_px
                        pct = (chg / prev_px * 100.0) if prev_px > 0 else 0.0
                        if last_px > 0:
                            item["price"] = round(last_px, 4 if section == "fx" else 2)
                            item["change"] = round(chg, 4 if section == "fx" else 2)
                            item["change_pct"] = round(pct, 2)
            except Exception:
                continue
    return payload


def main():
    ap = argparse.ArgumentParser(description="PakX $0 Institutional Intelligence Scraper")
    ap.add_argument("--assets-dir", default="app/src/main/assets", help="Target directory containing JSON feeds")
    ap.add_argument("--skip-global", action="store_true", help="Skip Yahoo Finance global markets refresh")
    args = ap.parse_args()

    out_dir = args.assets_dir
    now_iso = datetime.now(timezone.utc).isoformat()
    sess = create_dps_session()

    # 1. PSX Announcements -> Live Board Meetings + Rule 5.6.1/5.6.4 Insider Trades
    announcements = fetch_psx_announcements(sess, count=200)
    meetings, insiders = extract_board_meetings_and_insiders(announcements)
    print(f"PSX announcements parsed: {len(announcements)} | board meetings: {len(meetings)} | insider notices: {len(insiders)}")

    cal_path = os.path.join(out_dir, "macro_calendar.json")
    cal_data = load_json(cal_path, {"macro_events": [], "upcoming_board_meetings": []})
    cal_data["updated_at_utc"] = now_iso
    if meetings:
        cal_data["upcoming_board_meetings"] = meetings
    save_json_atomic(cal_path, cal_data)

    ins_path = os.path.join(out_dir, "insider_and_shareholding.json")
    ins_data = load_json(ins_path, {"insider_transactions": [], "major_shareholding": {}})
    ins_data["updated_at_utc"] = now_iso
    if insiders:
        ins_data["insider_transactions"] = insiders
    save_json_atomic(ins_path, ins_data)

    # 2. PSX Debt Market Quotes -> sukuk_and_debt.json
    debt_quotes = scrape_psx_debt_market(sess)
    sukuk_path = os.path.join(out_dir, "sukuk_and_debt.json")
    sukuk_data = load_json(sukuk_path, {})
    sukuk_data["updated_at_utc"] = now_iso
    if debt_quotes:
        sukuk_data["psx_debt_market_quotes"] = debt_quotes
    save_json_atomic(sukuk_path, sukuk_data)
    print(f"PSX debt market quotes parsed: {len(debt_quotes)}")

    # 3. Pakistan Financial & Macro News RSS Wire -> financial_news_wire.json
    rss_articles = scrape_financial_news_rss()
    rss_path = os.path.join(out_dir, "financial_news_wire.json")
    if rss_articles or not os.path.exists(rss_path):
        save_json_atomic(rss_path, {
            "updated_at_utc": now_iso,
            "count": len(rss_articles),
            "articles": rss_articles,
        })
    print(f"Financial news RSS articles parsed: {len(rss_articles)}")

    # 4. Global Markets refresh -> global_markets.json
    if not args.skip_global:
        gm_path = os.path.join(out_dir, "global_markets.json")
        gm_existing = load_json(gm_path, {})
        if gm_existing:
            gm_updated = refresh_global_markets(gm_existing)
            save_json_atomic(gm_path, gm_updated)
            print("Refreshed global_markets.json")


if __name__ == "__main__":
    main()

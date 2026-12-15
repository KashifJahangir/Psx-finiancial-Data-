#!/usr/bin/env python3
"""
$0 Zero-Cost Pakistan Macro, Sovereign Yields & Sector Commodity Scraper -> yields.json

Free public data sources:
  1. SBP Policy Rate / Monetary Policy Corridor: sbp.org.pk
  2. MUFAP PKRV / SBP T-Bill & PIB Yield Curve: mufap.com.pk / sbp.org.pk
  3. Yahoo Finance Spot FX & Global Commodities (PKR=X, JPY=X, BZ=F, NG=F, CT=F)
  4. Merges cleanly onto existing yields.json history so no manual historical series are lost.

Usage:
  python app/macro_scraper.py --output yields.json
"""

import argparse
import json
import os
import re
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

try:
    import yfinance as yf
except ImportError:
    yf = None

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}
TIMEOUT = 15


def load_existing(path):
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def fetch_yahoo_last(ticker):
    if not yf:
        return None
    try:
        hist = yf.Ticker(ticker).history(period="5d")
        if hist is not None and not hist.empty and "Close" in hist:
            val = float(hist["Close"].dropna().iloc[-1])
            if val == val and val > 0:
                return round(val, 2)
    except Exception:
        pass
    return None


def scrape_sbp_policy_rate():
    """Attempts to extract the latest SBP policy rate from sbp.org.pk."""
    urls = [
        "https://www.sbp.org.pk/m_policy/index.asp",
        "https://www.sbp.org.pk/index.html",
    ]
    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code != 200:
                continue
            text = BeautifulSoup(resp.text, "lxml").get_text(" ", strip=True)
            m = re.search(r"Policy\s*(?:Target)?\s*Rate\s*[:\-]?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%", text, re.I)
            if m:
                val = float(m.group(1))
                if 3.0 <= val <= 35.0:
                    return val
        except Exception:
            continue
    return None


def scrape_sbp_kibor_6m():
    """Attempts to extract 6M KIBOR Offer rate from sbp.org.pk/ecodata/kibor_index.asp."""
    try:
        resp = requests.get("https://www.sbp.org.pk/ecodata/kibor_index.asp", headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, "lxml")
        for tr in soup.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            joined = " ".join(cells).lower()
            if "6-month" in joined or "6 month" in joined:
                nums = []
                for c in cells[1:]:
                    try:
                        v = float(re.sub(r"[^\d.]", "", c))
                        if 3.0 <= v <= 35.0:
                            nums.append(v)
                    except ValueError:
                        pass
                if nums:
                    return nums[-1]  # Offer rate is typically last column
    except Exception:
        pass
    return None


def scrape_mufap_pkrv():
    """Attempts to extract PKRV yield curve tenors (3M, 6M, 12M, 3Y, 5Y, 10Y) from MUFAP."""
    tbills = {}
    pibs = {}
    try:
        resp = requests.get("https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=3", headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code != 200:
            return tbills, pibs
        soup = BeautifulSoup(resp.text, "lxml")
        for tr in soup.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if len(cells) < 2:
                continue
            tenor = cells[0].upper().replace(" ", "")
            try:
                mid = float(re.sub(r"[^\d.]", "", cells[1]))
            except ValueError:
                continue
            if not (1.0 <= mid <= 40.0):
                continue
            if tenor in ("3M", "3MONTHS", "90D"):
                tbills["TBILL_3M_WA"] = round(mid, 4)
            elif tenor in ("6M", "6MONTHS", "180D"):
                tbills["TBILL_6M_WA"] = round(mid, 4)
            elif tenor in ("12M", "1Y", "1YEAR", "365D"):
                tbills["TBILL_12M_WA"] = round(mid, 4)
            elif tenor in ("2Y", "2YEARS"):
                pibs["PIB_2Y_WA"] = round(mid, 4)
            elif tenor in ("3Y", "3YEARS"):
                pibs["PIB_3Y_WA"] = round(mid, 4)
            elif tenor in ("5Y", "5YEARS"):
                pibs["PIB_5Y_WA"] = round(mid, 4)
            elif tenor in ("10Y", "10YEARS"):
                pibs["PIB_10Y_WA"] = round(mid, 4)
    except Exception:
        pass
    return tbills, pibs


def build_yields_payload(base):
    payload = dict(base) if base else {}
    payload["updated_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Sovereign PKRV Curve
    tbills_live, pibs_live = scrape_mufap_pkrv()
    if tbills_live:
        payload.setdefault("tbills", {}).update(tbills_live)
        payload["tbill_source"] = "MUFAP PKRV / SBP Auctions ($0 Live)"
    if pibs_live:
        payload.setdefault("pibs", {}).update(pibs_live)
        payload["pib_source"] = "MUFAP PKRV / SBP Auctions ($0 Live)"

    # 2. SBP Policy Rate & KIBOR
    sbp_rate = scrape_sbp_policy_rate()
    kibor_6m = scrape_sbp_kibor_6m()
    macro = payload.setdefault("macro", {})
    mpc = payload.setdefault("mpc_monetary_policy", {})
    if sbp_rate is not None:
        macro["sbp_policy_rate_pct"] = sbp_rate
        mpc["policy_rate"] = sbp_rate
        mpc["ceiling_rate"] = round(sbp_rate + 1.0, 2)
        mpc["floor_rate"] = round(sbp_rate - 1.0, 2)
        payload["mpc_source"] = "State Bank of Pakistan (sbp.org.pk)"
    if kibor_6m is not None:
        macro["kibor_6m_offer_pct"] = kibor_6m

    # 3. FX & Global Commodities via Yahoo Finance
    usd_pkr = fetch_yahoo_last("PKR=X")
    usd_jpy = fetch_yahoo_last("JPY=X")
    brent = fetch_yahoo_last("BZ=F")
    cotton = fetch_yahoo_last("CT=F")

    if usd_pkr is not None:
        macro["usd_pkr"] = usd_pkr
        payload.setdefault("macro_fx", {})["usd_pkr_spot"] = usd_pkr
    if brent is not None:
        payload.setdefault("energy", {})["brent_usd_bbl"] = brent
    if usd_jpy is not None:
        payload.setdefault("textiles_and_autos", {})["usd_jpy"] = usd_jpy
    if cotton is not None:
        payload.setdefault("textiles_and_autos", {})["cotton_cotlook_a_usc_lb"] = cotton

    return payload


def main():
    ap = argparse.ArgumentParser(description="$0 Pakistan Macro & Yields Scraper")
    ap.add_argument("--output", default="yields.json", help="Output JSON path")
    args = ap.parse_args()

    existing = load_existing(args.output)
    updated = build_yields_payload(existing)

    tmp = args.output + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(updated, f, indent=2, ensure_ascii=False)
    os.replace(tmp, args.output)
    print(f"Saved macro/yields snapshot to {args.output} (updated_at_utc={updated['updated_at_utc']})")


if __name__ == "__main__":
    main()

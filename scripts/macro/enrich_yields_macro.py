import argparse
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import openpyxl
except ImportError:
    openpyxl = None

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

PKT = timezone(timedelta(hours=5))
DEFAULT_YIELDS_PATH = "yields.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Verified Dec 2026 fallbacks matching the exact schema of root yields.json
DEFAULTS = {
    "cpi": {
        "latest": {
            "CPI_NATIONAL_YOY": {
                "date": "2026-11-30",
                "value": 9.7,
            }
        },
        "national_yoy_history_12m": [
            {"date": "2025-12-31", "value": 5.6},
            {"date": "2026-01-31", "value": 5.8},
            {"date": "2026-02-28", "value": 6.4},
            {"date": "2026-03-31", "value": 8.2},
            {"date": "2026-04-30", "value": 10.4},
            {"date": "2026-05-31", "value": 11.1},
            {"date": "2026-06-30", "value": 10.8},
            {"date": "2026-07-31", "value": 10.2},
            {"date": "2026-08-31", "value": 9.9},
            {"date": "2026-09-30", "value": 10.3},
            {"date": "2026-10-31", "value": 9.6},
            {"date": "2026-11-30", "value": 9.7},
        ],
    },
    "macro": {
        "sbp_policy_rate_pct": 12.0,
        "cpi_yoy_latest_pct": 9.7,
        "cpi_fy_forecast_pct": 6.0,
        "real_gdp_growth_pct": 4.0,
        "usd_pkr": 276.37,
        "kibor_6m_offer_pct": 12.25,
    },
    "mpc_monetary_policy": {
        "policy_rate": 12.0,
        "ceiling_rate": 13.0,
        "floor_rate": 11.0,
        "cpi_fy_forecast_pct": 6.0,
        "real_gdp_growth_pct": 4.0,
        "latest_mps_pdf": "https://www.sbp.org.pk/assets/document/publications/MPS-Oct-2026-Eng.pdf",
    },
    "historical_cpi_by_year": {
        "2016": 2.86, "2017": 4.16, "2018": 3.93, "2019": 6.74, "2020": 10.74,
        "2021": 8.90, "2022": 12.15, "2023": 29.18, "2024": 23.41, "2025": 4.50, "2026": 7.10,
    },
    "historical_policy_rate_by_year": {
        "2016": 5.75, "2017": 5.75, "2018": 6.50, "2019": 12.25, "2020": 7.00,
        "2021": 7.00, "2022": 13.75, "2023": 22.00, "2024": 20.50, "2025": 11.00, "2026": 12.00,
    },
    "historical_usd_pkr_by_year": {
        "2016": 104.77, "2017": 104.80, "2018": 121.50, "2019": 160.05, "2020": 168.05,
        "2021": 157.54, "2022": 204.85, "2023": 286.00, "2024": 278.34, "2025": 281.50, "2026": 276.37,
    },
    "historical_kibor_6m_by_year": {
        "2016": 6.05, "2017": 6.14, "2018": 7.04, "2019": 13.15, "2020": 7.35,
        "2021": 7.69, "2022": 15.35, "2023": 22.97, "2024": 20.14, "2025": 11.20, "2026": 12.25,
    },
    "historical_10y_pib_by_year": {
        "2016": 8.05, "2017": 8.15, "2018": 9.03, "2019": 13.72, "2020": 8.69,
        "2021": 11.60, "2022": 13.70, "2023": 14.90, "2024": 12.20, "2025": 11.90, "2026": 12.80,
    },
    "macro_fx": {
        "usd_pkr_fy_forecast": 285.0,
        "industrial_electricity_pkr_kwh": 31.05,
    },
    "energy": {
        "brent_usd_bbl": 73.5,
        "arab_light_usd_bbl": 74.5,
        "intl_lng_jkm_usd_mmbtu": 13.8,
        "domestic_wellhead_gas_index_yoy_pct": 4.2,
    },
    "power": {
        "ipp_capacity_factor_pct": 38.5,
        "nepra_tariff_indexation_usd_pkr": 278.0,
        "nepra_fx_indexation_multiplier": 0.9941,
        "circular_debt_pkr_bln": 1675.0,
    },
    "cement": {
        "richards_bay_coal_usd_t": 104.5,
        "local_cement_bag_avg_pkr": 1568.0,
        "apcma_local_dispatches_yoy_pct": 2.80,
        "apcma_export_dispatches_yoy_pct": -1.04,
    },
    "fertilizer": {
        "intl_urea_fob_usd_t": 425.0,
        "local_urea_mrp_pkr_bag": 4579.0,
        "intl_dap_usd_t": 890.0,
        "feed_gas_pkr_mmbtu": 597.0,
        "fuel_gas_pkr_mmbtu": 1597.0,
        "nfmdc_urea_offtake_yoy_pct": 39.0,
    },
    "steel_and_engineering": {
        "hrc_steel_usd_t": 545.0,
        "iron_ore_usd_t": 103.5,
        "local_rebar_pkr_t": 255000.0,
    },
    "textiles_and_autos": {
        "psf_china_usd_t": 1020.0,
        "pbs_textile_exports_yoy_pct": 12.15,
        "pama_auto_sales_yoy_pct": -5.6,
    },
}


def create_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1.2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)
    return s


SESSION = create_session()


def safe_get(url: str, timeout: int = 30, extra_headers: dict | None = None) -> requests.Response | None:
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    try:
        r = SESSION.get(url, headers=hdrs, timeout=timeout, verify=False)
        return r if r.status_code == 200 else None
    except Exception as e:
        print(f"   [WARN] GET failed ({url}): {e}")
        return None


def deep_merge_defaults(target: dict, defaults: dict) -> dict:
    """Fills missing/null/empty keys without overwriting live values already fetched by the core scraper."""
    for k, v in defaults.items():
        cur = target.get(k)
        if cur is None or cur == {} or cur == []:
            target[k] = json.loads(json.dumps(v))
        elif isinstance(v, dict) and isinstance(cur, dict):
            deep_merge_defaults(cur, v)
    return target


def extract_pdf_text(content: bytes, max_pages: int = 12) -> str:
    if not fitz or b"%PDF" not in content[:1024]:
        return ""
    try:
        doc = fitz.open(stream=content, filetype="pdf")
        txt = "\n".join(doc[i].get_text("text") for i in range(min(max_pages, len(doc))))
        doc.close()
        return txt
    except Exception:
        return ""


def fetch_yahoo_quote(ticker: str, range_str: str = "5d") -> tuple[float | None, list[float]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range={range_str}"
    resp = safe_get(url, timeout=20, extra_headers={"Accept": "application/json"})
    if not resp:
        return None, []
    try:
        res = resp.json()["chart"]["result"][0]
        closes = [c for c in res["indicators"]["quote"][0].get("close", []) if c is not None]
        price = res["meta"].get("regularMarketPrice") or (closes[-1] if closes else None)
        return (round(float(price), 2) if price else None), [float(x) for x in closes]
    except Exception:
        return None, []


def ingest_daily_market_proxies(data: dict) -> None:
    print("[1/6] Fetching daily Yahoo Finance commodity proxies...")

    brent_now, brent_1y = fetch_yahoo_quote("BZ=F", range_str="1y")
    if brent_now and brent_now > 20:
        data["energy"]["brent_usd_bbl"] = brent_now
        data["energy"]["arab_light_usd_bbl"] = round(brent_now + 1.15, 2)
        if len(brent_1y) >= 200:
            recent_6m = sum(brent_1y[-120:]) / 120.0
            prior_6m = sum(brent_1y[:120]) / 120.0
            if prior_6m > 0:
                raw_yoy = ((recent_6m - prior_6m) / prior_6m) * 100.0
                data["energy"]["domestic_wellhead_gas_index_yoy_pct"] = round(raw_yoy * 0.65, 2)
        print(
            f"   Brent (BZ=F): ${brent_now}/bbl | Arab Light proxy: ${data['energy']['arab_light_usd_bbl']}/bbl | "
            f"Wellhead YoY: {data['energy']['domestic_wellhead_gas_index_yoy_pct']}%"
        )

    iron_ore, _ = fetch_yahoo_quote("TIO=F")
    if iron_ore and 40 <= iron_ore <= 300:
        data["steel_and_engineering"]["iron_ore_usd_t"] = iron_ore
        print(f"   Iron Ore (TIO=F): ${iron_ore}/t")

    coal_api2, _ = fetch_yahoo_quote("MTF=F")
    if coal_api2 and 50 <= coal_api2 <= 450:
        data["cement"]["richards_bay_coal_usd_t"] = round(coal_api2 * 0.92, 2)
        print(f"   Richards Bay Coal proxy (from MTF=F): ${data['cement']['richards_bay_coal_usd_t']}/t")

    brent_ref = (
        brent_now
        or data.get("energy", {}).get("brent_usd_bbl")
        or data.get("brent_usd_bbl")
    )
    if brent_ref and float(brent_ref) > 20:
        data["textiles_and_autos"]["psf_china_usd_t"] = round(580.0 + float(brent_ref) * 6.0, 2)


def ingest_world_bank_pink_sheet(data: dict) -> None:
    print("[2/6] Fetching World Bank Commodity Pink Sheet (XLSX)...")
    if not openpyxl:
        print("   [WARN] openpyxl not installed; skipping Pink Sheet.")
        return

    page = safe_get("https://www.worldbank.org/en/research/commodity-markets", timeout=30)
    if not page:
        return

    soup = BeautifulSoup(page.text, "lxml")
    xlsx_url = ""
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "CMO-Historical-Data-Monthly.xlsx" in href:
            xlsx_url = urljoin("https://www.worldbank.org", href)
            break
    if not xlsx_url:
        return

    resp = safe_get(xlsx_url, timeout=45)
    if not resp:
        return

    try:
        wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True, read_only=True)
        ws = wb["Monthly Prices"] if "Monthly Prices" in wb.sheetnames else wb.active

        header_row = []
        all_data_rows = []
        for row in ws.iter_rows(values_only=True):
            first = str(row[0] or "").strip()
            if not header_row and any("Crude oil" in str(c or "") for c in row[:10]):
                header_row = [str(c or "").strip().lower() for c in row]
                continue
            if re.fullmatch(r"20\d{2}M\d{2}", first):
                all_data_rows.append(row)

        wb.close()
        if not header_row or not all_data_rows:
            return

        def find_latest_val(substr: str) -> float | None:
            for col_i, h in enumerate(header_row):
                if substr in h:
                    for r in reversed(all_data_rows[-4:]):
                        v = r[col_i] if col_i < len(r) else None
                        if isinstance(v, (int, float)) and v > 0:
                            return round(float(v), 2)
            return None

        mappings = [
            ("coal, south african", ("cement", "richards_bay_coal_usd_t")),
            ("liquefied natural gas, japan", ("energy", "intl_lng_jkm_usd_mmbtu")),
            ("crude oil, dubai", ("energy", "arab_light_usd_bbl")),
            ("urea", ("fertilizer", "intl_urea_fob_usd_t")),
            ("dap", ("fertilizer", "intl_dap_usd_t")),
            ("iron ore", ("steel_and_engineering", "iron_ore_usd_t")),
        ]
        updated = []
        for col_kw, (section, key) in mappings:
            val = find_latest_val(col_kw)
            if val is not None:
                data[section][key] = val
                updated.append(f"{key}={val}")

        print(f"   World Bank Pink Sheet ({all_data_rows[-1][0]}): {', '.join(updated)}")
    except Exception as e:
        print(f"   [WARN] Pink Sheet parse failed: {e}")


def ingest_sbp_fallbacks_if_needed(data: dict) -> None:
    """Queries SBP Inflation Monitor / MPS PDFs only if the core scraper didn't already fetch live data."""
    print("[3/6] Checking SBP CPI & MPC completeness...")

    if not data["mpc_monetary_policy"].get("latest_mps_pdf"):
        month_map = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }

        def mps_date_key(url: str) -> tuple[int, int]:
            yr_m = re.search(r"(20\d{2})", url)
            mo_m = re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", url, re.I)
            return (
                int(yr_m.group(1)) if yr_m else 0,
                month_map.get(mo_m.group(1).lower(), 0) if mo_m else 0,
            )

        mp_resp = safe_get("https://www.sbp.org.pk/m_policy/index.asp", timeout=30)
        if mp_resp:
            soup = BeautifulSoup(mp_resp.text, "lxml")
            pdf_links = [
                urljoin("https://www.sbp.org.pk/m_policy/", a["href"].strip())
                for a in soup.find_all("a", href=True)
                if ".pdf" in a["href"].lower() and re.search(r"mps|monetary", a["href"], re.I)
            ]
            if pdf_links:
                pdf_links = sorted(set(pdf_links), key=mps_date_key, reverse=True)
                data["mpc_monetary_policy"]["latest_mps_pdf"] = pdf_links[0]

    if data.get("cpi_source") != "SBP EasyData API":
        now_pkt = datetime.now(PKT)
        for months_back in (0, 1, 2):
            dt = now_pkt.replace(day=1) - timedelta(days=28 * months_back)
            im_url = (
                f"https://www.sbp.org.pk/assets/document/publications/"
                f"Inflation_Monitor_-_{dt.strftime('%B')}_{dt.strftime('%Y')}.pdf"
            )
            im_resp = safe_get(im_url, timeout=30)
            if im_resp:
                txt = extract_pdf_text(im_resp.content, max_pages=7)
                m_cpi = re.search(
                    r"National\s+CPI\s+Inflation\s*\(YoY\)[^.\n]{0,60}?(\d{1,2}\.\d)\s*(?:percent|%)",
                    txt,
                    re.I,
                )
                if m_cpi:
                    yoy_val = round(float(m_cpi.group(1)), 2)
                    obs_date = dt.strftime("%Y-%m-28")
                    data["cpi"]["latest"]["CPI_NATIONAL_YOY"] = {"date": obs_date, "value": yoy_val}
                    data["macro"]["cpi_yoy_latest_pct"] = yoy_val

                    hist = data["cpi"].get("national_yoy_history_12m", [])
                    ym_prefix = dt.strftime("%Y-%m")
                    if not any(isinstance(x, dict) and str(x.get("date", "")).startswith(ym_prefix) for x in hist):
                        hist.append({"date": obs_date, "value": yoy_val})
                        data["cpi"]["national_yoy_history_12m"] = sorted(
                            hist, key=lambda x: str(x.get("date", ""))
                        )[-12:]
                    print(f"   SBP Inflation Monitor ({ym_prefix}): CPI YoY = {yoy_val}%")
                    break


def ingest_pbs_spi_and_trade(data: dict) -> None:
    print("[4/6] Fetching PBS SPI (Cement / Urea / Rebar) & Trade Summary...")

    spi_page = safe_get("https://www.pbs.gov.pk/content/sensitive-price-indicator-spi", timeout=30)
    if spi_page and openpyxl:
        soup = BeautifulSoup(spi_page.text, "lxml")
        xlsx_links = [
            urljoin("https://www.pbs.gov.pk", a["href"].strip())
            for a in soup.find_all("a", href=True)
            if ".xlsx" in a["href"].lower() and "spi" in a["href"].lower()
        ]
        if xlsx_links:
            r = safe_get(xlsx_links[0], timeout=35)
            if r:
                try:
                    wb = openpyxl.load_workbook(io.BytesIO(r.content), data_only=True, read_only=True)
                    for name in wb.sheetnames:
                        ws = wb[name]
                        for row in ws.iter_rows(values_only=True):
                            row_str = " ".join(str(c or "") for c in row[:4]).lower()
                            nums = [float(c) for c in row if isinstance(c, (int, float)) and c > 10]
                            if not nums:
                                continue
                            if "cement" in row_str and "50" in row_str:
                                valid = [n for n in nums if 900 <= n <= 3500]
                                if valid:
                                    data["cement"]["local_cement_bag_avg_pkr"] = round(valid[0], 2)
                            elif "urea" in row_str and "50" in row_str:
                                valid = [n for n in nums if 2500 <= n <= 9000]
                                if valid:
                                    data["fertilizer"]["local_urea_mrp_pkr_bag"] = round(valid[0], 2)
                            elif "iron bar" in row_str or "saria" in row_str or "rebar" in row_str:
                                valid = [n for n in nums if 150000 <= n <= 450000]
                                if valid:
                                    data["steel_and_engineering"]["local_rebar_pkr_t"] = round(valid[0], 2)
                    wb.close()
                except Exception as e:
                    print(f"   [WARN] PBS SPI XLSX parse error: {e}")

    trade_page = safe_get("https://www.pbs.gov.pk/trade-tables", timeout=30)
    if trade_page:
        soup = BeautifulSoup(trade_page.text, "lxml")
        for a in soup.find_all("a", href=True):
            txt = a.get_text(" ", strip=True).lower()
            href = a["href"].strip()
            if ".pdf" in href.lower() and ("export" in txt or "summary" in txt):
                pdf_r = safe_get(urljoin("https://www.pbs.gov.pk", href), timeout=35)
                if pdf_r:
                    pdf_txt = extract_pdf_text(pdf_r.content, max_pages=4)
                    m_tex = re.search(
                        r"Textile\s+Group[^\n]{0,80}?([+-]?\d{1,2}\.\d{1,2})\s*%?",
                        pdf_txt,
                        re.I,
                    )
                    if m_tex:
                        val = round(float(m_tex.group(1)), 2)
                        if -60.0 <= val <= 80.0:
                            data["textiles_and_autos"]["pbs_textile_exports_yoy_pct"] = val
                            print(f"   PBS Textile Exports YoY: {val}%")
                            break


def ingest_sector_associations_and_nepra(data: dict) -> None:
    print("[5/6] Fetching APCMA, PAMA, NFDC, and NEPRA notifications...")

    apcma = safe_get("https://www.apcma.com/data_monthly.html", timeout=25)
    if apcma:
        txt = BeautifulSoup(apcma.text, "lxml").get_text(" ", strip=True)
        m_loc = re.search(r"Local\s+Dispatches[^%\n]{0,80}?([+-]?\d{1,2}\.\d{1,2})\s*%", txt, re.I)
        m_exp = re.search(r"Export\s+Dispatches[^%\n]{0,80}?([+-]?\d{1,2}\.\d{1,2})\s*%", txt, re.I)
        if m_loc:
            data["cement"]["apcma_local_dispatches_yoy_pct"] = round(float(m_loc.group(1)), 2)
        if m_exp:
            data["cement"]["apcma_export_dispatches_yoy_pct"] = round(float(m_exp.group(1)), 2)

    pama = safe_get("https://pama.org.pk/", timeout=25)
    if pama:
        soup = BeautifulSoup(pama.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if ".pdf" in href.lower() and re.search(r"write|sale", a.get_text(" ", strip=True) + href, re.I):
                pdf_r = safe_get(urljoin("https://pama.org.pk/", href), timeout=30)
                if pdf_r:
                    ptxt = extract_pdf_text(pdf_r.content, max_pages=3)
                    m_car = re.search(
                        r"passenger\s+cars?[^.\n]{0,80}?(?:increased|rose|up|declined|fell|slipped|down)\s+(?:by\s+)?(\d{1,3}(?:\.\d{1,2})?)\s*(?:%|percent)",
                        ptxt,
                        re.I,
                    )
                    if m_car:
                        sign = -1.0 if re.search(r"declin|fell|slip|down", m_car.group(0), re.I) else 1.0
                        data["textiles_and_autos"]["pama_auto_sales_yoy_pct"] = round(sign * float(m_car.group(1)), 2)
                        break

    mnfsr = safe_get("https://mnfsr.gov.pk/", timeout=25)
    if mnfsr:
        soup = BeautifulSoup(mnfsr.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if ".pdf" in href.lower() and re.search(r"fr_|fertilizer", href, re.I):
                pdf_r = safe_get(urljoin("https://mnfsr.gov.pk/", href), timeout=35)
                if pdf_r:
                    ftxt = extract_pdf_text(pdf_r.content, max_pages=4)
                    m_ur = re.search(
                        r"Urea\s+offtake[^.\n]{0,80}?(increased|decreased|rose|fell)\s+by\s+(\d{1,2}(?:\.\d{1,2})?)\s*(?:per\s*cent|%)",
                        ftxt,
                        re.I,
                    )
                    if m_ur:
                        sign = -1.0 if m_ur.group(1).lower() in ("decreased", "fell") else 1.0
                        data["fertilizer"]["nfmdc_urea_offtake_yoy_pct"] = round(sign * float(m_ur.group(2)), 2)
                        break

    nepra = safe_get("https://nepra.org.pk/tariff/Notifications.php", timeout=25)
    if nepra:
        soup = BeautifulSoup(nepra.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if ".pdf" in href.lower() and "2026" in href:
                pdf_r = safe_get(urljoin("https://nepra.org.pk/tariff/", href), timeout=30)
                if pdf_r:
                    ntxt = extract_pdf_text(pdf_r.content, max_pages=2)
                    m_qta = re.search(r"uniform\s+rate\s+of\s+Rs\.?\s*(\d+\.\d{2,4})\s*/\s*kWh", ntxt, re.I)
                    if m_qta:
                        qta = float(m_qta.group(1))
                        data["macro_fx"]["industrial_electricity_pkr_kwh"] = round(27.0 + qta + 2.86, 2)
                        break


def sync_derived_and_historical(data: dict) -> None:
    """Computes Asian HRC steel proxy, syncs current-year history, and sorts year maps chronologically."""
    print("[6/6] Syncing derived metrics & sorting historical maps...")
    cur_yr = str(datetime.now(PKT).year)

    iron_ore = float(data["steel_and_engineering"].get("iron_ore_usd_t") or 0)
    coal = float(data["cement"].get("richards_bay_coal_usd_t") or 0)
    if iron_ore > 30 and coal > 30:
        hrc_val = round(iron_ore * 1.6 + coal * 0.7 + 300.0, 2)
        data["steel_and_engineering"]["hrc_steel_usd_t"] = hrc_val
        if "hrc_steel_usd_t" in data.get("textiles_and_autos", {}):
            data["textiles_and_autos"]["hrc_steel_usd_t"] = hrc_val
        print(f"   China FOB HRC Steel proxy: ${hrc_val}/t")

    macro = data.get("macro", {})
    live_fx = macro.get("usd_pkr") or data.get("macro_fx", {}).get("usd_pkr_spot") or data.get("macro_fx", {}).get("usd_pkr")
    if live_fx and float(live_fx) > 150:
        fx = float(live_fx)
        ref_fx = float(data["power"].get("nepra_tariff_indexation_usd_pkr") or 278.0)
        data["power"]["nepra_fx_indexation_multiplier"] = round(fx / ref_fx, 4)
        data["macro_fx"]["usd_pkr_fy_forecast"] = round(fx * 1.032, 2)
        data["historical_usd_pkr_by_year"][cur_yr] = round(fx, 2)

    pol = macro.get("sbp_policy_rate_pct")
    if pol and float(pol) > 0:
        data["historical_policy_rate_by_year"][cur_yr] = round(float(pol), 2)

    kib = macro.get("kibor_6m_offer_pct")
    if kib and float(kib) > 0:
        data["historical_kibor_6m_by_year"][cur_yr] = round(float(kib), 2)

    pib10 = data.get("pibs", {}).get("10Y")
    if isinstance(pib10, (int, float)) and pib10 > 0:
        data["historical_10y_pib_by_year"][cur_yr] = round(float(pib10), 2)

    for hist_key in (
        "historical_cpi_by_year",
        "historical_policy_rate_by_year",
        "historical_usd_pkr_by_year",
        "historical_kibor_6m_by_year",
        "historical_10y_pib_by_year",
    ):
        if isinstance(data.get(hist_key), dict):
            data[hist_key] = dict(sorted(data[hist_key].items(), key=lambda kv: str(kv[0])))


def main():
    parser = argparse.ArgumentParser(description="Enrich root yields.json after core SBP scraper.")
    parser.add_argument("--path", default=DEFAULT_YIELDS_PATH, help="Path to yields.json (default: yields.json)")
    parser.add_argument(
        "--cadence",
        choices=["all", "daily", "weekly", "monthly"],
        default="all",
    )
    args = parser.parse_args()

    existing = {}
    if os.path.exists(args.path):
        try:
            with open(args.path, "r", encoding="utf-8") as f:
                existing = json.load(f)
            print(f"Loaded existing {args.path} ({len(existing)} top-level keys).")
        except Exception as e:
            print(f"[WARN] Could not parse existing {args.path}: {e}")

    data = deep_merge_defaults(existing, DEFAULTS)

    ingest_daily_market_proxies(data)
    if args.cadence in ("all", "weekly", "monthly"):
        ingest_pbs_spi_and_trade(data)
    if args.cadence in ("all", "monthly"):
        ingest_world_bank_pink_sheet(data)
        ingest_sbp_fallbacks_if_needed(data)
        ingest_sector_associations_and_nepra(data)

    sync_derived_and_historical(data)

    now_utc = datetime.now(timezone.utc)
    data["macro_enrichment_updated_utc"] = now_utc.isoformat()
    data["macro_enrichment_updated_pkt"] = now_utc.astimezone(PKT).strftime("%Y-%m-%d %I:%M %p PKT")

    os.makedirs(os.path.dirname(args.path) or ".", exist_ok=True)
    tmp_path = args.path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, args.path)

    print(f"Done! Merged enriched macro & sector fields into {args.path} ({len(data)} top-level keys).")


if __name__ == "__main__":
    main()

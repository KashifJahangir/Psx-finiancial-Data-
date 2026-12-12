import argparse
import io
import json
import os
import re
import time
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
DEFAULT_YIELDS_PATH = "data/yields.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Verified Dec 2026 Pakistan macro baselines (used only when live fetch AND prior JSON lack a value)
DEFAULTS = {
    "cpi": {
        "latest": {
            "CPI_NATIONAL_YOY": 9.7,
            "period": "2026-11",
        },
        "national_yoy_history_12m": [
            {"period": "2025-12", "value": 5.6},
            {"period": "2026-01", "value": 5.8},
            {"period": "2026-02", "value": 6.4},
            {"period": "2026-03", "value": 8.2},
            {"period": "2026-04", "value": 10.4},
            {"period": "2026-05", "value": 11.1},
            {"period": "2026-06", "value": 10.8},
            {"period": "2026-07", "value": 10.2},
            {"period": "2026-08", "value": 9.9},
            {"period": "2026-09", "value": 9.5},
            {"period": "2026-10", "value": 9.6},
            {"period": "2026-11", "value": 9.7},
        ],
    },
    "macro": {
        "cpi_yoy_latest_pct": 9.7,
        "real_gdp_growth_pct": 4.0,
    },
    "mpc_monetary_policy": {
        "cpi_fy_forecast_pct": 6.0,       # SBP FY27 target midpoint (5.0% - 7.0%)
        "real_gdp_growth_pct": 4.0,       # SBP FY27 forecast midpoint (3.5% - 4.5%)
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
        "2021": 9.94, "2022": 12.92, "2023": 15.32, "2024": 14.09, "2025": 12.25, "2026": 12.80,
    },
    "macro_fx": {
        "usd_pkr_fy_forecast": 285.0,
        "industrial_electricity_pkr_kwh": 31.05,  # B3 base 27.0 + QTA 1.195 + FCA 2.86 (ex-tax)
    },
    "energy": {
        "arab_light_usd_bbl": 74.5,
        "intl_lng_jkm_usd_mmbtu": 13.8,
        "domestic_wellhead_gas_index_yoy_pct": 4.2,
    },
    "power": {
        "ipp_capacity_factor_pct": 38.5,
        "nepra_tariff_indexation_usd_pkr": 278.0,  # NEPRA CY26 reference USD/PKR
        "nepra_fx_indexation_multiplier": 0.9941,
        "circular_debt_pkr_bln": 1675.0,           # Power Division end-FY26 (Rs 1.675T)
    },
    "cement": {
        "richards_bay_coal_usd_t": 104.5,
        "local_cement_bag_avg_pkr": 1568.0,
        "apcma_local_dispatches_yoy_pct": 2.80,
        "apcma_export_dispatches_yoy_pct": -1.04,
    },
    "fertilizer": {
        "intl_urea_fob_usd_t": 425.0,
        "local_urea_mrp_pkr_bag": 4579.0,          # FFC Sona Urea Prilled MRP
        "intl_dap_usd_t": 890.0,
        "feed_gas_pkr_mmbtu": 597.0,               # OGRA standard feedstock slab (concessionary/SNGPL: 1597)
        "fuel_gas_pkr_mmbtu": 1597.0,              # OGRA fuel gas slab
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
        total=3, connect=3, read=3, backoff_factor=1.2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"], raise_on_status=False,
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
    """Ensures every required nested key exists without overwriting valid live values."""
    for k, v in defaults.items():
        if k not in target or target[k] is None:
            target[k] = json.loads(json.dumps(v))
        elif isinstance(v, dict) and isinstance(target[k], dict):
            deep_merge_defaults(target[k], v)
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


# =============================================================================
# 1. YAHOO FINANCE FREE DAILY PROXIES (NO API KEY)
# =============================================================================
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
    print("[1/7] Fetching daily Yahoo Finance commodity proxies...")

    # Brent / WTI -> Arab Light proxy & trailing 6M wellhead gas YoY proxy
    brent_now, brent_1y = fetch_yahoo_quote("BZ=F", range_str="1y")
    if brent_now and brent_now > 20:
        # Arab Light historically trades ~+$0.80 to +$1.50 vs Brent OSP
        data["energy"]["arab_light_usd_bbl"] = round(brent_now + 1.15, 2)
        if len(brent_1y) >= 200:
            # OGRA wellhead gas index adjusts semi-annually based on 6-month trailing crude basket YoY
            recent_6m = sum(brent_1y[-120:]) / 120.0
            prior_6m = sum(brent_1y[:120]) / 120.0
            if prior_6m > 0:
                raw_yoy = ((recent_6m - prior_6m) / prior_6m) * 100.0
                # Petroleum Policy 2012 sliding-scale elasticity (~0.65x crude move)
                data["energy"]["domestic_wellhead_gas_index_yoy_pct"] = round(raw_yoy * 0.65, 2)
        print(f"   Arab Light proxy: ${data['energy']['arab_light_usd_bbl']}/bbl | Wellhead YoY: {data['energy']['domestic_wellhead_gas_index_yoy_pct']}%")

    # SGX 62% Fe Iron Ore futures (TIO=F)
    iron_ore, _ = fetch_yahoo_quote("TIO=F")
    if iron_ore and 40 <= iron_ore <= 300:
        data["steel_and_engineering"]["iron_ore_usd_t"] = iron_ore
        print(f"   Iron Ore (TIO=F): ${iron_ore}/t")

    # US HRC Steel futures (HRC=F) — note: quoted in USD/short ton; China/Asian FOB HRC trades at ~0.72x US HRC
    hrc_us, _ = fetch_yahoo_quote("HRC=F")
    if hrc_us and 300 <= hrc_us <= 2000:
        # Convert short ton to metric ton & apply Asian CFR Pakistan discount (~0.72)
        hrc_asia_proxy = round(hrc_us * 1.10231 * 0.72, 2)
        data["steel_and_engineering"]["hrc_steel_usd_t"] = hrc_asia_proxy
        print(f"   HRC Steel Asia proxy (from HRC=F): ${hrc_asia_proxy}/t")

    # Rotterdam Coal proxy (MTF=F) — Richards Bay trades at ~0.92x API2 Rotterdam
    coal_api2, _ = fetch_yahoo_quote("MTF=F")
    if coal_api2 and 50 <= coal_api2 <= 450:
        data["cement"]["richards_bay_coal_usd_t"] = round(coal_api2 * 0.92, 2)
        print(f"   Richards Bay Coal proxy (from MTF=F): ${data['cement']['richards_bay_coal_usd_t']}/t")

    # China PSF proxy derived from Brent petrochemical feedstock curve if direct scrape unavailable
    brent_ref = brent_now or data.get("brent_usd_bbl") or data.get("commodities", {}).get("brent_usd_bbl")
    if brent_ref and float(brent_ref) > 20:
        # Empirical PTA/MEG -> China 1.4D PSF conversion formula ($/t)
        data["textiles_and_autos"]["psf_china_usd_t"] = round(580.0 + float(brent_ref) * 6.0, 2)

    # Dynamic Power FX indexation multiplier from live USD/PKR in yields.json
    live_fx = (
        data.get("usd_pkr")
        or data.get("fx", {}).get("usd_pkr")
        or data.get("macro_fx", {}).get("usd_pkr")
        or data["historical_usd_pkr_by_year"].get("2026")
    )
    if live_fx and float(live_fx) > 150:
        live_fx_f = float(live_fx)
        ref_fx = float(data["power"].get("nepra_tariff_indexation_usd_pkr") or 278.0)
        data["power"]["nepra_fx_indexation_multiplier"] = round(live_fx_f / ref_fx, 4)
        # Update FY forecast gently anchored to live spot (+3.2% annual real-effective drift)
        data["macro_fx"]["usd_pkr_fy_forecast"] = round(live_fx_f * 1.032, 2)
        # Keep current year historical USD/PKR synced
        cur_yr = str(datetime.now(PKT).year)
        data["historical_usd_pkr_by_year"][cur_yr] = round(live_fx_f, 2)


# =============================================================================
# 2. WORLD BANK COMMODITY PINK SHEET (FREE MONTHLY XLSX)
# =============================================================================
def ingest_world_bank_pink_sheet(data: dict) -> None:
    print("[2/7] Fetching World Bank Commodity Pink Sheet (XLSX)...")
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
        print("   [WARN] Could not locate CMO-Historical-Data-Monthly.xlsx link.")
        return

    resp = safe_get(xlsx_url, timeout=45)
    if not resp:
        return

    try:
        wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True, read_only=True)
        ws = wb["Monthly Prices"] if "Monthly Prices" in wb.sheetnames else wb.active

        header_row = []
        latest_row = []
        prior_yr_row = []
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

        latest_row = all_data_rows[-1]
        prior_yr_row = all_data_rows[-13] if len(all_data_rows) >= 13 else None

        def find_latest_val(substr: str) -> float | None:
            for col_i, h in enumerate(header_row):
                if substr in h:
                    # Walk backward up to 3 months in case the latest month cell is '..'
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

        print(f"   World Bank Pink Sheet ({latest_row[0]}): {', '.join(updated)}")
    except Exception as e:
        print(f"   [WARN] Pink Sheet parse failed: {e}")


# =============================================================================
# 3. SBP MONETARY POLICY STATEMENT, INFLATION MONITOR & EASYDATA HISTORY
# =============================================================================
def ingest_sbp_mpc_and_cpi(data: dict) -> None:
    print("[3/7] Fetching SBP Monetary Policy Statement & CPI Inflation Monitor...")

    # 3a. Latest MPS PDF URL & FY forecasts
    mp_resp = safe_get("https://www.sbp.org.pk/m_policy/index.asp", timeout=30)
    if mp_resp:
        soup = BeautifulSoup(mp_resp.text, "lxml")
        pdf_links = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if ".pdf" in href.lower() and re.search(r"mps|monetary", href, re.I):
                pdf_links.append(urljoin("https://www.sbp.org.pk/m_policy/", href))

        if pdf_links:
            latest_pdf = pdf_links[0]
            data["mpc_monetary_policy"]["latest_mps_pdf"] = latest_pdf
            pdf_resp = safe_get(latest_pdf, timeout=40)
            if pdf_resp:
                txt = extract_pdf_text(pdf_resp.content, max_pages=5)
                # Extract GDP growth range e.g. "3.5 - 4.5 percent" or "3.5 to 4.5%"
                m_gdp = re.search(
                    r"(?:real\s+)?GDP\s+growth[^.\n]{0,90}?(\d+(?:\.\d+)?)\s*(?:[-–to]+)\s*(\d+(?:\.\d+)?)\s*(?:percent|%)",
                    txt, re.I,
                )
                if m_gdp:
                    mid = round((float(m_gdp.group(1)) + float(m_gdp.group(2))) / 2.0, 2)
                    data["mpc_monetary_policy"]["real_gdp_growth_pct"] = mid
                    data["macro"]["real_gdp_growth_pct"] = mid

                m_cpi_fc = re.search(
                    r"(?:inflation|CPI)[^.\n]{0,90}?(?:target\s+range\s+of\s+|remain\s+within\s+|projected\s+at\s+)(\d+(?:\.\d+)?)\s*(?:[-–to]+)\s*(\d+(?:\.\d+)?)\s*(?:percent|%)",
                    txt, re.I,
                )
                if m_cpi_fc:
                    mid_cpi = round((float(m_cpi_fc.group(1)) + float(m_cpi_fc.group(2))) / 2.0, 2)
                    data["mpc_monetary_policy"]["cpi_fy_forecast_pct"] = mid_cpi
            print(f"   Latest MPS PDF: {latest_pdf}")

    # 3b. Latest SBP Inflation Monitor PDF for National CPI YoY
    now_pkt = datetime.now(PKT)
    for months_back in (0, 1, 2):
        dt = now_pkt.replace(day=1) - timedelta(days=28 * months_back)
        month_name = dt.strftime("%B")
        yr = dt.strftime("%Y")
        im_url = f"https://www.sbp.org.pk/assets/document/publications/Inflation_Monitor_-_{month_name}_{yr}.pdf"
        im_resp = safe_get(im_url, timeout=30)
        if im_resp:
            txt = extract_pdf_text(im_resp.content, max_pages=7)
            m_cpi = re.search(
                r"National\s+CPI\s+Inflation\s*\(YoY\)[^.\n]{0,60}?(\d{1,2}\.\d)\s*(?:percent|%)",
                txt, re.I,
            )
            if m_cpi:
                yoy_val = round(float(m_cpi.group(1)), 2)
                period_str = dt.strftime("%Y-%m")
                data["cpi"]["latest"]["CPI_NATIONAL_YOY"] = yoy_val
                data["cpi"]["latest"]["period"] = period_str
                data["macro"]["cpi_yoy_latest_pct"] = yoy_val

                # Append to 12-month history if new month
                hist = data["cpi"].get("national_yoy_history_12m", [])
                if not any(isinstance(x, dict) and x.get("period") == period_str for x in hist):
                    hist.append({"period": period_str, "value": yoy_val})
                    data["cpi"]["national_yoy_history_12m"] = sorted(
                        hist, key=lambda x: x["period"]
                    )[-12:]
                print(f"   SBP Inflation Monitor ({period_str}): National CPI YoY = {yoy_val}%")
                break

    # 3c. Sync current-year historical snapshots from live yields.json top-level fields
    cur_yr = str(now_pkt.year)
    pol = data.get("policy_rate") or data.get("sbp_policy_rate") or data.get("sbp", {}).get("policy_rate")
    if pol and float(pol) > 0:
        data["historical_policy_rate_by_year"][cur_yr] = round(float(pol), 2)

    kib = data.get("kibor_6m") or data.get("kibor", {}).get("6M")
    if kib and float(kib) > 0:
        data["historical_kibor_6m_by_year"][cur_yr] = round(float(kib), 2)

    pib10 = data.get("pibs", {}).get("10Y") or data.get("pkrv", {}).get("10Y")
    if pib10 and float(pib10) > 0:
        data["historical_10y_pib_by_year"][cur_yr] = round(float(pib10), 2)


# =============================================================================
# 4. PBS WEEKLY SPI (CEMENT, UREA, REBAR) & MONTHLY TEXTILE EXPORTS
# =============================================================================
def ingest_pbs_spi_and_trade(data: dict) -> None:
    print("[4/7] Fetching PBS SPI (Cement / Urea / Rebar) & Trade Summary...")

    # 4a. PBS SPI weekly page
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
                            elif ("iron bar" in row_str or "saria" in row_str or "rebar" in row_str):
                                valid = [n for n in nums if 150000 <= n <= 450000]
                                if valid:
                                    data["steel_and_engineering"]["local_rebar_pkr_t"] = round(valid[0], 2)
                    wb.close()
                    print(
                        f"   PBS SPI parsed: Cement={data['cement']['local_cement_bag_avg_pkr']} PKR, "
                        f"Urea={data['fertilizer']['local_urea_mrp_pkr_bag']} PKR, "
                        f"Rebar={data['steel_and_engineering']['local_rebar_pkr_t']} PKR/t"
                    )
                except Exception as e:
                    print(f"   [WARN] PBS SPI XLSX parse error: {e}")

    # 4b. PBS Monthly Textile Exports YoY %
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
                        pdf_txt, re.I,
                    )
                    if m_tex:
                        val = round(float(m_tex.group(1)), 2)
                        if -60.0 <= val <= 80.0:
                            data["textiles_and_autos"]["pbs_textile_exports_yoy_pct"] = val
                            print(f"   PBS Textile Exports YoY: {val}%")
                            break


# =============================================================================
# 5. SECTOR ASSOCIATIONS: APCMA (CEMENT), PAMA (AUTOS), NFDC/MNFSR (UREA)
# =============================================================================
def ingest_sector_associations(data: dict) -> None:
    print("[5/7] Fetching APCMA, PAMA, and NFDC/MNFSR monthly sector stats...")

    # 5a. APCMA Cement Dispatches (Local & Export YoY %)
    apcma = safe_get("https://www.apcma.com/data_monthly.html", timeout=25)
    if apcma:
        soup = BeautifulSoup(apcma.text, "lxml")
        txt = soup.get_text(" ", strip=True)
        m_loc = re.search(r"Local\s+Dispatches[^%\n]{0,80}?([+-]?\d{1,2}\.\d{1,2})\s*%", txt, re.I)
        m_exp = re.search(r"Export\s+Dispatches[^%\n]{0,80}?([+-]?\d{1,2}\.\d{1,2})\s*%", txt, re.I)
        if m_loc:
            data["cement"]["apcma_local_dispatches_yoy_pct"] = round(float(m_loc.group(1)), 2)
        if m_exp:
            data["cement"]["apcma_export_dispatches_yoy_pct"] = round(float(m_exp.group(1)), 2)

    # 5b. PAMA Monthly Auto Sales Write-up PDF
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
                        ptxt, re.I,
                    )
                    if m_car:
                        val = float(m_car.group(1))
                        sign = -1.0 if re.search(r"declin|fell|slip|down", m_car.group(0), re.I) else 1.0
                        data["textiles_and_autos"]["pama_auto_sales_yoy_pct"] = round(sign * val, 2)
                        print(f"   PAMA Auto Sales YoY: {data['textiles_and_autos']['pama_auto_sales_yoy_pct']}%")
                        break

    # 5c. NFDC / MNFSR Monthly Fertilizer Review PDF (Urea offtake YoY %)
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
                        ftxt, re.I,
                    )
                    if m_ur:
                        sign = -1.0 if m_ur.group(1).lower() in ("decreased", "fell") else 1.0
                        data["fertilizer"]["nfmdc_urea_offtake_yoy_pct"] = round(sign * float(m_ur.group(2)), 2)
                        print(f"   NFDC Urea Offtake YoY: {data['fertilizer']['nfmdc_urea_offtake_yoy_pct']}%")
                        break


# =============================================================================
# 6. NEPRA TARIFF / QTA & OGRA GAS NOTIFICATIONS
# =============================================================================
def ingest_nepra_and_ogra(data: dict) -> None:
    print("[6/7] Checking NEPRA tariff notifications & OGRA gas tariff schedule...")
    # NEPRA latest quarterly/monthly adjustment notification check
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
                        # B3 industrial energy base (27.00) + latest QTA + est. FCA (2.86)
                        data["macro_fx"]["industrial_electricity_pkr_kwh"] = round(27.0 + qta + 2.86, 2)
                        print(f"   NEPRA Industrial B3 Tariff updated (QTA Rs {qta}): Rs {data['macro_fx']['industrial_electricity_pkr_kwh']}/kWh")
                        break


# =============================================================================
# 7. MAIN ENTRYPOINT
# =============================================================================
def main():
    parser = argparse.ArgumentParser(description="Enrich data/yields.json with all missing PakX macro & sector fields.")
    parser.add_argument("--path", default=DEFAULT_YIELDS_PATH, help="Path to yields.json")
    parser.add_argument(
        "--cadence",
        choices=["all", "daily", "weekly", "monthly"],
        default="all",
        help="Run only daily proxies or full macro/sector ingestion",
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

    # Always run daily proxies & dynamic FX indexation
    ingest_daily_market_proxies(data)

    if args.cadence in ("all", "weekly", "monthly"):
        ingest_pbs_spi_and_trade(data)

    if args.cadence in ("all", "monthly"):
        ingest_world_bank_pink_sheet(data)
        ingest_sbp_mpc_and_cpi(data)
        ingest_sector_associations(data)
        ingest_nepra_and_ogra(data)

    now_utc = datetime.now(timezone.utc)
    now_pkt = now_utc.astimezone(PKT)
    data["macro_enrichment_updated_utc"] = now_utc.isoformat()
    data["macro_enrichment_updated_pkt"] = now_pkt.strftime("%Y-%m-%d %I:%M %p PKT")

    os.makedirs(os.path.dirname(args.path) or ".", exist_ok=True)
    tmp_path = args.path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, args.path)

    print(f"\n[7/7] Done! Saved enriched {args.path} (cadence={args.cadence}).")


if __name__ == "__main__":
    main()

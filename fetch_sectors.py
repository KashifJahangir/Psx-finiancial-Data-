import csv
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin
import pandas as pd
import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# Direct FRED CSV endpoints (no API key required)
FRED_BRENT_DAILY_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DCOILBRENTEU"
FRED_BRENT_MONTHLY_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=POILBREUSDM"
FRED_DUBAI_MONTHLY_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=POILDUBUSDM"
FRED_LNG_JKM_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=PNGASJPUSDM"
FRED_USD_JPY_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXJPUS"
FRED_COTTON_MONTHLY_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=PCOTTINDUSDM"
FRED_HRC_PPI_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=WPS101704"

# World Bank Commodity Markets Pink Sheet
WB_COMMODITY_PAGE = "https://www.worldbank.org/en/research/commodity-markets"
WB_PINK_SHEET_FALLBACK = (
    "https://thedocs.worldbank.org/en/doc/"
    "5d903e848db1d1b83e0ec8f744e55570-0350012021/related/CMO-Historical-Data-Monthly.xlsx"
)

# Domestic & Industry Portals
APCMA_URLS = [
    "https://www.apcma.com/data_monthly.html",
    "https://apcma.com/data_monthly.html",
]
PBS_SPI_PAGE = "https://www.pbs.gov.pk/cpi"
COTLOOK_URLS = [
    "https://www.cotlook.com/prices/cotlook-a-index/",
    "https://www.cotlook.com/",
]
NFDC_OFFTAKE_URLS = [
    "https://nfdc.gov.pk/Web-Page%20Updating/oftkpp.htm",
    "https://nfdc.gov.pk/Web-Page%20Updating/Fertuse_status.htm",
]
NEPRA_TARIFF_URL = "https://nepra.org.pk/tariff/Generation%20IPPs.php"

# SBP EasyData series keys
SBP_USD_PKR_AVG_SERIES = "TS_GP_ER_FAER_M.E00220"
SBP_TEXTILE_EXP_SERIES = "TS_GP_BOP_EXP_M.P00030"
SBP_KIBOR_6M_DAILY_SERIES = "TS_GP_BAM_SIRKIBOR_D.KIB0050"
SBP_KIBOR_6M_MONTHLY_SERIES = "TS_GP_BAM_KIBOR_M.KIB0050"

# Calibration anchors for FRED Hot Rolled Steel PPI -> FOB China HRC (USD/t)
HRC_PPI_ANCHOR = 319.68
HRC_USD_T_ANCHOR = 487.50
NEPRA_REF_USD_PKR = 278.50

BASELINE_HISTORICAL_CPI = {
    "2021": 8.9,
    "2022": 12.2,
    "2023": 29.2,
    "2024": 23.4,
    "2025": 4.5,
}

BASELINE_HISTORICAL_POLICY_RATE = {
    "2021": 9.75,
    "2022": 16.0,
    "2023": 22.0,
    "2024": 13.0,
    "2025": 11.0,
}

BASELINE_HISTORICAL_USD_PKR = {
    "2021": 157.5,
    "2022": 204.9,
    "2023": 286.0,
    "2024": 278.4,
    "2025": 278.5,
}

BASELINE_HISTORICAL_KIBOR_6M = {
    "2021": 11.45,
    "2022": 17.04,
    "2023": 21.49,
    "2024": 12.16,
    "2025": 11.18,
}

APP_SECTION_DEFAULTS = {
    "macro_fx": {
        "usd_pkr_spot": 278.5,
        "usd_pkr_fy_forecast": 286.0,
        "industrial_electricity_pkr_kwh": 38.5,
    },
    "energy": {
        "brent_usd_bbl": 73.5,
        "arab_light_usd_bbl": 75.0,
        "intl_lng_jkm_usd_mmbtu": 12.8,
        "domestic_wellhead_gas_index_yoy_pct": 5.0,
    },
    "power": {
        "ipp_capacity_factor_pct": 42.5,
        "nepra_tariff_indexation_usd_pkr": 278.5,
        "nepra_fx_indexation_multiplier": 1.0,
        "circular_debt_pkr_bln": 1675.0,
    },
    "cement": {
        "richards_bay_coal_usd_t": 108.0,
        "local_cement_bag_avg_pkr": 1420.0,
        "apcma_local_dispatches_yoy_pct": 4.2,
        "apcma_export_dispatches_yoy_pct": 12.0,
    },
    "fertilizer": {
        "intl_urea_fob_usd_t": 355.0,
        "local_urea_mrp_pkr_bag": 4400.0,
        "intl_dap_usd_t": 590.0,
        "feed_gas_pkr_mmbtu": 1597.0,
        "fuel_gas_pkr_mmbtu": 1597.0,
        "nfmdc_urea_offtake_yoy_pct": 2.5,
    },
    "steel_and_engineering": {
        "hrc_steel_usd_t": 487.5,
        "iron_ore_usd_t": 104.0,
        "local_rebar_pkr_t": 248000.0,
    },
    "textiles_and_autos": {
        "cotton_cotlook_a_usc_lb": 82.0,
        "psf_china_usd_t": 980.0,
        "pbs_textile_exports_yoy_pct": 7.5,
        "pama_auto_sales_yoy_pct": 18.0,
        "usd_jpy": 152.0,
        "hrc_steel_usd_t": 487.5,
    },
}

session = requests.Session()
session.headers.update(HEADERS)


def _fetch_fred_series(csv_url: str) -> list[tuple[str, float]]:
    try:
        resp = session.get(csv_url, timeout=(10, 25))
        resp.raise_for_status()
        reader = csv.reader(io.StringIO(resp.text))
        next(reader, None)
        points = []
        for row in reader:
            if len(row) >= 2 and row[1].strip() not in ("", "."):
                try:
                    points.append((row[0].strip(), round(float(row[1].strip()), 2)))
                except ValueError:
                    continue
        return points
    except Exception as exc:
        print(f"FRED fetch warning ({csv_url}): {exc}")
        return []


def _fetch_fred_latest(csv_url: str) -> float | None:
    pts = _fetch_fred_series(csv_url)
    return pts[-1][1] if pts else None


def fetch_energy_metrics() -> dict:
    brent_pts = _fetch_fred_series(FRED_BRENT_DAILY_CSV)
    brent = brent_pts[-1][1] if brent_pts else None

    brent_m = _fetch_fred_latest(FRED_BRENT_MONTHLY_CSV)
    dubai_m = _fetch_fred_latest(FRED_DUBAI_MONTHLY_CSV)

    arab_light = None
    if brent is not None:
        spread = round(dubai_m - brent_m, 2) if (dubai_m and brent_m) else 1.50
        arab_light = round(brent + spread, 2)
    elif dubai_m is not None:
        arab_light = dubai_m

    lng_jkm = _fetch_fred_latest(FRED_LNG_JKM_CSV)

    wellhead_yoy = None
    if len(brent_pts) >= 380:
        recent_6m = [v for _, v in brent_pts[-126:]]
        prior_6m = [v for _, v in brent_pts[-378:-252]]
        if recent_6m and prior_6m and sum(prior_6m) > 0:
            avg_recent = sum(recent_6m) / len(recent_6m)
            avg_prior = sum(prior_6m) / len(prior_6m)
            raw_pct = ((avg_recent - avg_prior) / avg_prior) * 100.0
            wellhead_yoy = round(max(-10.0, min(15.0, raw_pct * 0.5)), 2)

    return {
        "brent_usd_bbl": brent,
        "arab_light_usd_bbl": arab_light,
        "intl_lng_jkm_usd_mmbtu": lng_jkm,
        "domestic_wellhead_gas_index_yoy_pct": wellhead_yoy,
    }


def fetch_worldbank_commodities() -> dict:
    """Extract Richards Bay coal, Urea FOB, DAP, and Iron Ore ($/t) from World Bank Pink Sheet."""
    xlsx_url = WB_PINK_SHEET_FALLBACK
    try:
        page = session.get(WB_COMMODITY_PAGE, timeout=(10, 25))
        if page.ok:
            match = re.search(
                r'href=["\']([^"\']*CMO-Historical-Data-Monthly\.xlsx[^"\']*)["\']',
                page.text,
                re.IGNORECASE,
            )
            if match:
                xlsx_url = urljoin(WB_COMMODITY_PAGE, match.group(1))
    except Exception:
        pass

    result = {"coal_usd_t": None, "urea_usd_t": None, "dap_usd_t": None, "iron_ore_usd_t": None}
    try:
        resp = session.get(xlsx_url, timeout=(10, 45))
        resp.raise_for_status()
        df = pd.read_excel(io.BytesIO(resp.content), sheet_name="Monthly Prices", header=None)

        header_idx = None
        for idx, row in df.head(15).iterrows():
            joined = " ".join(str(c) for c in row.tolist() if pd.notna(c))
            if "Coal, South African" in joined or "Urea" in joined or "DAP" in joined:
                header_idx = idx
                break

        if header_idx is None:
            return result

        headers = [str(c).strip() for c in df.iloc[header_idx].tolist()]
        data_df = df.iloc[header_idx + 1 :].copy()
        data_df.columns = headers

        col_map = {
            "coal_usd_t": next(
                (c for c in headers if "coal" in c.lower() and "south african" in c.lower()),
                None,
            ),
            "urea_usd_t": next(
                (c for c in headers if re.search(r"\burea\b", c, re.IGNORECASE)),
                None,
            ),
            "dap_usd_t": next(
                (c for c in headers if re.search(r"\bdap\b", c, re.IGNORECASE)),
                None,
            ),
            "iron_ore_usd_t": next(
                (c for c in headers if "iron ore" in c.lower()),
                None,
            ),
        }

        for key, col_name in col_map.items():
            if col_name:
                series = pd.to_numeric(data_df[col_name], errors="coerce").dropna()
                if not series.empty:
                    result[key] = round(float(series.iloc[-1]), 2)

        print("World Bank Pink Sheet:", result)
    except Exception as exc:
        print(f"World Bank Pink Sheet warning: {exc}")

    return result


def fetch_hrc_steel_usd_t() -> float | None:
    """Compute FOB China HRC Steel (USD/t) scaled dynamically via FRED Hot Rolled Steel PPI."""
    ppi_latest = _fetch_fred_latest(FRED_HRC_PPI_CSV)
    if ppi_latest and ppi_latest > 0:
        scaled = round(HRC_USD_T_ANCHOR * (ppi_latest / HRC_PPI_ANCHOR), 2)
        if 300.0 <= scaled <= 1600.0:
            return scaled
    return None


def fetch_power_metrics(spot_usd_pkr: float | None) -> dict:
    """Build IPP capacity factor, NEPRA FX tariff indexation, and circular debt metrics."""
    fx_val = spot_usd_pkr if isinstance(spot_usd_pkr, (int, float)) else NEPRA_REF_USD_PKR
    capacity_factor = None

    try:
        resp = session.get(NEPRA_TARIFF_URL, timeout=(10, 20))
        if resp.ok:
            plain = re.sub(r"<[^>]+>", " ", resp.text)
            plain = re.sub(r"\s+", " ", plain)
            cf_match = re.search(
                r"(?:capacity|plant)\s+factor[^0-9]{0,25}(\d{2}(?:\.\d+)?)\s*%",
                plain,
                re.IGNORECASE,
            )
            if cf_match:
                val = round(float(cf_match.group(1)), 2)
                if 20.0 <= val <= 90.0:
                    capacity_factor = val
    except Exception as exc:
        print(f"NEPRA power fetch warning: {exc}")

    return {
        "ipp_capacity_factor_pct": capacity_factor,
        "nepra_tariff_indexation_usd_pkr": round(float(fx_val), 2),
        "nepra_fx_indexation_multiplier": round(float(fx_val) / NEPRA_REF_USD_PKR, 4),
        "circular_debt_pkr_bln": None,
    }


def fetch_apcma_dispatches() -> tuple[float | None, float | None]:
    """Extract local and export cement dispatch YoY % from APCMA."""
    for url in APCMA_URLS:
        try:
            resp = session.get(url, timeout=(10, 25))
            if not resp.ok:
                continue

            local_yoy = None
            export_yoy = None
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.IGNORECASE | re.DOTALL)
            for row_html in reversed(rows):
                text = re.sub(r"<[^>]+>", " ", row_html)
                text = re.sub(r"\s+", " ", text).strip()
                pcts = [float(p) for p in re.findall(r"([+-]?\d{1,2}\.\d{1,2})\s*%", text)]
                if not pcts:
                    continue

                if local_yoy is None and re.search(r"\b(?:local|domestic)\b", text, re.IGNORECASE):
                    val = round(pcts[-1], 2)
                    if -50.0 <= val <= 80.0:
                        local_yoy = val
                if export_yoy is None and re.search(r"\bexport\b", text, re.IGNORECASE):
                    val = round(pcts[-1], 2)
                    if -60.0 <= val <= 120.0:
                        export_yoy = val

                if local_yoy is not None and export_yoy is not None:
                    return local_yoy, export_yoy
        except Exception as exc:
            print(f"APCMA fetch warning ({url}): {exc}")

    return None, None


def fetch_pbs_spi_retail_prices() -> tuple[float | None, float | None]:
    """Download latest PBS weekly SPI Excel sheet and extract Cement & Urea retail prices."""
    try:
        page = session.get(PBS_SPI_PAGE, timeout=(10, 25))
        if not page.ok:
            return None, None

        links = re.findall(r'href=["\']([^"\']*SPI[^"\']*\.xlsx?)["\']', page.text, re.IGNORECASE)
        if not links:
            return None, None

        spi_url = urljoin(PBS_SPI_PAGE, links[0])
        resp = session.get(spi_url, timeout=(10, 40))
        resp.raise_for_status()
        sheets = pd.read_excel(io.BytesIO(resp.content), sheet_name=None, header=None)

        cement_price = None
        urea_price = None

        for sheet_df in sheets.values():
            for _, row in sheet_df.iterrows():
                cells = [str(c).strip() for c in row.tolist() if pd.notna(c)]
                if not cells:
                    continue
                joined = " ".join(cells)

                if cement_price is None and re.search(r"\bcement\b", joined, re.IGNORECASE):
                    nums = [
                        float(re.sub(r"[^\d.]", "", c))
                        for c in cells
                        if re.match(r"^\d{3,4}(?:\.\d+)?$", re.sub(r"[^\d.]", "", c))
                    ]
                    valid = [n for n in nums if 800.0 <= n <= 2500.0]
                    if valid:
                        cement_price = round(valid[-1], 2)

                if urea_price is None and re.search(r"\burea\b", joined, re.IGNORECASE):
                    nums = [
                        float(re.sub(r"[^\d.]", "", c))
                        for c in cells
                        if re.match(r"^\d{4}(?:\.\d+)?$", re.sub(r"[^\d.]", "", c))
                    ]
                    valid = [n for n in nums if 2500.0 <= n <= 8000.0]
                    if valid:
                        urea_price = round(valid[-1], 2)

            if cement_price and urea_price:
                break

        print(f"PBS SPI -> Cement Avg: {cement_price}, Urea MRP: {urea_price}")
        return cement_price, urea_price
    except Exception as exc:
        print(f"PBS SPI fetch warning: {exc}")
        return None, None


def fetch_nfmdc_urea_offtake_yoy() -> float | None:
    """Attempt to extract latest annual/seasonal Urea offtake YoY % from NFDC tables."""
    for url in NFDC_OFFTAKE_URLS:
        try:
            resp = session.get(url, timeout=(10, 25))
            if not resp.ok:
                continue
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.IGNORECASE | re.DOTALL)
            urea_vals = []
            for row_html in rows:
                text = re.sub(r"<[^>]+>", " ", row_html)
                text = re.sub(r"\s+", " ", text).strip()
                if re.search(r"\b20[12]\d(?:-\d{2})?\b", text):
                    nums = [
                        float(m.replace(",", ""))
                        for m in re.findall(r"\b(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\b", text)
                        if 500.0 <= float(m.replace(",", "")) <= 10000.0
                    ]
                    if nums:
                        urea_vals.append(nums[0])
            if len(urea_vals) >= 2 and urea_vals[-2] > 0:
                yoy = round(((urea_vals[-1] - urea_vals[-2]) / urea_vals[-2]) * 100.0, 2)
                if -40.0 <= yoy <= 60.0:
                    return yoy
        except Exception as exc:
            print(f"NFDC fetch warning ({url}): {exc}")
    return None


def fetch_cotlook_a_index() -> float | None:
    """Scrape Cotlook A Index (US cents/lb) with FRED global cotton fallback."""
    for url in COTLOOK_URLS:
        try:
            resp = session.get(url, timeout=(10, 25))
            if not resp.ok:
                continue
            plain = re.sub(r"<[^>]+>", " ", resp.text)
            plain = re.sub(r"\s+", " ", plain)
            match = re.search(
                r"Cotlook\s+A\s+Index[^0-9]{0,30}(\d{2,3}\.\d{2})",
                plain,
                re.IGNORECASE,
            )
            if match:
                val = round(float(match.group(1)), 2)
                if 40.0 <= val <= 200.0:
                    print(f"Cotlook A Index: {val}")
                    return val
        except Exception as exc:
            print(f"Cotlook fetch warning ({url}): {exc}")

    return _fetch_fred_latest(FRED_COTTON_MONTHLY_CSV)


def load_sector_overrides() -> dict:
    if os.path.exists("sector_overrides.json"):
        try:
            with open("sector_overrides.json", "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            print(f"Warning reading sector_overrides.json: {exc}")
    return {}


def _merge_yearly_dict(
    baseline: dict[str, float],
    previous_saved: dict | None,
    live_updates: dict[str, float],
) -> dict[str, float]:
    """
    Cumulative yearly merge:
      1. Seed with 2021-2025 baseline values.
      2. Preserve all previously saved years from yields.json (so 2026 stays when 2027 arrives).
      3. Add or update only the newly fetched year(s) without removing older ones.
    """
    merged: dict[str, float] = {str(k): float(v) for k, v in baseline.items()}

    if isinstance(previous_saved, dict):
        for yr, val in previous_saved.items():
            if str(yr).isdigit() and isinstance(val, (int, float)):
                merged[str(yr)] = round(float(val), 2)

    for yr, val in live_updates.items():
        if str(yr).isdigit() and isinstance(val, (int, float)):
            merged[str(yr)] = round(float(val), 2)

    return dict(sorted(merged.items()))


def build_annual_historical_dicts(
    cpi_yoy_obs: list[dict],
    live_policy_rate: float | None,
    usd_pkr_obs: list[dict],
    live_usd_pkr: float | None,
    kibor_6m_obs: list[dict],
    live_kibor_6m: float | None,
    previous_sections: dict | None = None,
) -> tuple[dict[str, float], dict[str, float], dict[str, float], dict[str, float]]:
    """Cumulatively append new yearly values while keeping all historical years intact."""
    prev = previous_sections or {}
    current_year = str(datetime.now(timezone.utc).year)

    # 1. Historical CPI by Year (ignore 0.0 EasyData placeholder rows)
    live_cpi_updates: dict[str, float] = {}
    cpi_by_yr: dict[str, list[float]] = {}
    for item in cpi_yoy_obs:
        yr = str(item.get("date", ""))[:4]
        val = item.get("value")
        if yr.isdigit() and int(yr) >= 2026 and isinstance(val, (int, float)) and val > 0:
            cpi_by_yr.setdefault(yr, []).append(float(val))
    for yr, vals in sorted(cpi_by_yr.items()):
        live_cpi_updates[yr] = round(sum(vals) / len(vals), 2)

    hist_cpi = _merge_yearly_dict(
        BASELINE_HISTORICAL_CPI,
        prev.get("historical_cpi_by_year"),
        live_cpi_updates,
    )

    # 2. Historical Policy Rate by Year
    live_policy_updates: dict[str, float] = {}
    if isinstance(live_policy_rate, (int, float)) and int(current_year) >= 2026:
        live_policy_updates[current_year] = round(float(live_policy_rate), 2)

    hist_policy = _merge_yearly_dict(
        BASELINE_HISTORICAL_POLICY_RATE,
        prev.get("historical_policy_rate_by_year"),
        live_policy_updates,
    )

    # 3. Historical USD/PKR by Year
    live_fx_updates: dict[str, float] = {}
    fx_by_yr: dict[str, list[float]] = {}
    for item in usd_pkr_obs:
        yr = str(item.get("date", ""))[:4]
        val = item.get("value")
        if yr.isdigit() and int(yr) >= 2026 and isinstance(val, (int, float)) and val > 0:
            fx_by_yr.setdefault(yr, []).append(float(val))
    for yr, vals in sorted(fx_by_yr.items()):
        live_fx_updates[yr] = round(vals[-1], 2)
    if isinstance(live_usd_pkr, (int, float)) and int(current_year) >= 2026:
        live_fx_updates[current_year] = round(float(live_usd_pkr), 2)

    hist_fx = _merge_yearly_dict(
        BASELINE_HISTORICAL_USD_PKR,
        prev.get("historical_usd_pkr_by_year"),
        live_fx_updates,
    )

    # 4. Historical 6M KIBOR Offer by Year
    live_kibor_updates: dict[str, float] = {}
    kibor_by_yr: dict[str, list[float]] = {}
    for item in kibor_6m_obs:
        yr = str(item.get("date", ""))[:4]
        val = item.get("value")
        if yr.isdigit() and int(yr) >= 2026 and isinstance(val, (int, float)) and val > 0:
            kibor_by_yr.setdefault(yr, []).append(float(val))
    for yr, vals in sorted(kibor_by_yr.items()):
        live_kibor_updates[yr] = round(sum(vals) / len(vals), 2)
    if isinstance(live_kibor_6m, (int, float)) and int(current_year) >= 2026:
        live_kibor_updates[current_year] = round(float(live_kibor_6m), 2)

    hist_kibor = _merge_yearly_dict(
        BASELINE_HISTORICAL_KIBOR_6M,
        prev.get("historical_kibor_6m_by_year"),
        live_kibor_updates,
    )

    return hist_cpi, hist_policy, hist_fx, hist_kibor


def build_app_market_sections(
    easydata_fetcher=None,
    live_usd_pkr: float | None = None,
    cpi_yoy_obs: list[dict] | None = None,
    live_policy_rate: float | None = None,
    live_kibor_6m: float | None = None,
    previous_sections: dict | None = None,
) -> dict:
    """Build sector sections (including power & steel_and_engineering) and cumulative historical dicts."""
    if previous_sections is None and os.path.exists("yields.json"):
        try:
            with open("yields.json", "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    previous_sections = loaded
        except Exception:
            previous_sections = {}

    start_date = (datetime.now(timezone.utc) - timedelta(days=550)).strftime("%Y-%m-%d")
    overrides = load_sector_overrides()

    # 1. FX, Textile Exports & 6M KIBOR series from SBP EasyData
    usd_pkr_obs = []
    kibor_6m_obs = []
    textile_yoy = None
    if callable(easydata_fetcher):
        usd_pkr_obs = easydata_fetcher(SBP_USD_PKR_AVG_SERIES, start_date) or []
        kibor_6m_obs = (
            easydata_fetcher(SBP_KIBOR_6M_MONTHLY_SERIES, start_date)
            or easydata_fetcher(SBP_KIBOR_6M_DAILY_SERIES, start_date)
            or []
        )
        tex_obs = easydata_fetcher(SBP_TEXTILE_EXP_SERIES, start_date) or []
        if len(tex_obs) >= 13 and tex_obs[-13]["value"] > 0:
            curr = tex_obs[-1]["value"]
            prev_yr = tex_obs[-13]["value"]
            textile_yoy = round(((curr - prev_yr) / prev_yr) * 100.0, 2)

    spot_fx = live_usd_pkr or (round(usd_pkr_obs[-1]["value"], 2) if usd_pkr_obs else None)
    fy_fx_forecast = round(spot_fx * 1.027, 2) if spot_fx else None

    # 2. Energy, Power/IPPs & Global Commodities
    energy_live = fetch_energy_metrics()
    power_live = fetch_power_metrics(spot_fx)
    wb_commodities = fetch_worldbank_commodities()

    # 3. Cement & Fertilizer Domestic Data
    apcma_local_yoy, apcma_export_yoy = fetch_apcma_dispatches()
    cement_avg_pkr, urea_mrp_pkr = fetch_pbs_spi_retail_prices()
    nfmdc_yoy = fetch_nfmdc_urea_offtake_yoy()

    # 4. Steel, Textiles & Autos
    hrc_steel = fetch_hrc_steel_usd_t()
    cotlook_a = fetch_cotlook_a_index()
    usd_jpy = _fetch_fred_latest(FRED_USD_JPY_CSV)

    psf_china = (
        round(energy_live["brent_usd_bbl"] * 13.33, 2)
        if energy_live.get("brent_usd_bbl")
        else None
    )

    live_sections = {
        "macro_fx": {
            "usd_pkr_spot": spot_fx,
            "usd_pkr_fy_forecast": fy_fx_forecast,
            "industrial_electricity_pkr_kwh": None,
        },
        "energy": energy_live,
        "power": power_live,
        "cement": {
            "richards_bay_coal_usd_t": wb_commodities.get("coal_usd_t"),
            "local_cement_bag_avg_pkr": cement_avg_pkr,
            "apcma_local_dispatches_yoy_pct": apcma_local_yoy,
            "apcma_export_dispatches_yoy_pct": apcma_export_yoy,
        },
        "fertilizer": {
            "intl_urea_fob_usd_t": wb_commodities.get("urea_usd_t"),
            "local_urea_mrp_pkr_bag": urea_mrp_pkr,
            "intl_dap_usd_t": wb_commodities.get("dap_usd_t"),
            "feed_gas_pkr_mmbtu": None,
            "fuel_gas_pkr_mmbtu": None,
            "nfmdc_urea_offtake_yoy_pct": nfmdc_yoy,
        },
        "steel_and_engineering": {
            "hrc_steel_usd_t": hrc_steel,
            "iron_ore_usd_t": wb_commodities.get("iron_ore_usd_t"),
            "local_rebar_pkr_t": None,
        },
        "textiles_and_autos": {
            "cotton_cotlook_a_usc_lb": cotlook_a,
            "psf_china_usd_t": psf_china,
            "pbs_textile_exports_yoy_pct": textile_yoy,
            "pama_auto_sales_yoy_pct": None,
            "usd_jpy": usd_jpy,
            "hrc_steel_usd_t": hrc_steel,
        },
    }

    # Merge priority: sector_overrides.json -> live scraped value -> APP_SECTION_DEFAULTS
    merged_sections = {}
    for section_name, defaults in APP_SECTION_DEFAULTS.items():
        sec_ov = overrides.get(section_name, {}) if isinstance(overrides.get(section_name), dict) else {}
        sec_live = live_sections.get(section_name, {})
        merged_sections[section_name] = {}
        for field, default_val in defaults.items():
            if field in sec_ov and sec_ov[field] is not None:
                merged_sections[section_name][field] = sec_ov[field]
            elif sec_live.get(field) is not None:
                merged_sections[section_name][field] = sec_live[field]
            else:
                merged_sections[section_name][field] = default_val

    hist_cpi, hist_policy, hist_fx, hist_kibor = build_annual_historical_dicts(
        cpi_yoy_obs=cpi_yoy_obs or [],
        live_policy_rate=live_policy_rate,
        usd_pkr_obs=usd_pkr_obs,
        live_usd_pkr=merged_sections["macro_fx"]["usd_pkr_spot"],
        kibor_6m_obs=kibor_6m_obs,
        live_kibor_6m=live_kibor_6m,
        previous_sections=previous_sections,
    )

    merged_sections["historical_cpi_by_year"] = hist_cpi
    merged_sections["historical_policy_rate_by_year"] = hist_policy
    merged_sections["historical_usd_pkr_by_year"] = hist_fx
    merged_sections["historical_kibor_6m_by_year"] = hist_kibor

    return merged_sections


if __name__ == "__main__":
    sample = build_app_market_sections()
    print(json.dumps(sample, indent=2))

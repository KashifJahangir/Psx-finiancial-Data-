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

FRED_BRENT_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DCOILBRENTEU"
FRED_BRENT_M_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=POILBREUSDM"
FRED_DUBAI_M_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=POILDUBUSDM"
FRED_COTTON_M_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=PCOTTINDUSDM"

WB_COMMODITY_PAGE = "https://www.worldbank.org/en/research/commodity-markets"
WB_PINK_SHEET_FALLBACK = (
    "https://thedocs.worldbank.org/en/doc/"
    "5d903e848db1d1b83e0ec8f744e55570-0350012021/related/CMO-Historical-Data-Monthly.xlsx"
)

APCMA_URLS = [
    "https://www.apcma.com/data_monthly.html",
    "https://apcma.com/data_monthly.html",
]
PBS_SPI_PAGE = "https://www.pbs.gov.pk/cpi"
COTLOOK_URLS = [
    "https://www.cotlook.com/prices/cotlook-a-index/",
    "https://www.cotlook.com/",
]

# SBP EasyData series keys for FX and Monthly Textile Exports
SBP_USD_PKR_AVG_SERIES = "TS_GP_ER_FAER_M.E00220"
SBP_USD_PKR_EOP_SERIES = "TS_GP_ER_FAER_M.E00230"
SBP_TEXTILE_EXP_SERIES = "TS_GP_BOP_EXP_M.P00030"

SECTOR_DEFAULTS = {
    "E_AND_P": {
        "brent_usd_bbl": 74.5,
        "arab_light_usd_bbl": 75.2,
        "usd_pkr_avg": 278.5,
        "usd_pkr_eop": 278.5,
    },
    "CEMENT": {
        "richards_bay_coal_usd_ton": 108.0,
        "apcma_dispatches_yoy_pct": 4.2,
        "cement_bag_mrp_pkr": 1420.0,
    },
    "FERTILIZER": {
        "urea_bag_price_pkr": 4650.0,
        "feed_gas_tariff_mmbtu_pkr": 1597.0,
        "fuel_gas_tariff_mmbtu_pkr": 1597.0,
        "dap_intl_usd_ton": 585.0,
    },
    "REGULATED_IPP": {
        "nepra_tariff_indexation_usd_pkr": 278.5,
        "ipp_capacity_utilization_pct": 38.5,
    },
    "TEXTILE": {
        "cotton_cotlook_a_cents_lb": 79.5,
        "pbs_textile_exports_yoy_pct": 6.8,
    },
}

session = requests.Session()
session.headers.update(HEADERS)


def _fetch_fred_latest(csv_url: str) -> float | None:
    try:
        resp = session.get(csv_url, timeout=25)
        resp.raise_for_status()
        reader = csv.reader(io.StringIO(resp.text))
        next(reader, None)  # skip header
        latest_val = None
        for row in reader:
            if len(row) >= 2 and row[1].strip() not in ("", "."):
                try:
                    latest_val = round(float(row[1].strip()), 2)
                except ValueError:
                    continue
        return latest_val
    except Exception as exc:
        print(f"FRED fetch warning ({csv_url}): {exc}")
        return None


def fetch_oil_benchmarks() -> tuple[float | None, float | None]:
    brent = _fetch_fred_latest(FRED_BRENT_CSV)
    brent_m = _fetch_fred_latest(FRED_BRENT_M_CSV)
    dubai_m = _fetch_fred_latest(FRED_DUBAI_M_CSV)

    arab_light = None
    if brent is not None:
        spread = round(dubai_m - brent_m, 2) if (dubai_m and brent_m) else 0.70
        arab_light = round(brent + spread, 2)
    elif dubai_m is not None:
        arab_light = dubai_m

    return brent, arab_light


def fetch_worldbank_commodities() -> tuple[float | None, float | None]:
    """Extract Richards Bay thermal coal and DAP prices ($/mt) from World Bank Pink Sheet."""
    xlsx_url = WB_PINK_SHEET_FALLBACK
    try:
        page = session.get(WB_COMMODITY_PAGE, timeout=25)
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

    try:
        resp = session.get(xlsx_url, timeout=45)
        resp.raise_for_status()
        df = pd.read_excel(io.BytesIO(resp.content), sheet_name="Monthly Prices", header=None)

        # Find header row containing commodity names
        header_idx = None
        for idx, row in df.head(15).iterrows():
            joined = " ".join(str(c) for c in row.tolist() if pd.notna(c))
            if "Coal, South African" in joined or "DAP" in joined:
                header_idx = idx
                break

        if header_idx is None:
            return None, None

        headers = [str(c).strip() for c in df.iloc[header_idx].tolist()]
        data_df = df.iloc[header_idx + 1 :].copy()
        data_df.columns = headers

        coal_col = next((c for c in headers if "coal" in c.lower() and "south african" in c.lower()), None)
        dap_col = next((c for c in headers if re.search(r"\bdap\b", c, re.IGNORECASE)), None)

        coal_val = None
        if coal_col:
            series = pd.to_numeric(data_df[coal_col], errors="coerce").dropna()
            if not series.empty:
                coal_val = round(float(series.iloc[-1]), 2)

        dap_val = None
        if dap_col:
            series = pd.to_numeric(data_df[dap_col], errors="coerce").dropna()
            if not series.empty:
                dap_val = round(float(series.iloc[-1]), 2)

        print(f"World Bank Pink Sheet -> Coal: {coal_val}, DAP: {dap_val}")
        return coal_val, dap_val
    except Exception as exc:
        print(f"World Bank Pink Sheet warning: {exc}")
        return None, None


def fetch_apcma_dispatches_yoy() -> float | None:
    """Scrape latest monthly/cumulative cement dispatches YoY % from APCMA."""
    for url in APCMA_URLS:
        try:
            resp = session.get(url, timeout=25)
            if not resp.ok:
                continue
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.IGNORECASE | re.DOTALL)
            for row_html in reversed(rows):
                text = re.sub(r"<[^>]+>", " ", row_html)
                text = re.sub(r"\s+", " ", text).strip()
                if re.search(r"\b(?:total|growth|yoy|%)\b", text, re.IGNORECASE):
                    pct_matches = re.findall(r"([+-]?\d{1,2}\.\d{1,2})\s*%", text)
                    if pct_matches:
                        val = round(float(pct_matches[-1]), 2)
                        if -50.0 <= val <= 80.0:
                            print(f"APCMA Dispatches YoY %: {val}")
                            return val
        except Exception as exc:
            print(f"APCMA fetch warning ({url}): {exc}")
    return None


def fetch_pbs_spi_retail_prices() -> tuple[float | None, float | None]:
    """Download latest PBS weekly SPI Excel sheet and extract Cement & Urea retail prices."""
    try:
        page = session.get(PBS_SPI_PAGE, timeout=25)
        if not page.ok:
            return None, None

        links = re.findall(r'href=["\']([^"\']*SPI[^"\']*\.xlsx?)["\']', page.text, re.IGNORECASE)
        if not links:
            return None, None

        spi_url = urljoin(PBS_SPI_PAGE, links[0])
        resp = session.get(spi_url, timeout=40)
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

        print(f"PBS SPI -> Cement MRP: {cement_price}, Urea Bag: {urea_price}")
        return cement_price, urea_price
    except Exception as exc:
        print(f"PBS SPI fetch warning: {exc}")
        return None, None


def fetch_cotlook_a_index() -> float | None:
    """Scrape Cotlook A Index (US cents/lb) with FRED global cotton fallback."""
    for url in COTLOOK_URLS:
        try:
            resp = session.get(url, timeout=25)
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

    return _fetch_fred_latest(FRED_COTTON_M_CSV)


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


def build_sectors_payload(
    easydata_fetcher=None,
    live_usd_pkr: float | None = None,
) -> dict:
    """
    Build the complete 5-sector dataset.
    `easydata_fetcher` can be passed from fetch_yields.py (`fetch_easydata_series`).
    """
    start_date = (datetime.now(timezone.utc) - timedelta(days=550)).strftime("%Y-%m-%d")
    overrides = load_sector_overrides()

    # 1. Oil & FX (E_AND_P)
    brent, arab_light = fetch_oil_benchmarks()

    usd_pkr_avg = None
    usd_pkr_eop = None
    textile_yoy = None

    if callable(easydata_fetcher):
        avg_obs = easydata_fetcher(SBP_USD_PKR_AVG_SERIES, start_date)
        if avg_obs:
            usd_pkr_avg = round(avg_obs[-1]["value"], 2)

        eop_obs = easydata_fetcher(SBP_USD_PKR_EOP_SERIES, start_date)
        if eop_obs:
            usd_pkr_eop = round(eop_obs[-1]["value"], 2)

        tex_obs = easydata_fetcher(SBP_TEXTILE_EXP_SERIES, start_date)
        if len(tex_obs) >= 13 and tex_obs[-13]["value"] > 0:
            curr = tex_obs[-1]["value"]
            prev_yr = tex_obs[-13]["value"]
            textile_yoy = round(((curr - prev_yr) / prev_yr) * 100.0, 2)

    usd_pkr_avg = usd_pkr_avg or live_usd_pkr
    usd_pkr_eop = usd_pkr_eop or live_usd_pkr

    # 2. World Bank Commodities (Cement Coal & Fertilizer DAP)
    coal_usd, dap_usd = fetch_worldbank_commodities()

    # 3. Cement Dispatches & PBS Retail Prices (Cement & Urea)
    apcma_yoy = fetch_apcma_dispatches_yoy()
    cement_mrp, urea_bag = fetch_pbs_spi_retail_prices()

    # 4. Textiles Cotlook A Index
    cotlook_a = fetch_cotlook_a_index()

    raw_sectors = {
        "E_AND_P": {
            "brent_usd_bbl": brent,
            "arab_light_usd_bbl": arab_light,
            "usd_pkr_avg": usd_pkr_avg,
            "usd_pkr_eop": usd_pkr_eop,
        },
        "CEMENT": {
            "richards_bay_coal_usd_ton": coal_usd,
            "apcma_dispatches_yoy_pct": apcma_yoy,
            "cement_bag_mrp_pkr": cement_mrp,
        },
        "FERTILIZER": {
            "urea_bag_price_pkr": urea_bag,
            "feed_gas_tariff_mmbtu_pkr": None,
            "fuel_gas_tariff_mmbtu_pkr": None,
            "dap_intl_usd_ton": dap_usd,
        },
        "REGULATED_IPP": {
            "nepra_tariff_indexation_usd_pkr": usd_pkr_eop,
            "ipp_capacity_utilization_pct": None,
        },
        "TEXTILE": {
            "cotton_cotlook_a_cents_lb": cotlook_a,
            "pbs_textile_exports_yoy_pct": textile_yoy,
        },
    }

    # Merge priority: sector_overrides.json -> live scraped value -> SECTOR_DEFAULTS
    final_sectors = {}
    for sector_name, defaults in SECTOR_DEFAULTS.items():
        sector_ov = overrides.get(sector_name, {}) if isinstance(overrides.get(sector_name), dict) else {}
        sector_live = raw_sectors.get(sector_name, {})
        final_sectors[sector_name] = {}
        for field, default_val in defaults.items():
            if field in sector_ov and sector_ov[field] is not None:
                final_sectors[sector_name][field] = sector_ov[field]
            elif sector_live.get(field) is not None:
                final_sectors[sector_name][field] = sector_live[field]
            else:
                final_sectors[sector_name][field] = default_val

    return final_sectors


if __name__ == "__main__":
    data = build_sectors_payload()
    print(json.dumps(data, indent=2))

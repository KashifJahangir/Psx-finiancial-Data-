import io
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urljoin
import pandas as pd
import requests

API_KEY = os.environ.get("SBP_API_KEY", "").strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://easydata.sbp.org.pk/",
}

TBILL_EASYDATA_SERIES = {
    "TBILL_3M_CUTOFF": "TS_GP_BAM_SIRTBIL_AH.TB0010",
    "TBILL_3M_WA": "TS_GP_BAM_SIRTBIL_AH.TB0040",
    "TBILL_6M_CUTOFF": "TS_GP_BAM_SIRTBIL_AH.TB0020",
    "TBILL_6M_WA": "TS_GP_BAM_SIRTBIL_AH.TB0050",
    "TBILL_12M_CUTOFF": "TS_GP_BAM_SIRTBIL_AH.TB0030",
    "TBILL_12M_WA": "TS_GP_BAM_SIRTBIL_AH.TB0060",
}

INFLATION_EASYDATA_SERIES = {
    "CPI_NATIONAL_YOY": "TS_GP_PT_CPI_M.P00011516",
    "CPI_NATIONAL_MOM": "TS_GP_PT_CPI_M.P00021516",
    "CPI_RURAL_YOY": "TS_GP_PT_CPI_M.P00031516",
    "CPI_URBAN_YOY": "TS_GP_PT_CPI_M.P00051516",
}

TBILL_XLSX_URL = "https://www.sbp.org.pk/assets/document/tb.xlsx"
PIB_XLSX_URL = "https://www.sbp.org.pk/assets/document/Pakinvestbonds.xlsx"
MPC_POLICY_URL = "https://www.sbp.org.pk/our-operations/monetary-policy"

session = requests.Session()
session.headers.update(HEADERS)


def _find_rows(payload):
    """Locate the observation list inside any EasyData / ORDS JSON wrapper."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "data", "observations", "records", "results", "series", "dataset"):
            val = payload.get(key)
            if isinstance(val, list) and val:
                return val
            if isinstance(val, dict):
                nested = _find_rows(val)
                if nested:
                    return nested
        list_candidates = [v for v in payload.values() if isinstance(v, list) and v]
        if list_candidates:
            return max(list_candidates, key=len)
    return []


def parse_easydata_latest(payload, series_key: str):
    rows = _find_rows(payload)
    if not rows:
        if isinstance(payload, dict):
            print(f"No rows found for {series_key}. Top-level keys: {list(payload.keys())}")
        return None

    if isinstance(rows[0], dict):
        date_keys = [k for k in rows[0].keys() if "date" in k.lower() or "period" in k.lower() or "time" in k.lower()]
        val_keys = [k for k in rows[0].keys() if "val" in k.lower() or "rate" in k.lower() or "yield" in k.lower() or "obs" in k.lower()]

        valid_rows = []
        for r in rows:
            val = r.get(val_keys[0]) if val_keys else None
            if val is None and not val_keys:
                non_date = [v for k, v in r.items() if k not in date_keys and v is not None]
                val = non_date[-1] if non_date else None
            if val is not None and str(val).strip() != "":
                valid_rows.append(r)

        if not valid_rows:
            return None

        if date_keys:
            dk = date_keys[0]
            valid_rows.sort(key=lambda r: str(r.get(dk, "")))

        latest = valid_rows[-1]
        print(f"Latest {series_key}: {latest}")
        return latest

    valid_list_rows = [r for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2 and r[1] is not None]
    if valid_list_rows:
        valid_list_rows.sort(key=lambda r: str(r[0]))
        latest = {"date": valid_list_rows[-1][0], "value": valid_list_rows[-1][1]}
        print(f"Latest {series_key}: {latest}")
        return latest

    return None


def fetch_easydata_group(series_map: dict[str, str]) -> dict:
    results = {}
    for label, series_key in series_map.items():
        url = f"https://easydata.sbp.org.pk/api/v1/series/{series_key}/data"
        params = {"format": "json"}
        if API_KEY:
            params["api_key"] = API_KEY

        resp = session.get(url, params=params, timeout=30)
        if resp.status_code == 403 and API_KEY:
            resp = session.get(url, params={"format": "json"}, timeout=30)

        if not resp.ok:
            print(f"EasyData HTTP {resp.status_code} for {series_key}")
            continue

        parsed = parse_easydata_latest(resp.json(), series_key)
        if parsed is not None:
            results[label] = parsed

    return results


def extract_from_xlsx(url: str, target_tenors: dict[str, list[str]]) -> dict:
    resp = session.get(url, timeout=45)
    resp.raise_for_status()
    sheets = pd.read_excel(io.BytesIO(resp.content), sheet_name=None, header=None)
    results = {}

    for sheet_name, sheet_df in sheets.items():
        for _, row in sheet_df.iloc[::-1].iterrows():
            cells = [str(c).strip() for c in row.tolist() if pd.notna(c)]
            if not cells:
                continue

            row_text = f"{sheet_name} " + " ".join(cells)
            if "REJECTED" in row_text.upper():
                continue

            for key, patterns in target_tenors.items():
                if key in results:
                    continue
                if any(re.search(pat, row_text, re.IGNORECASE) for pat in patterns):
                    nums = []
                    for c in cells:
                        try:
                            val = float(c.replace("%", ""))
                            if 0.01 <= val <= 0.40:
                                nums.append(round(val * 100, 4))
                            elif 1.0 <= val <= 35.0:
                                nums.append(round(val, 4))
                        except ValueError:
                            continue
                    if nums:
                        results[key] = nums[-1]

            if len(results) == len(target_tenors):
                return results
    return results


def fetch_mpc_policy_data() -> dict:
    """Scrape SBP Policy Rate, Ceiling, Floor, and latest MPS link from SBP Monetary Policy page."""
    try:
        resp = session.get(MPC_POLICY_URL, timeout=30)
        resp.raise_for_status()
        html = resp.text

        # Strip tags and normalize whitespace for clean pattern matching
        plain_text = re.sub(r"<[^>]+>", " ", html)
        plain_text = re.sub(r"\s+", " ", plain_text)

        policy_match = re.search(
            r"SBP\s+Policy\s+Rate\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*%",
            plain_text,
            re.IGNORECASE,
        )
        ceiling_match = re.search(
            r"Reverse\s+Repo\s*\(?\s*Ceiling\s*Rate\s*\)?\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*%",
            plain_text,
            re.IGNORECASE,
        )
        floor_match = re.search(
            r"Overnight\s+Repo(?:\s+Rate)?\s*\(?\s*Floor\s*Rate\s*\)?\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*%",
            plain_text,
            re.IGNORECASE,
        )

        # Grab the latest Monetary Policy Statement PDF link if listed on the page
        mps_match = re.search(
            r'href=["\']([^"\']*MPS[^"\']*\.pdf)["\']',
            html,
            re.IGNORECASE,
        )

        data = {
            "policy_rate": float(policy_match.group(1)) if policy_match else None,
            "ceiling_rate": float(ceiling_match.group(1)) if ceiling_match else None,
            "floor_rate": float(floor_match.group(1)) if floor_match else None,
            "latest_mps_pdf": urljoin(MPC_POLICY_URL, mps_match.group(1)) if mps_match else None,
        }
        print("MPC Policy Data:", data)
        return data
    except Exception as exc:
        print(f"Failed to fetch MPC policy data: {exc}")
        return {}


def main():
    # 1. T-Bills (EasyData API with InvestPak Excel fallback)
    tbills_api = fetch_easydata_group(TBILL_EASYDATA_SERIES)
    if not tbills_api:
        tbills_data = extract_from_xlsx(
            TBILL_XLSX_URL,
            {
                "3M": [r"\b3\s*-?\s*Month", r"\b3M\b"],
                "6M": [r"\b6\s*-?\s*Month", r"\b6M\b"],
                "12M": [r"\b12\s*-?\s*Month", r"\b12M\b"],
            },
        )
        tbill_source = "SBP InvestPak Excel"
    else:
        tbills_data = tbills_api
        tbill_source = "SBP EasyData API"

    # 2. PIB Cut-Off Yields (SBP InvestPak Excel)
    pibs_data = extract_from_xlsx(
        PIB_XLSX_URL,
        {
            "3Y": [r"\b3\s*-?\s*Year", r"\b3Y\b"],
            "5Y": [r"\b5\s*-?\s*Year", r"\b5Y\b"],
            "10Y": [r"\b10\s*-?\s*Year", r"\b10Y\b"],
        },
    )

    # 3. CPI Inflation (SBP EasyData API)
    inflation_data = fetch_easydata_group(INFLATION_EASYDATA_SERIES)

    # 4. MPC Monetary Policy Rate & Corridor (SBP Monetary Policy Portal)
    mpc_data = fetch_mpc_policy_data()

    output = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tbill_source": tbill_source,
        "tbills": tbills_data,
        "pib_source": "SBP InvestPak Excel",
        "pibs": pibs_data,
        "inflation_source": "SBP EasyData API",
        "inflation": inflation_data,
        "mpc_source": MPC_POLICY_URL,
        "mpc_monetary_policy": mpc_data,
    }

    with open("yields.json", "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)
    print("Saved yields.json:", json.dumps(output, indent=2))


if __name__ == "__main__":
    main()

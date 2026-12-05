import csv
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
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
    "Accept": "application/json, text/csv, text/html, text/plain, */*",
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

CPI_EASYDATA_SERIES = {
    "CPI_NATIONAL_YOY": "TS_GP_PT_CPI_M.P00011516",
    "CPI_NATIONAL_MOM": "TS_GP_PT_CPI_M.P00021516",
    "CPI_URBAN_YOY": "TS_GP_PT_CPI_M.P00031516",
    "CPI_URBAN_MOM": "TS_GP_PT_CPI_M.P00041516",
    "CPI_RURAL_YOY": "TS_GP_PT_CPI_M.P00051516",
    "CPI_RURAL_MOM": "TS_GP_PT_CPI_M.P00061516",
    "CORE_CPI_URBAN_YOY": "TS_GP_PT_CPI_M.P00071516",
    "CORE_CPI_RURAL_YOY": "TS_GP_PT_CPI_M.P00091516",
}

TBILL_XLSX_URL = "https://www.sbp.org.pk/assets/document/tb.xlsx"
PIB_XLSX_URL = "https://www.sbp.org.pk/assets/document/Pakinvestbonds.xlsx"
MPC_POLICY_URL = "https://www.sbp.org.pk/our-operations/monetary-policy"

session = requests.Session()
session.headers.update(HEADERS)


def _normalize_date(raw_date: str) -> str:
    text = str(raw_date).strip()
    if "T" in text:
        text = text.split("T")[0]
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def _find_rows(payload):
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


def _parse_json_observations(payload) -> list[dict]:
    rows = _find_rows(payload)
    if not rows:
        return []

    observations = []
    if isinstance(rows[0], dict):
        date_keys = [k for k in rows[0].keys() if any(w in k.lower() for w in ("date", "period", "time"))]
        val_keys = [k for k in rows[0].keys() if any(w in k.lower() for w in ("val", "rate", "yield", "obs"))]

        for r in rows:
            raw_d = r.get(date_keys[0]) if date_keys else None
            raw_v = r.get(val_keys[0]) if val_keys else None
            if raw_v is None and not val_keys:
                non_date = [v for k, v in r.items() if k not in date_keys and v is not None]
                raw_v = non_date[-1] if non_date else None
            if raw_d is None or raw_v is None:
                continue
            try:
                observations.append({
                    "date": _normalize_date(raw_d),
                    "value": round(float(str(raw_v).replace("%", "").strip()), 4),
                })
            except ValueError:
                continue

    elif isinstance(rows[0], (list, tuple)):
        for r in rows:
            if len(r) >= 2 and r[0] is not None and r[1] is not None:
                try:
                    observations.append({
                        "date": _normalize_date(r[0]),
                        "value": round(float(str(r[1]).replace("%", "").strip()), 4),
                    })
                except ValueError:
                    continue

    observations.sort(key=lambda x: x["date"])
    return observations


def _parse_csv_observations(csv_text: str) -> list[dict]:
    observations = []
    reader = csv.reader(io.StringIO(csv_text))
    for row in reader:
        if len(row) < 2:
            continue
        date_val = None
        num_val = None
        for cell in row:
            c = cell.strip()
            if not c:
                continue
            if re.match(r"^\d{4}-\d{2}-\d{2}", c) or re.match(r"^\d{2}-[A-Za-z]{3}-\d{4}$", c):
                date_val = _normalize_date(c)
            else:
                try:
                    num_val = round(float(c.replace("%", "")), 4)
                except ValueError:
                    continue
        if date_val and num_val is not None:
            observations.append({"date": date_val, "value": num_val})

    observations.sort(key=lambda x: x["date"])
    return observations


def fetch_easydata_series(series_key: str, start_date: str) -> list[dict]:
    url = f"https://easydata.sbp.org.pk/api/v1/series/{series_key}/data"

    # 1. Try JSON with recent start_date so pagination never hides newest rows
    params = {"format": "json", "start_date": start_date}
    if API_KEY:
        params["api_key"] = API_KEY

    resp = session.get(url, params=params, timeout=30)
    if resp.status_code == 403 and API_KEY:
        resp = session.get(url, params={"format": "json", "start_date": start_date}, timeout=30)

    if resp.ok:
        try:
            payload = resp.json()
            obs = _parse_json_observations(payload)
            has_more = isinstance(payload, dict) and payload.get("hasMore") is True
            if obs and not has_more:
                return obs
        except ValueError:
            pass

    # 2. CSV fallback (returns full unpaginated series cleanly)
    csv_params = {"format": "csv", "start_date": start_date}
    if API_KEY:
        csv_params["api_key"] = API_KEY
    csv_resp = session.get(url, params=csv_params, timeout=30)
    if csv_resp.ok:
        return _parse_csv_observations(csv_resp.text)

    print(f"EasyData failed for {series_key}: HTTP {resp.status_code}")
    return []


def fetch_easydata_group(series_map: dict[str, str], start_date: str) -> dict[str, list[dict]]:
    grouped = {}
    for label, series_key in series_map.items():
        obs = fetch_easydata_series(series_key, start_date)
        if obs:
            print(f"Latest {label} ({series_key}): {obs[-1]}")
            grouped[label] = obs
    return grouped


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
    try:
        resp = session.get(MPC_POLICY_URL, timeout=30)
        resp.raise_for_status()
        html = resp.text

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
    start_date = (datetime.now(timezone.utc) - timedelta(days=550)).strftime("%Y-%m-%d")

    # 1. T-Bills (EasyData API with InvestPak Excel fallback)
    tbills_series = fetch_easydata_group(TBILL_EASYDATA_SERIES, start_date)
    if tbills_series:
        tbills_data = {k: v[-1] for k, v in tbills_series.items()}
        tbill_source = "SBP EasyData API"
    else:
        tbills_data = extract_from_xlsx(
            TBILL_XLSX_URL,
            {
                "3M": [r"\b3\s*-?\s*Month", r"\b3M\b"],
                "6M": [r"\b6\s*-?\s*Month", r"\b6M\b"],
                "12M": [r"\b12\s*-?\s*Month", r"\b12M\b"],
            },
        )
        tbill_source = "SBP InvestPak Excel"

    # 2. PIB Cut-Off Yields (SBP InvestPak Excel)
    pibs_data = extract_from_xlsx(
        PIB_XLSX_URL,
        {
            "3Y": [r"\b3\s*-?\s*Year", r"\b3Y\b"],
            "5Y": [r"\b5\s*-?\s*Year", r"\b5Y\b"],
            "10Y": [r"\b10\s*-?\s*Year", r"\b10Y\b"],
        },
    )

    # 3. CPI Inflation (Latest readings + 12-month history)
    cpi_series = fetch_easydata_group(CPI_EASYDATA_SERIES, start_date)
    cpi_output = {
        "latest": {k: v[-1] for k, v in cpi_series.items()},
        "national_yoy_history_12m": cpi_series.get("CPI_NATIONAL_YOY", [])[-12:],
    }

    # 4. MPC Monetary Policy Rate & Corridor
    mpc_data = fetch_mpc_policy_data()

    output = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tbill_source": tbill_source,
        "tbills": tbills_data,
        "pib_source": "SBP InvestPak Excel",
        "pibs": pibs_data,
        "cpi_source": "SBP EasyData API",
        "cpi": cpi_output,
        "mpc_source": MPC_POLICY_URL,
        "mpc_monetary_policy": mpc_data,
    }

    with open("yields.json", "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)
    print("Saved yields.json:", json.dumps(output, indent=2))


if __name__ == "__main__":
    main()

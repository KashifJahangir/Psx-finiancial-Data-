import io
import json
import os
import re
from datetime import datetime, timezone
import pandas as pd
import requests

API_KEY = os.environ.get("SBP_API_KEY", "").strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://easydata.sbp.org.pk/",
}

EASYDATA_SERIES = {
    "TBILL_3M_CUTOFF": "TS_GP_BAM_SIRTBIL_AH.TB0010",
    "TBILL_3M_WA": "TS_GP_BAM_SIRTBIL_AH.TB0040",
    "TBILL_6M_CUTOFF": "TS_GP_BAM_SIRTBIL_AH.TB0020",
    "TBILL_6M_WA": "TS_GP_BAM_SIRTBIL_AH.TB0050",
    "TBILL_12M_CUTOFF": "TS_GP_BAM_SIRTBIL_AH.TB0030",
    "TBILL_12M_WA": "TS_GP_BAM_SIRTBIL_AH.TB0060",
}

TBILL_XLSX_URL = "https://www.sbp.org.pk/assets/document/tb.xlsx"
PIB_XLSX_URL = "https://www.sbp.org.pk/assets/document/Pakinvestbonds.xlsx"

session = requests.Session()
session.headers.update(HEADERS)


def parse_easydata_latest(payload):
    if isinstance(payload, list) and payload:
        return payload[-1]
    if isinstance(payload, dict):
        rows = payload.get("data") or payload.get("observations") or []
        if rows:
            return rows[-1]
    return None


def fetch_from_easydata() -> dict | None:
    results = {}
    for label, series_key in EASYDATA_SERIES.items():
        url = f"https://easydata.sbp.org.pk/api/v1/series/{series_key}/data"
        params = {"format": "json"}
        if API_KEY:
            params["api_key"] = API_KEY

        resp = session.get(url, params=params, timeout=30)
        if resp.status_code == 403 and API_KEY:
            # Retry without key in case key expired
            resp = session.get(url, params={"format": "json"}, timeout=30)

        if not resp.ok:
            print(f"EasyData returned HTTP {resp.status_code} for {series_key}; switching to SBP Excel fallback.")
            return None

        results[label] = parse_easydata_latest(resp.json())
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
                            if 1.0 <= val <= 35.0:
                                nums.append(round(val, 4))
                        except ValueError:
                            continue
                    if nums:
                        results[key] = nums[-1]

            if len(results) == len(target_tenors):
                return results
    return results


def main():
    easydata_yields = fetch_from_easydata()

    if easydata_yields:
        output = {
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": "SBP EasyData API",
            "yields": easydata_yields,
        }
    else:
        tbills = extract_from_xlsx(
            TBILL_XLSX_URL,
            {
                "3M": [r"\b3\s*-?\s*Month", r"\b3M\b"],
                "6M": [r"\b6\s*-?\s*Month", r"\b6M\b"],
                "12M": [r"\b12\s*-?\s*Month", r"\b12M\b"],
            },
        )
        pibs = extract_from_xlsx(
            PIB_XLSX_URL,
            {
                "3Y": [r"\b3\s*-?\s*Year", r"\b3Y\b"],
                "5Y": [r"\b5\s*-?\s*Year", r"\b5Y\b"],
                "10Y": [r"\b10\s*-?\s*Year", r"\b10Y\b"],
            },
        )
        output = {
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": "SBP InvestPak Excel Fallback",
            "tbills": tbills,
            "pibs": pibs,
        }

    with open("yields.json", "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)
    print("Saved yields.json:", json.dumps(output, indent=2))


if __name__ == "__main__":
    main()

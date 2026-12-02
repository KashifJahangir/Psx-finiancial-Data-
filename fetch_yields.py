import json
import os
from datetime import datetime, timezone
import requests

API_KEY = os.environ.get("SBP_API_KEY", "").strip()

SERIES = {
    "TBILL_3M_CUTOFF": "TS_GP_BAM_SIRTBIL_AH.TB0010",
    "TBILL_3M_WA": "TS_GP_BAM_SIRTBIL_AH.TB0040",
    # Add your 6M, 12M, and 3Y/5Y/10Y PIB series keys here
}


def parse_latest(payload):
    if isinstance(payload, list) and payload:
        return payload[-1]
    if isinstance(payload, dict):
        rows = payload.get("data") or payload.get("observations") or []
        if rows:
            return rows[-1]
    return None


def fetch_latest_point(series_key: str):
    url = f"https://easydata.sbp.org.pk/api/v1/series/{series_key}/data"
    base_params = {"format": "json"}

    # Try authenticated request first
    if API_KEY:
        resp = requests.get(
            url, params={**base_params, "api_key": API_KEY}, timeout=30
        )
        if resp.ok:
            return parse_latest(resp.json())

    # Automatic fallback if the 4-month key expires
    resp = requests.get(url, params=base_params, timeout=30)
    resp.raise_for_status()
    return parse_latest(resp.json())


def main():
    output = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "yields": {},
    }
    for label, key in SERIES.items():
        output["yields"][label] = fetch_latest_point(key)

    with open("yields.json", "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)


if __name__ == "__main__":
    main()

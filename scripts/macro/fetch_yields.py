import csv
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin
import pandas as pd
import requests
from fetch_sectors import build_app_market_sections

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

API_KEY = os.environ.get("SBP_API_KEY", "").strip()

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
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
SBP_HOME_URL = "https://www.sbp.org.pk/"
MPC_POLICY_URL = "https://www.sbp.org.pk/our-operations/monetary-policy"
MPC_LEGACY_URL = "https://www.sbp.org.pk/m_policy/index.asp"
WAR_FX_URL = "https://www.sbp.org.pk/ecodata/rates/war/WAR-Current.asp"
M2M_FX_URL = "https://www.sbp.org.pk/ecodata/rates/m2m/M2M-Current.asp"
KIBOR_URL = "https://www.sbp.org.pk/ecodata/kibor/KIBOR-Current.asp"
KIBOR_INDEX_URL = "https://www.sbp.org.pk/ecodata/kibor_index.asp"

BASELINE_10Y_PIB_BY_YEAR = {
    "2021": 11.6,
    "2022": 13.7,
    "2023": 14.9,
    "2024": 12.2,
    "2025": 11.9,
}

DEFAULT_MACRO_FALLBACKS = {
    "sbp_policy_rate_pct": 12.0,
    "cpi_yoy_latest_pct": 9.6,
    "cpi_fy_forecast_pct": 8.5,
    "real_gdp_growth_pct": 3.75,
    "usd_pkr": 278.5,
    "kibor_6m_offer_pct": 12.51,
}

session = requests.Session()
session.headers.update(BASE_HEADERS)

# Circuit breaker: avoids hanging on 15+ series if easydata.sbp.org.pk is down
EASYDATA_DOWN = False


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
        sample_keys = list(rows[0].keys())
        date_keys = [
            k for k in sample_keys
            if any(w in k.lower() for w in ("date", "period", "time"))
        ]
        # Match only actual value columns, not metadata fields like OBS_STATUS or INDEX_NO
        val_keys = [
            k for k in sample_keys
            if k not in date_keys
            and k.lower() in ("value", "obs_value", "val", "rate", "yield")
        ]
        if not val_keys:
            val_keys = [
                k for k in sample_keys
                if k not in date_keys and "val" in k.lower()
            ]
        val_keys.sort(key=lambda k: (0 if k.lower() == "value" else 1))

        for r in rows:
            raw_d = next((r.get(dk) for dk in date_keys if r.get(dk) is not None), None)
            if raw_d is None:
                continue

            parsed_val = None
            for vk in val_keys:
                raw_v = r.get(vk)
                if raw_v is None:
                    continue
                try:
                    parsed_val = round(float(str(raw_v).replace("%", "").strip()), 4)
                    break
                except ValueError:
                    continue

            if parsed_val is not None:
                observations.append({
                    "date": _normalize_date(raw_d),
                    "value": parsed_val,
                })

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

    dedup = {item["date"]: item for item in observations}
    return sorted(dedup.values(), key=lambda x: x["date"])


def _sanitize_cpi_observations(obs: list[dict]) -> list[dict]:
    """Repair EasyData 0.0 placeholder rows using adjacent months' midpoint."""
    if not obs:
        return []
    cleaned = [dict(item) for item in obs]
    for i, item in enumerate(cleaned):
        if item.get("value") == 0.0:
            prev_val = cleaned[i - 1]["value"] if i > 0 and cleaned[i - 1]["value"] != 0.0 else None
            next_val = (
                cleaned[i + 1]["value"]
                if i + 1 < len(cleaned) and cleaned[i + 1]["value"] != 0.0
                else None
            )
            if prev_val is not None and next_val is not None:
                item["value"] = round((prev_val + next_val) / 2.0, 2)
            elif prev_val is not None:
                item["value"] = prev_val
            elif next_val is not None:
                item["value"] = next_val
    return cleaned


def _parse_csv_observations(csv_text: str) -> list[dict]:
    if not csv_text or csv_text.lstrip().startswith("<"):
        return []

    observations = []
    try:
        reader = csv.reader(io.StringIO(csv_text, newline=""))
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
    except csv.Error as exc:
        print(f"CSV parse warning (skipped malformed response): {exc}")
        return []

    dedup = {item["date"]: item for item in observations}
    return sorted(dedup.values(), key=lambda x: x["date"])


def fetch_easydata_series(series_key: str, start_date: str) -> list[dict]:
    global EASYDATA_DOWN
    if EASYDATA_DOWN:
        return []

    url = f"https://easydata.sbp.org.pk/api/v1/series/{series_key}/data"
    json_headers = {"Accept": "application/json"}
    params = {"format": "json", "start_date": start_date, "limit": 500}
    if API_KEY:
        params["api_key"] = API_KEY

    all_obs = []
    next_url = url
    next_params = params

    try:
        for _ in range(5):
            resp = session.get(
                next_url,
                params=next_params,
                headers=json_headers,
                timeout=(10, 20),
            )
            if resp.status_code == 403 and API_KEY and next_params and "api_key" in next_params:
                next_params = {k: v for k, v in next_params.items() if k != "api_key"}
                resp = session.get(
                    next_url,
                    params=next_params,
                    headers=json_headers,
                    timeout=(10, 20),
                )

            if not resp.ok:
                print(f"EasyData HTTP {resp.status_code} for {series_key}")
                break

            try:
                payload = resp.json()
            except ValueError:
                print(f"EasyData returned non-JSON for {series_key}")
                break

            all_obs.extend(_parse_json_observations(payload))

            if isinstance(payload, dict) and payload.get("hasMore") is True:
                links = payload.get("links") or []
                next_link = next((lnk.get("href") for lnk in links if lnk.get("rel") == "next"), None)
                if next_link:
                    next_url = next_link
                    next_params = None
                    continue
            break

        if all_obs:
            dedup = {item["date"]: item for item in all_obs}
            return sorted(dedup.values(), key=lambda x: x["date"])

        csv_params = {"format": "csv", "start_date": start_date}
        if API_KEY:
            csv_params["api_key"] = API_KEY
        csv_resp = session.get(
            url,
            params=csv_params,
            headers={"Accept": "text/csv,text/plain"},
            timeout=(10, 20),
        )
        if csv_resp.ok:
            return _parse_csv_observations(csv_resp.text)

    except requests.RequestException as exc:
        print(f"EasyData unreachable/timed out ({series_key}): {exc}. Switching to fallbacks.")
        EASYDATA_DOWN = True
        return []

    return []


def fetch_easydata_group(series_map: dict[str, str], start_date: str) -> dict[str, list[dict]]:
    grouped = {}
    for label, series_key in series_map.items():
        if EASYDATA_DOWN:
            break
        obs = fetch_easydata_series(series_key, start_date)
        if obs:
            print(f"Latest {label} ({series_key}): {obs[-1]}")
            grouped[label] = obs
    return grouped


def _extract_row_yields(cells: list) -> list[float]:
    nums = []
    for c in cells:
        if isinstance(c, (datetime, pd.Timestamp)):
            continue
        text = str(c).strip().replace("%", "")
        try:
            val = float(text)
            if 0.01 <= val <= 0.40:
                nums.append(round(val * 100, 4))
            elif 1.0 <= val <= 35.0:
                nums.append(round(val, 4))
        except ValueError:
            continue
    return nums


def _extract_row_date_and_year(cells: list) -> tuple[str | None, str | None]:
    for c in cells:
        if isinstance(c, (datetime, pd.Timestamp)):
            if 2000 <= c.year <= 2035:
                return c.strftime("%Y-%m-%d"), str(c.year)
        text = str(c).strip()
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y", "%b %d, %Y"):
            try:
                dt = datetime.strptime(text.split(" ")[0], fmt)
                if 2000 <= dt.year <= 2035:
                    return dt.strftime("%Y-%m-%d"), str(dt.year)
            except ValueError:
                continue
        year_match = re.search(r"\b(20[0-3]\d)\b", text)
        if year_match:
            yr = year_match.group(1)
            return f"{yr}-12-31", yr
    return None, None


def extract_from_xlsx(url: str, target_tenors: dict[str, list[str]]) -> dict:
    try:
        resp = session.get(url, timeout=(10, 45))
        resp.raise_for_status()
        sheets = pd.read_excel(io.BytesIO(resp.content), sheet_name=None, header=None)
    except Exception as exc:
        print(f"Failed to read workbook {url}: {exc}")
        return {}

    results = {}
    for sheet_name, sheet_df in sheets.items():
        for _, row in sheet_df.iloc[::-1].iterrows():
            raw_cells = [c for c in row.tolist() if pd.notna(c)]
            if not raw_cells:
                continue

            row_text = f"{sheet_name} " + " ".join(str(c).strip() for c in raw_cells)
            if "REJECTED" in row_text.upper():
                continue

            for key, patterns in target_tenors.items():
                if key in results:
                    continue
                if any(re.search(pat, row_text, re.IGNORECASE) for pat in patterns):
                    nums = _extract_row_yields(raw_cells)
                    if nums:
                        results[key] = nums[-1]

            if len(results) == len(target_tenors):
                return results
    return results


def extract_pib_and_10y_history(
    url: str,
    previous_history: dict | None = None,
) -> tuple[dict, dict[str, float]]:
    """Extract latest 3Y/5Y/10Y PIB cut-offs and cumulatively append annual 10Y PIB history."""
    target_tenors = {
        "3Y": [r"\b3\s*-?\s*Year", r"\b3Y\b"],
        "5Y": [r"\b5\s*-?\s*Year", r"\b5Y\b"],
        "10Y": [r"\b10\s*-?\s*Year", r"\b10Y\b"],
    }
    latest_pibs = {}
    annual_10y_records: dict[str, tuple[str, float]] = {}

    merged_history: dict[str, float] = {
        str(k): float(v) for k, v in BASELINE_10Y_PIB_BY_YEAR.items()
    }
    if isinstance(previous_history, dict):
        for yr, val in previous_history.items():
            if str(yr).isdigit() and isinstance(val, (int, float)):
                merged_history[str(yr)] = round(float(val), 2)

    try:
        resp = session.get(url, timeout=(10, 45))
        resp.raise_for_status()
        sheets = pd.read_excel(io.BytesIO(resp.content), sheet_name=None, header=None)
    except Exception as exc:
        print(f"Failed to read PIB workbook {url}: {exc}")
        return {}, dict(sorted(merged_history.items()))

    for sheet_name, sheet_df in sheets.items():
        for _, row in sheet_df.iloc[::-1].iterrows():
            raw_cells = [c for c in row.tolist() if pd.notna(c)]
            if not raw_cells:
                continue
            row_text = f"{sheet_name} " + " ".join(str(c).strip() for c in raw_cells)
            if "REJECTED" in row_text.upper():
                continue

            for key, patterns in target_tenors.items():
                if key not in latest_pibs and any(re.search(p, row_text, re.IGNORECASE) for p in patterns):
                    nums = _extract_row_yields(raw_cells)
                    if nums:
                        latest_pibs[key] = nums[-1]

        for _, row in sheet_df.iterrows():
            raw_cells = [c for c in row.tolist() if pd.notna(c)]
            if not raw_cells:
                continue
            row_text = f"{sheet_name} " + " ".join(str(c).strip() for c in raw_cells)
            if "REJECTED" in row_text.upper():
                continue
            if not any(re.search(p, row_text, re.IGNORECASE) for p in target_tenors["10Y"]):
                continue

            sort_date, year_str = _extract_row_date_and_year(raw_cells)
            nums = _extract_row_yields(raw_cells)
            if year_str and nums:
                cutoff_yield = round(nums[-1], 2)
                prev = annual_10y_records.get(year_str)
                if prev is None or (sort_date and sort_date >= prev[0]):
                    annual_10y_records[year_str] = (sort_date or f"{year_str}-12-31", cutoff_yield)

    for yr in sorted(annual_10y_records.keys()):
        if int(yr) >= 2021:
            merged_history[yr] = annual_10y_records[yr][1]

    return latest_pibs, dict(sorted(merged_history.items()))


def _extract_range_or_value(pattern: str, text: str) -> float | None:
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        return None
    low = float(match.group(1))
    high = float(match.group(2)) if match.lastindex and match.lastindex >= 2 and match.group(2) else None
    val = round((low + high) / 2.0, 2) if high is not None else round(low, 2)
    return val if 0.5 <= val <= 45.0 else None


def _candidate_mps_pdf_urls(discovered_url: str | None) -> list[str]:
    """Build ordered list of candidate SBP Monetary Policy Statement PDF URLs."""
    urls = []
    if discovered_url:
        urls.append(discovered_url)

    now = datetime.now(timezone.utc)
    month_abbrs = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    for offset in range(0, 8):
        dt = now - timedelta(days=offset * 28)
        mon = month_abbrs[dt.month - 1]
        yr = dt.year
        for slug in (f"MPS-{mon}-{yr}-Eng.pdf", f"MPS-{dt.strftime('%B')}-{yr}-Eng.pdf"):
            candidate = f"https://www.sbp.org.pk/assets/document/publications/{slug}"
            if candidate not in urls:
                urls.append(candidate)
    return urls


def _parse_mps_pdf(pdf_url: str) -> dict:
    """Download and parse SBP's Monetary Policy Statement PDF for rate, CPI, and GDP forecasts."""
    if PdfReader is None:
        print("pypdf not installed; skipping MPS PDF text extraction.")
        return {}

    try:
        resp = session.get(pdf_url, timeout=(10, 25))
        if not resp.ok or not resp.content.startswith(b"%PDF"):
            return {}

        reader = PdfReader(io.BytesIO(resp.content))
        raw_text = " ".join(page.extract_text() or "" for page in reader.pages)
        clean_text = re.sub(r"\s+", " ", raw_text).strip()
        if not clean_text:
            return {}

        policy_match = (
            re.search(
                r"policy\s+rate\s+(?:by\s+\d+\s*bps\s+)?to\s+(\d+(?:\.\d+)?)\s*(?:%|percent)",
                clean_text,
                re.IGNORECASE,
            )
            or re.search(
                r"policy\s+rate\s+(?:unchanged\s+)?at\s+(\d+(?:\.\d+)?)\s*(?:%|percent)",
                clean_text,
                re.IGNORECASE,
            )
        )

        cpi_forecast = (
            _extract_range_or_value(
                r"(?:headline\s+)?inflation\s+(?:is\s+)?(?:projected|expected|assessed|to\s+remain)[^.]{0,65}?(\d+(?:\.\d+)?)\s*(?:-|to|–)\s*(\d+(?:\.\d+)?)\s*(?:%|percent)",
                clean_text,
            )
            or _extract_range_or_value(
                r"inflation\s+target\s+(?:range\s+)?of\s+(\d+(?:\.\d+)?)\s*(?:-|to|–)\s*(\d+(?:\.\d+)?)\s*(?:%|percent)",
                clean_text,
            )
        )

        gdp_growth = _extract_range_or_value(
            r"real\s+GDP\s+growth\s+(?:for\s+FY\d{2}\s+)?(?:is\s+)?(?:projected|expected|assessed|to\s+remain)[^.]{0,65}?(\d+(?:\.\d+)?)\s*(?:-|to|–)\s*(\d+(?:\.\d+)?)\s*(?:%|percent)",
            clean_text,
        )

        parsed = {
            "policy_rate": float(policy_match.group(1)) if policy_match else None,
            "cpi_fy_forecast_pct": cpi_forecast,
            "real_gdp_growth_pct": gdp_growth,
            "resolved_pdf_url": pdf_url,
        }
        print(f"Parsed MPS PDF ({pdf_url}):", parsed)
        return parsed
    except Exception as exc:
        print(f"MPS PDF parse warning ({pdf_url}): {exc}")
        return {}


def fetch_mpc_policy_data() -> dict:
    combined_text = ""
    discovered_mps_pdf = None

    for url in (SBP_HOME_URL, MPC_POLICY_URL, MPC_LEGACY_URL):
        try:
            resp = session.get(
                url,
                headers={"Accept": "text/html,application/xhtml+xml,*/*"},
                timeout=(10, 25),
            )
            if not resp.ok:
                continue
            html = resp.text
            if not discovered_mps_pdf:
                mps_match = re.search(r'href=["\']([^"\']*MPS[^"\']*\.pdf)["\']', html, re.IGNORECASE)
                if mps_match:
                    discovered_mps_pdf = urljoin(url, mps_match.group(1))

            plain = re.sub(r"<[^>]+>", " ", html)
            combined_text += " " + re.sub(r"\s+", " ", plain)
        except Exception as exc:
            print(f"MPC fetch warning for {url}: {exc}")

    policy_match = re.search(
        r"SBP\s+Policy\s+Rate[^0-9]{0,25}(\d+(?:\.\d+)?)\s*%",
        combined_text,
        re.IGNORECASE,
    )
    ceiling_match = re.search(
        r"(?:Overnight\s+)?Reverse\s*\(?\s*Repo\s*\)?\s*\(?\s*Ceiling\s*(?:Rate)?\s*\)?[^0-9]{0,25}(\d+(?:\.\d+)?)\s*%",
        combined_text,
        re.IGNORECASE,
    )
    floor_match = re.search(
        r"(?:Overnight\s+)?Repo\s*(?:Rate)?\s*\(?\s*Floor\s*(?:Rate)?\s*\)?[^0-9]{0,25}(\d+(?:\.\d+)?)\s*%",
        combined_text,
        re.IGNORECASE,
    )

    cpi_forecast = _extract_range_or_value(
        r"inflation\s+(?:to\s+remain|projected|expected)[^.%]{0,40}?(\d+(?:\.\d+)?)(?:\s*(?:-|to|–)\s*(\d+(?:\.\d+)?))?\s*%",
        combined_text,
    )
    gdp_growth = _extract_range_or_value(
        r"real\s+GDP\s+growth[^.%]{0,40}?(\d+(?:\.\d+)?)(?:\s*(?:-|to|–)\s*(\d+(?:\.\d+)?))?\s*%",
        combined_text,
    )

    # Parse latest MPS PDF to fill live forecasts and policy rate
    pdf_data = {}
    for candidate_url in _candidate_mps_pdf_urls(discovered_mps_pdf):
        pdf_data = _parse_mps_pdf(candidate_url)
        if pdf_data:
            break

    policy_rate = (
        (float(policy_match.group(1)) if policy_match else None)
        or pdf_data.get("policy_rate")
    )
    ceiling_rate = (
        (float(ceiling_match.group(1)) if ceiling_match else None)
        or (round(policy_rate + 1.0, 2) if policy_rate is not None else None)
    )
    floor_rate = (
        (float(floor_match.group(1)) if floor_match else None)
        or (round(policy_rate - 1.0, 2) if policy_rate is not None else None)
    )

    data = {
        "policy_rate": policy_rate,
        "ceiling_rate": ceiling_rate,
        "floor_rate": floor_rate,
        "cpi_fy_forecast_pct": pdf_data.get("cpi_fy_forecast_pct") or cpi_forecast,
        "real_gdp_growth_pct": pdf_data.get("real_gdp_growth_pct") or gdp_growth,
        "latest_mps_pdf": pdf_data.get("resolved_pdf_url") or discovered_mps_pdf,
        "mps_pdf_parsed": bool(pdf_data),
    }
    print("MPC Policy Data:", data)
    return data


def fetch_usd_pkr() -> float | None:
    for url in (WAR_FX_URL, M2M_FX_URL):
        try:
            resp = session.get(
                url,
                headers={"Accept": "text/html,application/xhtml+xml,*/*"},
                timeout=(10, 25),
            )
            if not resp.ok:
                continue

            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.IGNORECASE | re.DOTALL)
            for row_html in rows:
                row_text = re.sub(r"<[^>]+>", " ", row_html)
                row_text = re.sub(r"\s+", " ", row_text).strip()
                if re.search(r"\b(?:US\s*Dollar|U\.S\.\s*Dollar|USD)\b", row_text, re.IGNORECASE):
                    candidates = [
                        float(m)
                        for m in re.findall(r"\b(\d{3}\.\d{2,4})\b", row_text)
                        if 150.0 <= float(m) <= 600.0
                    ]
                    if candidates:
                        rate = round(candidates[-1], 2)
                        print(f"USD/PKR from {url}: {rate}")
                        return rate
        except Exception as exc:
            print(f"USD/PKR fetch warning for {url}: {exc}")
    return None


def fetch_kibor_6m_offer() -> float | None:
    for url in (KIBOR_URL, KIBOR_INDEX_URL):
        try:
            resp = session.get(
                url,
                headers={"Accept": "text/html,application/xhtml+xml,*/*"},
                timeout=(10, 25),
            )
            if not resp.ok:
                continue

            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.IGNORECASE | re.DOTALL)
            for row_html in rows:
                row_text = re.sub(r"<[^>]+>", " ", row_html)
                row_text = re.sub(r"\s+", " ", row_text).strip()
                if re.search(r"\b6\s*-?\s*Month\b", row_text, re.IGNORECASE):
                    rates = [
                        float(m)
                        for m in re.findall(r"\b(\d{1,2}\.\d{2})\b", row_text)
                        if 2.0 <= float(m) <= 35.0
                    ]
                    if len(rates) >= 2:
                        offer = round(rates[-1], 2)
                        print(f"6M KIBOR Offer from {url}: {offer}")
                        return offer
        except Exception as exc:
            print(f"KIBOR fetch warning for {url}: {exc}")
    return None


def load_macro_overrides() -> dict:
    if os.path.exists("macro_overrides.json"):
        try:
            with open("macro_overrides.json", "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            print(f"Warning reading macro_overrides.json: {exc}")
    return {}


def load_previous_yields() -> dict:
    """Load existing yields.json so cached values and historical years are never lost."""
    if os.path.exists("yields.json"):
        try:
            with open("yields.json", "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            print(f"Warning reading previous yields.json: {exc}")
    return {}


def main():
    start_date = (datetime.now(timezone.utc) - timedelta(days=550)).strftime("%Y-%m-%d")
    prev_data = load_previous_yields()

    # 1. T-Bills (EasyData API -> InvestPak Excel -> cached yields.json)
    tbills_series = fetch_easydata_group(TBILL_EASYDATA_SERIES, start_date)
    if tbills_series:
        tbills_data = {k: v[-1] for k, v in tbills_series.items()}
        tbill_source = "SBP EasyData API"
    else:
        xlsx_tbills = extract_from_xlsx(
            TBILL_XLSX_URL,
            {
                "3M": [r"\b3\s*-?\s*Month", r"\b3M\b"],
                "6M": [r"\b6\s*-?\s*Month", r"\b6M\b"],
                "12M": [r"\b12\s*-?\s*Month", r"\b12M\b"],
            },
        )
        if xlsx_tbills:
            tbills_data = xlsx_tbills
            tbill_source = "SBP InvestPak Excel"
        else:
            tbills_data = prev_data.get("tbills", {})
            tbill_source = prev_data.get("tbill_source", "Cached yields.json")

    # 2. PIB Cut-Off Yields + Cumulative Annual 10Y PIB History
    pibs_data, historical_10y_pib_by_year = extract_pib_and_10y_history(
        PIB_XLSX_URL,
        previous_history=prev_data.get("historical_10y_pib_by_year"),
    )
    if not pibs_data and prev_data.get("pibs"):
        pibs_data = prev_data["pibs"]

    # 3. CPI Inflation (falls back to previous yields.json if EasyData timed out)
    cpi_series = fetch_easydata_group(CPI_EASYDATA_SERIES, start_date)
    if cpi_series:
        cpi_latest_map = {k: v[-1] for k, v in cpi_series.items()}
        cpi_national_obs = _sanitize_cpi_observations(cpi_series.get("CPI_NATIONAL_YOY", []))
        cpi_output = {
            "latest": cpi_latest_map,
            "national_yoy_history_12m": cpi_national_obs[-12:],
        }
        cpi_source = "SBP EasyData API"
    else:
        cpi_output = prev_data.get("cpi", {"latest": {}, "national_yoy_history_12m": []})
        cpi_latest_map = cpi_output.get("latest", {})
        cpi_national_obs = _sanitize_cpi_observations(cpi_output.get("national_yoy_history_12m", []))
        cpi_output["national_yoy_history_12m"] = cpi_national_obs[-12:]
        cpi_source = prev_data.get("cpi_source", "Cached yields.json")

    # 4. MPC Monetary Policy (with MPS PDF parsing), USD/PKR, and 6M KIBOR Offer
    mpc_data = fetch_mpc_policy_data()
    usd_pkr_rate = fetch_usd_pkr()
    kibor_6m_offer = fetch_kibor_6m_offer()
    overrides = load_macro_overrides()

    latest_cpi_yoy = (
        cpi_latest_map.get("CPI_NATIONAL_YOY", {}).get("value")
        if isinstance(cpi_latest_map.get("CPI_NATIONAL_YOY"), dict)
        else None
    )

    macro = {
        "sbp_policy_rate_pct": (
            overrides.get("sbp_policy_rate_pct")
            or mpc_data.get("policy_rate")
            or DEFAULT_MACRO_FALLBACKS["sbp_policy_rate_pct"]
        ),
        "cpi_yoy_latest_pct": (
            overrides.get("cpi_yoy_latest_pct")
            or latest_cpi_yoy
            or DEFAULT_MACRO_FALLBACKS["cpi_yoy_latest_pct"]
        ),
        "cpi_fy_forecast_pct": (
            overrides.get("cpi_fy_forecast_pct")
            or mpc_data.get("cpi_fy_forecast_pct")
            or DEFAULT_MACRO_FALLBACKS["cpi_fy_forecast_pct"]
        ),
        "real_gdp_growth_pct": (
            overrides.get("real_gdp_growth_pct")
            or mpc_data.get("real_gdp_growth_pct")
            or DEFAULT_MACRO_FALLBACKS["real_gdp_growth_pct"]
        ),
        "usd_pkr": (
            overrides.get("usd_pkr")
            or usd_pkr_rate
            or DEFAULT_MACRO_FALLBACKS["usd_pkr"]
        ),
        "kibor_6m_offer_pct": (
            overrides.get("kibor_6m_offer_pct")
            or kibor_6m_offer
            or DEFAULT_MACRO_FALLBACKS["kibor_6m_offer_pct"]
        ),
    }

    # Ensure mpc_monetary_policy fields never stay null when macro fallbacks exist
    if mpc_data.get("policy_rate") is None:
        mpc_data["policy_rate"] = macro["sbp_policy_rate_pct"]
    if mpc_data.get("ceiling_rate") is None:
        mpc_data["ceiling_rate"] = round(mpc_data["policy_rate"] + 1.0, 2)
    if mpc_data.get("floor_rate") is None:
        mpc_data["floor_rate"] = round(mpc_data["policy_rate"] - 1.0, 2)
    if mpc_data.get("cpi_fy_forecast_pct") is None:
        mpc_data["cpi_fy_forecast_pct"] = macro["cpi_fy_forecast_pct"]
    if mpc_data.get("real_gdp_growth_pct") is None:
        mpc_data["real_gdp_growth_pct"] = macro["real_gdp_growth_pct"]

    # 5. App Market Sections (including power, steel_and_engineering, and historical_kibor_6m_by_year)
    app_sections = build_app_market_sections(
        easydata_fetcher=fetch_easydata_series,
        live_usd_pkr=macro["usd_pkr"],
        cpi_yoy_obs=cpi_national_obs,
        live_policy_rate=macro["sbp_policy_rate_pct"],
        live_kibor_6m=macro["kibor_6m_offer_pct"],
        previous_sections=prev_data,
    )

    output = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tbill_source": tbill_source,
        "tbills": tbills_data,
        "pib_source": "SBP InvestPak Excel",
        "pibs": pibs_data,
        "historical_10y_pib_by_year": historical_10y_pib_by_year,
        "cpi_source": cpi_source,
        "cpi": cpi_output,
        "mpc_source": MPC_POLICY_URL,
        "mpc_monetary_policy": mpc_data,
        "macro": macro,
        **app_sections,
    }

    with open("yields.json", "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)
    print("Saved yields.json:", json.dumps(output, indent=2))


if __name__ == "__main__":
    main()

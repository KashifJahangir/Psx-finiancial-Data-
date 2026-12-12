import json
import os
import re
from datetime import datetime, timezone

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BROKER_PICKS_URL = "https://www.tickeranalysts.com/broker-picks"
HOME_URL = "https://www.tickeranalysts.com/"

CLERK_API_PARAMS = {
    "__clerk_api_version": "2025-11-10",
    "_clerk_js_version": "5.128.3",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tickeranalysts.com/",
}


def clean_clerk_host(raw_host: str) -> str:
    host = raw_host.strip()
    m = re.search(r"(https?://[A-Za-z0-9.-]+)", host)
    return (m.group(1) if m else "https://clerk.tickeranalysts.com").rstrip("/")


def mint_clerk_session_jwt() -> str | None:
    """Exchanges Clerk's long-lived __client cookie for a fresh 60s __session JWT."""
    clerk_host = clean_clerk_host(
        os.environ.get("TICKERANALYSTS_CLERK_HOST", "https://clerk.tickeranalysts.com")
    )
    clerk_cookie = os.environ.get("TICKERANALYSTS_CLERK_COOKIE", "").strip()
    if not clerk_cookie:
        return None

    clerk_headers = {
        "User-Agent": HEADERS["User-Agent"],
        "Accept": "application/json",
        "Origin": "https://www.tickeranalysts.com",
        "Referer": "https://www.tickeranalysts.com/",
        "Cookie": clerk_cookie,
    }
    try:
        client_resp = requests.get(
            f"{clerk_host}/v1/client",
            params=CLERK_API_PARAMS,
            headers=clerk_headers,
            timeout=(8, 15),
            verify=False,
        )
        if client_resp.status_code != 200:
            print(f"   [WARN] Clerk /v1/client returned HTTP {client_resp.status_code}")
            return None

        payload = client_resp.json()
        resp_obj = payload.get("response") or payload
        sessions = resp_obj.get("sessions") or []
        if not sessions:
            print("   [WARN] No active sessions found in Clerk client response.")
            return None

        session_id = sessions[0].get("id")
        last_tok = (sessions[0].get("last_active_token") or {}).get("jwt")
        if last_tok:
            print("   Retrieved active Clerk __session JWT for authenticated scrape.")
            return last_tok

        if session_id:
            tok_resp = requests.post(
                f"{clerk_host}/v1/client/sessions/{session_id}/tokens",
                params=CLERK_API_PARAMS,
                headers=clerk_headers,
                timeout=(8, 15),
                verify=False,
            )
            if tok_resp.status_code == 200:
                jwt_val = tok_resp.json().get("jwt")
                if jwt_val:
                    print("   Minted fresh Clerk __session JWT for authenticated scrape.")
                    return jwt_val
    except Exception as exc:
        print(f"   [WARN] Clerk token minting failed: {exc}")
    return None


def create_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1.0,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)

    fresh_jwt = mint_clerk_session_jwt()
    raw_cookie = os.environ.get("TICKERANALYSTS_COOKIE", "").strip()

    if fresh_jwt:
        s.headers["Cookie"] = f"__session={fresh_jwt}; __client_uat=1"
        s.headers["Authorization"] = f"Bearer {fresh_jwt}"
    elif raw_cookie:
        s.headers["Cookie"] = raw_cookie

    return s


SESSION = create_session()


def load_json_safe(path: str, default: dict) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return json.loads(json.dumps(default))


def atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _walk_json_for_picks(node, out: dict[str, dict], total_brokers: int) -> None:
    """Recursively scans Next.js SSR and RSC payloads for stock broker target records."""
    if isinstance(node, list):
        for item in node:
            _walk_json_for_picks(item, out, total_brokers)
    elif isinstance(node, dict):
        sym = node.get("symbol") or node.get("ticker")
        tp = (
            node.get("targetPrice")
            or node.get("target_price")
            or node.get("avgTargetPrice")
            or node.get("consensusTarget")
            or node.get("tp")
        )
        picks = (
            node.get("pickCount")
            or node.get("picks")
            or node.get("brokerCount")
            or node.get("recommendationsCount")
        )
        upside = node.get("upside") or node.get("upsidePct") or node.get("impliedUpside")

        if isinstance(sym, str) and re.fullmatch(r"[A-Z0-9]{2,8}", sym.strip().upper()):
            clean_sym = sym.strip().upper()
            try:
                tp_val = float(str(tp).replace(",", "")) if tp is not None else None
            except ValueError:
                tp_val = None
            try:
                picks_val = int(picks) if picks is not None else None
            except ValueError:
                picks_val = None

            if (tp_val and tp_val > 1.0) or (picks_val and picks_val >= 1):
                existing = out.get(clean_sym, {})
                out[clean_sym] = {
                    "symbol": clean_sym,
                    "target_price_pkr": round(tp_val, 2) if tp_val else existing.get("target_price_pkr"),
                    "broker_picks_count": picks_val if picks_val else existing.get("broker_picks_count"),
                    "total_brokers": total_brokers,
                    "implied_upside_pct": (
                        round(float(upside), 2)
                        if isinstance(upside, (int, float))
                        else existing.get("implied_upside_pct")
                    ),
                }

        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk_json_for_picks(v, out, total_brokers)


def extract_ssr_payloads(text: str, total_brokers: int) -> dict[str, dict]:
    """Extracts structured pick objects from __NEXT_DATA__ or Next.js RSC flight chunks."""
    extracted: dict[str, dict] = {}
    soup = BeautifulSoup(text, "lxml")

    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            payload = json.loads(next_data.string)
            _walk_json_for_picks(payload, extracted, total_brokers)
        except Exception:
            pass

    # Scan Next.js App Router flight chunks inside <script> tags or raw RSC responses
    chunks_to_scan = [text]
    for sc in soup.find_all("script"):
        sc_txt = sc.string or ""
        if "__next_f.push" in sc_txt:
            for m in re.finditer(r'self\.__next_f\.push\(\[\d+,\s*("(?:\\.|[^"\\])*")\]\)', sc_txt):
                try:
                    chunks_to_scan.append(json.loads(m.group(1)))
                except Exception:
                    continue

    for chunk in chunks_to_scan:
        for json_candidate in re.findall(r'(\[\{.*?\}\]|\{.*?"symbol"\s*:\s*"[A-Z0-9]+".*?\})', chunk):
            try:
                parsed_obj = json.loads(json_candidate)
                _walk_json_for_picks(parsed_obj, extracted, total_brokers)
            except Exception:
                continue

    return extracted


def extract_dom_picks(html: str, total_brokers: int) -> dict[str, dict]:
    """Parses rendered HTML cards/rows for Ticker, Picked by X/15, and TP: PKR YYY."""
    soup = BeautifulSoup(html, "lxml")
    picks: dict[str, dict] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        sym_m = re.search(r"/(?:company|stocks?|quote)/([A-Za-z0-9]{2,8})(?:[/?#]|$)", href)
        if not sym_m:
            continue
        sym = sym_m.group(1).upper()

        container = a
        card_text = ""
        for _ in range(4):
            if container.parent:
                container = container.parent
                txt = re.sub(r"\s+", " ", container.get_text(" ", strip=True))
                if len(txt) <= 450:
                    card_text = txt
                else:
                    break

        tp_m = re.search(r"TP\s*:?\s*(?:PKR|Rs\.?)\s*([\d,]+(?:\.\d+)?)", card_text, re.I)
        cnt_m = re.search(
            r"(?:Picked\s+by\s+)?(\d{1,2})\s*/\s*(\d{1,2})\s*brokers?|(\d{1,2})\s+picks?",
            card_text,
            re.I,
        )
        up_m = re.search(r"([+-]?\d{1,3}(?:\.\d+)?)\s*%\s*(?:upside|potential)", card_text, re.I)

        tp_val = float(tp_m.group(1).replace(",", "")) if tp_m else None
        cnt_val = int(cnt_m.group(1) or cnt_m.group(3)) if cnt_m else None

        if tp_val or cnt_val:
            prev = picks.get(sym, {})
            picks[sym] = {
                "symbol": sym,
                "target_price_pkr": round(tp_val, 2) if tp_val else prev.get("target_price_pkr"),
                "broker_picks_count": cnt_val if cnt_val else prev.get("broker_picks_count"),
                "total_brokers": total_brokers,
                "implied_upside_pct": float(up_m.group(1)) if up_m else prev.get("implied_upside_pct"),
            }

    return picks


def scrape_tickeranalysts_broker_picks() -> dict:
    meta = {
        "source": "TickerAnalysts (15 Pakistan Brokerages)",
        "url": BROKER_PICKS_URL,
        "total_brokers": 15,
        "total_covered_stocks": 78,
        "kse100_target_index": 210200,
    }
    merged_picks: dict[str, dict] = {}

    targets = [
        (BROKER_PICKS_URL, {}),
        (f"{BROKER_PICKS_URL}?_rsc=1", {"RSC": "1", "Next-Router-State-Tree": "%5B%22%22%5D"}),
        (HOME_URL, {}),
    ]

    for url, extra_hdrs in targets:
        try:
            resp = SESSION.get(url, headers=extra_hdrs, timeout=(8, 20), verify=False)
            if resp.status_code != 200:
                print(f"   [WARN] HTTP {resp.status_code} from {url}")
                continue

            body = resp.text
            plain = re.sub(r"\s+", " ", BeautifulSoup(body, "lxml").get_text(" ", strip=True))

            idx_m = re.search(r"Target\s+index\s*:?\s*([\d,]{5,7})", plain, re.I)
            if idx_m:
                meta["kse100_target_index"] = int(idx_m.group(1).replace(",", ""))

            brk_m = re.search(r"(\d{1,2})\s*Brokers", plain, re.I)
            if brk_m:
                meta["total_brokers"] = int(brk_m.group(1))

            stk_m = re.search(r"(\d{2,3})\s*Stocks", plain, re.I)
            if stk_m:
                meta["total_covered_stocks"] = int(stk_m.group(1))

            ssr_hits = extract_ssr_payloads(body, meta["total_brokers"])
            dom_hits = extract_dom_picks(body, meta["total_brokers"])

            for sym, row in {**dom_hits, **ssr_hits}.items():
                cur = merged_picks.get(sym, {})
                merged_picks[sym] = {
                    "symbol": sym,
                    "target_price_pkr": row.get("target_price_pkr") or cur.get("target_price_pkr"),
                    "broker_picks_count": row.get("broker_picks_count") or cur.get("broker_picks_count"),
                    "total_brokers": meta["total_brokers"],
                    "implied_upside_pct": (
                        row.get("implied_upside_pct")
                        if row.get("implied_upside_pct") is not None
                        else cur.get("implied_upside_pct")
                    ),
                }
        except Exception as exc:
            print(f"   [WARN] Scrape error on {url}: {exc}")

    return {"meta": meta, "picks": merged_picks}


def rating_from_consensus(picks_count: int | None, total_brokers: int) -> str:
    if not picks_count or total_brokers <= 0:
        return "Buy"
    ratio = picks_count / total_brokers
    if ratio >= 0.50:
        return "Strong Buy"
    if ratio >= 0.25:
        return "Buy"
    return "Outperform"


def main():
    print("[Broker Picks] Scraping https://www.tickeranalysts.com/broker-picks ...")
    scraped = scrape_tickeranalysts_broker_picks()
    meta = scraped["meta"]
    picks = scraped["picks"]

    consensus_path = "data/consensus_estimates.json"
    consensus_data = load_json_safe(consensus_path, {"estimates": {}})
    estimates = consensus_data.get("estimates")
    if not isinstance(estimates, dict):
        estimates = {}

    now_iso = datetime.now(timezone.utc).isoformat()
    updated_count = 0

    for sym, item in picks.items():
        tp = item.get("target_price_pkr")
        cnt = item.get("broker_picks_count")
        if not tp and not cnt:
            continue

        existing = estimates.get(sym, {})
        estimates[sym] = {
            "symbol": sym,
            "source": (
                f"TickerAnalysts ({cnt}/{meta['total_brokers']} Brokers)"
                if cnt
                else "TickerAnalysts Broker Consensus"
            ),
            "consensus_rating": rating_from_consensus(cnt, meta["total_brokers"]),
            "target_price_pkr": tp if tp else existing.get("target_price_pkr"),
            "implied_upside_pct": (
                item.get("implied_upside_pct")
                if item.get("implied_upside_pct") is not None
                else existing.get("implied_upside_pct")
            ),
            "eps_fy1_pkr": existing.get("eps_fy1_pkr"),
            "eps_fy2_pkr": existing.get("eps_fy2_pkr"),
            "broker_picks_count": cnt,
            "total_brokers": meta["total_brokers"],
            "updated_at_utc": now_iso,
        }
        updated_count += 1

    consensus_data["updated_at_utc"] = now_iso
    consensus_data["kse100_broker_target_index"] = meta["kse100_target_index"]
    consensus_data["broker_houses_surveyed"] = meta["total_brokers"]
    consensus_data["covered_symbols"] = len(estimates)
    consensus_data["estimates"] = dict(sorted(estimates.items()))

    atomic_write_json(consensus_path, consensus_data)
    print(
        f"Done! Merged {updated_count} TickerAnalysts broker picks into {consensus_path} "
        f"(KSE-100 Target: {meta['kse100_target_index']}, Total Covered: {len(estimates)})."
    )


if __name__ == "__main__":
    main()

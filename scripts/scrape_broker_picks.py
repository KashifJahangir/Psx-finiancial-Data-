import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from http.cookies import SimpleCookie

import requests
import urllib3
from bs4 import BeautifulSoup

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None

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
}

KNOWN_BROKERS = [
    "Arif Habib Limited", "AKD Securities", "Topline Securities", "JS Global",
    "BMA Capital", "Ismail Iqbal Securities", "Intermarket Securities",
    "Foundation Securities", "Taurus Securities", "Next Capital",
    "Chase Securities", "Alfalah CLSA", "Optimus Capital", "Insight Securities",
    "Sherman Securities", "Darson Securities", "ABA Ali Habib", "BMA", "AHL",
    "AKD", "Topline", "JSGCL", "IMS", "FSL", "TSL", "IIS", "SCSTrade",
]


def clean_clerk_host(raw_host: str) -> str:
    m = re.search(r"(https?://[A-Za-z0-9.-]+)", raw_host.strip())
    return (m.group(1) if m else "https://clerk.tickeranalysts.com").rstrip("/")


def parse_cookie_header(raw_cookie: str) -> dict[str, str]:
    jar: dict[str, str] = {}
    if not raw_cookie:
        return jar
    sc = SimpleCookie()
    try:
        sc.load(raw_cookie)
        for k, morsel in sc.items():
            jar[k] = morsel.value
    except Exception:
        for part in raw_cookie.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                jar[k.strip()] = v.strip()
    return jar


def mint_clerk_session() -> dict | None:
    """Exchanges Clerk's long-lived __client cookie for a fresh __session JWT & UAT."""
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

        sess = sessions[0]
        session_id = sess.get("id")
        last_active_ms = sess.get("last_active_at") or int(time.time() * 1000)
        client_uat = int(last_active_ms / 1000) if last_active_ms > 1e11 else int(last_active_ms)

        jwt_val = (sess.get("last_active_token") or {}).get("jwt")
        if not jwt_val and session_id:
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
            print("   Authenticated Clerk session ready for Chromium & API requests.")
            return {
                "jwt": jwt_val,
                "client_uat": str(client_uat),
                "clerk_host": clerk_host,
                "raw_clerk_cookies": parse_cookie_header(clerk_cookie),
            }
    except Exception as exc:
        print(f"   [WARN] Clerk token minting failed: {exc}")
    return None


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


def normalize_broker_name(raw: str) -> str:
    txt = re.sub(r"\s+", " ", raw).strip(" -:|•\t\n")
    mapping = {
        "ahl": "Arif Habib Limited",
        "akd": "AKD Securities",
        "topline": "Topline Securities",
        "js": "JS Global",
        "jsgcl": "JS Global",
        "bma": "BMA Capital",
        "ims": "Intermarket Securities",
        "fsl": "Foundation Securities",
        "tsl": "Taurus Securities",
        "iis": "Ismail Iqbal Securities",
    }
    low = txt.lower()
    if low in mapping:
        return mapping[low]
    return txt


def merge_broker_target_list(existing_list: list[dict], new_list: list[dict]) -> list[dict]:
    by_broker: dict[str, dict] = {}
    for item in existing_list + new_list:
        if not isinstance(item, dict):
            continue
        b_name = normalize_broker_name(str(item.get("broker") or ""))
        if not b_name or len(b_name) < 2:
            continue
        tp = item.get("target_price_pkr")
        cur = by_broker.get(b_name, {"broker": b_name})
        if isinstance(tp, (int, float)) and tp > 0:
            cur["target_price_pkr"] = round(float(tp), 2)
        elif "target_price_pkr" not in cur:
            cur["target_price_pkr"] = None
        if item.get("rating"):
            cur["rating"] = str(item["rating"]).upper()
        if item.get("implied_upside_pct") is not None:
            cur["implied_upside_pct"] = round(float(item["implied_upside_pct"]), 2)
        if item.get("report_date"):
            cur["report_date"] = item["report_date"]
        if item.get("pdf_url"):
            cur["pdf_url"] = item["pdf_url"]
        by_broker[b_name] = cur

    return sorted(
        by_broker.values(),
        key=lambda x: (x.get("target_price_pkr") is None, -(x.get("target_price_pkr") or 0.0), x["broker"]),
    )


def _walk_json_for_picks(node, out: dict[str, dict], total_brokers: int) -> None:
    """Recursively extracts stock objects and nested per-broker pick arrays from JSON/RSC."""
    if isinstance(node, list):
        for item in node:
            _walk_json_for_picks(item, out, total_brokers)
    elif isinstance(node, dict):
        sym = node.get("symbol") or node.get("ticker") or node.get("stockSymbol")
        if isinstance(sym, str) and re.fullmatch(r"[A-Z0-9]{2,8}", sym.strip().upper()):
            clean_sym = sym.strip().upper()
            tp = (
                node.get("targetPrice")
                or node.get("target_price")
                or node.get("avgTargetPrice")
                or node.get("consensusTarget")
                or node.get("tp")
            )
            picks_cnt = (
                node.get("pickCount")
                or node.get("picks")
                or node.get("brokerCount")
                or node.get("recommendationsCount")
            )
            upside = node.get("upside") or node.get("upsidePct") or node.get("impliedUpside")

            # Check for nested list of individual broker recommendations on this stock object
            nested_brokers: list[dict] = []
            for list_key in ("brokers", "brokerPicks", "recommendations", "picksList", "targets", "analysts"):
                sub = node.get(list_key)
                if isinstance(sub, list):
                    for b_item in sub:
                        if isinstance(b_item, dict):
                            b_name = (
                                b_item.get("broker")
                                or b_item.get("brokerName")
                                or b_item.get("firm")
                                or b_item.get("house")
                                or b_item.get("name")
                            )
                            b_tp = (
                                b_item.get("targetPrice")
                                or b_item.get("target_price")
                                or b_item.get("tp")
                                or b_item.get("priceTarget")
                            )
                            b_up = b_item.get("upside") or b_item.get("upsidePct")
                            b_rat = b_item.get("rating") or b_item.get("stance") or "BUY"
                            if b_name:
                                try:
                                    b_tp_f = float(str(b_tp).replace(",", "")) if b_tp is not None else None
                                except ValueError:
                                    b_tp_f = None
                                nested_brokers.append({
                                    "broker": str(b_name),
                                    "target_price_pkr": round(b_tp_f, 2) if b_tp_f and b_tp_f > 0 else None,
                                    "rating": str(b_rat).upper(),
                                    "implied_upside_pct": float(b_up) if isinstance(b_up, (int, float)) else None,
                                })
                        elif isinstance(b_item, str) and len(b_item.strip()) >= 2:
                            nested_brokers.append({"broker": b_item.strip(), "target_price_pkr": None, "rating": "BUY"})

            try:
                tp_val = float(str(tp).replace(",", "")) if tp is not None else None
            except ValueError:
                tp_val = None
            try:
                cnt_val = int(picks_cnt) if picks_cnt is not None else None
            except ValueError:
                cnt_val = None

            if (tp_val and tp_val > 1.0) or (cnt_val and cnt_val >= 1) or nested_brokers:
                cur = out.get(clean_sym, {"symbol": clean_sym, "broker_targets": []})
                merged_bt = merge_broker_target_list(cur.get("broker_targets", []), nested_brokers)
                if not cnt_val and merged_bt:
                    cnt_val = len(merged_bt)
                if not tp_val and merged_bt:
                    valid_tps = [x["target_price_pkr"] for x in merged_bt if x.get("target_price_pkr")]
                    if valid_tps:
                        tp_val = round(sum(valid_tps) / len(valid_tps), 2)

                out[clean_sym] = {
                    "symbol": clean_sym,
                    "target_price_pkr": round(tp_val, 2) if tp_val else cur.get("target_price_pkr"),
                    "broker_picks_count": cnt_val if cnt_val else cur.get("broker_picks_count"),
                    "total_brokers": total_brokers,
                    "implied_upside_pct": (
                        round(float(upside), 2)
                        if isinstance(upside, (int, float))
                        else cur.get("implied_upside_pct")
                    ),
                    "broker_targets": merged_bt,
                }

        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk_json_for_picks(v, out, total_brokers)


def extract_ssr_payloads(text: str, total_brokers: int) -> dict[str, dict]:
    extracted: dict[str, dict] = {}
    soup = BeautifulSoup(text, "lxml")

    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            _walk_json_for_picks(json.loads(next_data.string), extracted, total_brokers)
        except Exception:
            pass

    chunks = [text]
    for sc in soup.find_all("script"):
        sc_txt = sc.string or ""
        if "__next_f.push" in sc_txt:
            for m in re.finditer(r'self\.__next_f\.push\(\[\d+,\s*("(?:\\.|[^"\\])*")\]\)', sc_txt):
                try:
                    chunks.append(json.loads(m.group(1)))
                except Exception:
                    continue

    for chunk in chunks:
        for candidate in re.findall(r'(\[\{.*?\}\]|\{.*?"(?:symbol|ticker)"\s*:\s*"[A-Z0-9]+".*?\})', chunk):
            try:
                _walk_json_for_picks(json.loads(candidate), extracted, total_brokers)
            except Exception:
                continue

    return extracted


def extract_isolated_dom_cards(html: str, total_brokers: int) -> dict[str, dict]:
    """
    Strictly isolates each stock card so one ticker's TP never bleeds into sibling cards.
    """
    soup = BeautifulSoup(html, "lxml")
    picks: dict[str, dict] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        sym_m = re.search(r"/(?:company|stocks?|quote)/([A-Za-z0-9]{2,8})(?:[/?#]|$)", href)
        if not sym_m:
            continue
        sym = sym_m.group(1).upper()

        # Walk up ONLY while the container holds links to THIS single symbol (never sibling stocks)
        best_card = a
        node = a
        for _ in range(5):
            parent = node.parent
            if not parent:
                break
            other_syms = set()
            for link in parent.find_all("a", href=True):
                m2 = re.search(r"/(?:company|stocks?|quote)/([A-Za-z0-9]{2,8})(?:[/?#]|$)", link["href"])
                if m2:
                    other_syms.add(m2.group(1).upper())
            if len(other_syms) == 1 and sym in other_syms:
                best_card = parent
                node = parent
            else:
                break

        card_text = re.sub(r"\s+", " ", best_card.get_text(" ", strip=True))
        if len(card_text) > 1500:
            continue

        tp_m = re.search(r"TP\s*:?\s*(?:PKR|Rs\.?)\s*([\d,]+(?:\.\d+)?)", card_text, re.I)
        cnt_m = re.search(
            r"(?:Picked\s+by\s+)?(\d{1,2})\s*/\s*(\d{1,2})(?:\s*brokers?)?|(\d{1,2})\s+picks?",
            card_text,
            re.I,
        )
        up_m = re.search(r"([+-]?\d{1,3}(?:\.\d+)?)\s*%\s*(?:upside|potential)", card_text, re.I)

        tp_val = float(tp_m.group(1).replace(",", "")) if tp_m else None
        cnt_val = int(cnt_m.group(1) or cnt_m.group(3)) if cnt_m else None

        # Extract any individual "Broker Name ... PKR XXX" pairs inside this single stock card
        broker_targets: list[dict] = []
        for b_name in KNOWN_BROKERS:
            b_pat = re.compile(
                rf"\b({re.escape(b_name)}[A-Za-z\s]*?)\b[^A-Za-z0-9]{{0,25}}(?:TP\s*:?\s*)?(?:PKR|Rs\.?)\s*([\d,]+(?:\.\d+)?)",
                re.I,
            )
            for bm in b_pat.finditer(card_text):
                b_tp = float(bm.group(2).replace(",", ""))
                if 1.0 <= b_tp <= 50000.0:
                    broker_targets.append({
                        "broker": normalize_broker_name(bm.group(1)),
                        "target_price_pkr": round(b_tp, 2),
                        "rating": "BUY",
                    })
            if not broker_targets and re.search(rf"\b{re.escape(b_name)}\b", card_text, re.I):
                broker_targets.append({
                    "broker": normalize_broker_name(b_name),
                    "target_price_pkr": None,
                    "rating": "BUY",
                })

        if tp_val or cnt_val or broker_targets:
            prev = picks.get(sym, {"symbol": sym, "broker_targets": []})
            picks[sym] = {
                "symbol": sym,
                "target_price_pkr": round(tp_val, 2) if tp_val else prev.get("target_price_pkr"),
                "broker_picks_count": cnt_val if cnt_val else prev.get("broker_picks_count"),
                "total_brokers": total_brokers,
                "implied_upside_pct": float(up_m.group(1)) if up_m else prev.get("implied_upside_pct"),
                "broker_targets": merge_broker_target_list(prev.get("broker_targets", []), broker_targets),
            }

    return picks


async def scrape_with_playwright(clerk_auth: dict | None, total_brokers: int) -> dict[str, dict]:
    """Renders /broker-picks in authenticated Chromium, expands stock rows, and extracts per-broker targets."""
    if async_playwright is None:
        return {}

    collected: dict[str, dict] = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 900},
        )

        # Inject Clerk long-lived cookies + minted __session JWT
        if clerk_auth:
            cookies_to_add = [
                {
                    "name": "__session",
                    "value": clerk_auth["jwt"],
                    "domain": ".tickeranalysts.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "Lax",
                },
                {
                    "name": "__client_uat",
                    "value": clerk_auth["client_uat"],
                    "domain": ".tickeranalysts.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "Lax",
                },
            ]
            clerk_domain = clerk_auth["clerk_host"].replace("https://", "").replace("http://", "")
            for c_name, c_val in clerk_auth.get("raw_clerk_cookies", {}).items():
                cookies_to_add.append({
                    "name": c_name,
                    "value": c_val,
                    "domain": clerk_domain,
                    "path": "/",
                    "secure": True,
                    "sameSite": "None",
                })
            await context.add_cookies(cookies_to_add)

        page = await context.new_page()

        # Intercept all XHR / Fetch / RSC payloads for structured per-broker target objects
        async def on_response(resp):
            try:
                url = resp.url
                if resp.status != 200 or "tickeranalysts.com" not in url:
                    return
                ctype = resp.headers.get("content-type", "")
                if any(t in ctype for t in ("json", "text/x-component", "text/plain")) or "_rsc=" in url:
                    body = await resp.text()
                    hits = extract_ssr_payloads(body, total_brokers)
                    for sym, row in hits.items():
                        cur = collected.get(sym, {"symbol": sym, "broker_targets": []})
                        collected[sym] = {
                            "symbol": sym,
                            "target_price_pkr": row.get("target_price_pkr") or cur.get("target_price_pkr"),
                            "broker_picks_count": row.get("broker_picks_count") or cur.get("broker_picks_count"),
                            "total_brokers": total_brokers,
                            "implied_upside_pct": (
                                row.get("implied_upside_pct")
                                if row.get("implied_upside_pct") is not None
                                else cur.get("implied_upside_pct")
                            ),
                            "broker_targets": merge_broker_target_list(
                                cur.get("broker_targets", []), row.get("broker_targets", [])
                            ),
                        }
            except Exception:
                pass

        page.on("response", on_response)

        try:
            await page.goto(BROKER_PICKS_URL, wait_until="networkidle", timeout=35000)
            await page.wait_for_timeout(2500)

            # Scroll down to load all 78 rows
            for _ in range(6):
                await page.mouse.wheel(0, 1200)
                await page.wait_for_timeout(350)

            html_initial = await page.content()
            if "Sign up to view all" in html_initial and clerk_auth:
                print("   [WARN] Sign-in gate still visible — refresh TICKERANALYSTS_CLERK_COOKIE if expired.")

            for sym, row in {
                **extract_isolated_dom_cards(html_initial, total_brokers),
                **extract_ssr_payloads(html_initial, total_brokers),
            }.items():
                cur = collected.get(sym, {"symbol": sym, "broker_targets": []})
                collected[sym] = {
                    "symbol": sym,
                    "target_price_pkr": row.get("target_price_pkr") or cur.get("target_price_pkr"),
                    "broker_picks_count": row.get("broker_picks_count") or cur.get("broker_picks_count"),
                    "total_brokers": total_brokers,
                    "implied_upside_pct": (
                        row.get("implied_upside_pct")
                        if row.get("implied_upside_pct") is not None
                        else cur.get("implied_upside_pct")
                    ),
                    "broker_targets": merge_broker_target_list(
                        cur.get("broker_targets", []), row.get("broker_targets", [])
                    ),
                }

            # Click/expand interactive stock rows/cards to reveal individual broker names & TPs
            row_locators = page.locator("tr, [role='button'], button")
            count = await row_locators.count()
            clicked = 0
            for i in range(min(count, 160)):
                if clicked >= 85:
                    break
                try:
                    el = row_locators.nth(i)
                    txt = re.sub(r"\s+", " ", (await el.inner_text(timeout=400)).strip())
                    sym_m = re.match(r"^([A-Z0-9]{2,8})\b", txt)
                    if not sym_m or not re.search(r"PKR|picks?|/\s*15", txt, re.I):
                        continue
                    sym = sym_m.group(1)
                    await el.click(timeout=600)
                    await page.wait_for_timeout(180)
                    clicked += 1

                    # Read expanded row / sibling panel / open modal text for broker + PKR target pairs
                    expanded_html = await page.content()
                    dom_after = extract_isolated_dom_cards(expanded_html, total_brokers)
                    if sym in dom_after and dom_after[sym].get("broker_targets"):
                        cur = collected.get(sym, {"symbol": sym, "broker_targets": []})
                        cur["broker_targets"] = merge_broker_target_list(
                            cur.get("broker_targets", []), dom_after[sym]["broker_targets"]
                        )
                        collected[sym] = cur
                except Exception:
                    continue

            # Also check homepage top-pick cards (which display TP: PKR XXX directly on each card)
            await page.goto(HOME_URL, wait_until="networkidle", timeout=25000)
            await page.wait_for_timeout(1200)
            home_html = await page.content()
            for sym, row in extract_isolated_dom_cards(home_html, total_brokers).items():
                cur = collected.get(sym, {"symbol": sym, "broker_targets": []})
                collected[sym] = {
                    "symbol": sym,
                    "target_price_pkr": row.get("target_price_pkr") or cur.get("target_price_pkr"),
                    "broker_picks_count": row.get("broker_picks_count") or cur.get("broker_picks_count"),
                    "total_brokers": total_brokers,
                    "implied_upside_pct": (
                        row.get("implied_upside_pct")
                        if row.get("implied_upside_pct") is not None
                        else cur.get("implied_upside_pct")
                    ),
                    "broker_targets": merge_broker_target_list(
                        cur.get("broker_targets", []), row.get("broker_targets", [])
                    ),
                }
        finally:
            await browser.close()

    return collected


def scrape_http_fallback(clerk_auth: dict | None, total_brokers: int) -> dict[str, dict]:
    """HTTP fallback if Playwright is unavailable."""
    sess = requests.Session()
    sess.headers.update(HEADERS)
    if clerk_auth:
        sess.headers["Cookie"] = f"__session={clerk_auth['jwt']}; __client_uat={clerk_auth['client_uat']}"
        sess.headers["Authorization"] = f"Bearer {clerk_auth['jwt']}"

    merged: dict[str, dict] = {}
    for url in (BROKER_PICKS_URL, HOME_URL):
        try:
            r = sess.get(url, timeout=(8, 20), verify=False)
            if r.status_code != 200:
                continue
            for sym, row in {
                **extract_isolated_dom_cards(r.text, total_brokers),
                **extract_ssr_payloads(r.text, total_brokers),
            }.items():
                cur = merged.get(sym, {"symbol": sym, "broker_targets": []})
                merged[sym] = {
                    "symbol": sym,
                    "target_price_pkr": row.get("target_price_pkr") or cur.get("target_price_pkr"),
                    "broker_picks_count": row.get("broker_picks_count") or cur.get("broker_picks_count"),
                    "total_brokers": total_brokers,
                    "implied_upside_pct": (
                        row.get("implied_upside_pct")
                        if row.get("implied_upside_pct") is not None
                        else cur.get("implied_upside_pct")
                    ),
                    "broker_targets": merge_broker_target_list(
                        cur.get("broker_targets", []), row.get("broker_targets", [])
                    ),
                }
        except Exception:
            continue
    return merged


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
    print("[Broker Picks] Scraping TickerAnalysts with per-broker target attribution...")
    total_brokers = 15
    clerk_auth = mint_clerk_session()

    picks: dict[str, dict] = {}
    if async_playwright is not None:
        picks = asyncio.run(scrape_with_playwright(clerk_auth, total_brokers))
    if not picks:
        picks = scrape_http_fallback(clerk_auth, total_brokers)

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
        bt_list = item.get("broker_targets") or []
        if not tp and not cnt and not bt_list:
            continue

        existing = estimates.get(sym, {})
        merged_bt = merge_broker_target_list(existing.get("broker_targets", []), bt_list)
        valid_tps = [x["target_price_pkr"] for x in merged_bt if isinstance(x.get("target_price_pkr"), (int, float))]

        final_tp = tp or (round(sum(valid_tps) / len(valid_tps), 2) if valid_tps else existing.get("target_price_pkr"))
        final_cnt = cnt or (len(merged_bt) if merged_bt else existing.get("broker_picks_count"))

        estimates[sym] = {
            "symbol": sym,
            "source": (
                f"TickerAnalysts ({final_cnt}/{total_brokers} Brokers)"
                if final_cnt
                else "TickerAnalysts Broker Consensus"
            ),
            "consensus_rating": rating_from_consensus(final_cnt, total_brokers),
            "target_price_pkr": final_tp,
            "min_target_pkr": round(min(valid_tps), 2) if valid_tps else final_tp,
            "max_target_pkr": round(max(valid_tps), 2) if valid_tps else final_tp,
            "implied_upside_pct": (
                item.get("implied_upside_pct")
                if item.get("implied_upside_pct") is not None
                else existing.get("implied_upside_pct")
            ),
            "eps_fy1_pkr": existing.get("eps_fy1_pkr"),
            "eps_fy2_pkr": existing.get("eps_fy2_pkr"),
            "broker_picks_count": final_cnt,
            "total_brokers": total_brokers,
            "broker_targets": merged_bt,
            "updated_at_utc": now_iso,
        }
        updated_count += 1

    consensus_data["updated_at_utc"] = now_iso
    consensus_data["kse100_broker_target_index"] = 210200
    consensus_data["broker_houses_surveyed"] = total_brokers
    consensus_data["covered_symbols"] = len(estimates)
    consensus_data["estimates"] = dict(sorted(estimates.items()))

    atomic_write_json(consensus_path, consensus_data)
    print(
        f"Done! Merged {updated_count} TickerAnalysts stocks into {consensus_path} "
        f"(Total Covered: {len(estimates)})."
    )


if __name__ == "__main__":
    main()

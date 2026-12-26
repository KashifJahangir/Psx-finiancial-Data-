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

BROKER_NAME_MAP = {
    "ahl": "Arif Habib Limited",
    "arif habib": "Arif Habib Limited",
    "arif habib limited": "Arif Habib Limited",
    "akd": "AKD Securities",
    "akd securities": "AKD Securities",
    "topline": "Topline Securities",
    "topline securities": "Topline Securities",
    "js": "JS Global",
    "js global": "JS Global",
    "jsgcl": "JS Global",
    "bma": "BMA Capital",
    "bma capital": "BMA Capital",
    "inter": "Intermarket Securities",
    "intermarket": "Intermarket Securities",
    "intermarket securities": "Intermarket Securities",
    "ims": "Intermarket Securities",
    "igi": "IGI Securities",
    "igi securities": "IGI Securities",
    "insight": "Insight Securities",
    "insight securities": "Insight Securities",
    "taurus": "Taurus Securities",
    "taurus securities": "Taurus Securities",
    "tsl": "Taurus Securities",
    "ismail iqbal": "Ismail Iqbal Securities",
    "ismail iqbal securities": "Ismail Iqbal Securities",
    "iis": "Ismail Iqbal Securities",
    "foundation": "Foundation Securities",
    "foundation securities": "Foundation Securities",
    "fsl": "Foundation Securities",
    "chase": "Chase Securities",
    "chase securities": "Chase Securities",
    "ab": "ABA Ali Habib",
    "aba": "ABA Ali Habib",
    "aba ali habib": "ABA Ali Habib",
    "alpha": "Alpha Capital",
    "alpha capital": "Alpha Capital",
    "alfalah": "Alfalah CLSA",
    "alfalah clsa": "Alfalah CLSA",
    "optimus": "Optimus Capital",
    "optimus capital": "Optimus Capital",
    "next": "Next Capital",
    "next capital": "Next Capital",
    "sherman": "Sherman Securities",
    "darson": "Darson Securities",
    "scstrade": "SCSTrade Research",
}


def load_valid_psx_symbols() -> set[str]:
    if os.path.exists("PSX_All_Fundamentals.json"):
        try:
            with open("PSX_All_Fundamentals.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            stocks = data.get("stocks") if isinstance(data, dict) else data
            if isinstance(stocks, list):
                syms = {str(s.get("symbol") or "").upper() for s in stocks if s.get("symbol")}
                if len(syms) > 50:
                    return syms
        except Exception:
            pass
    return set()


VALID_SYMBOLS = load_valid_psx_symbols()


def normalize_broker_name(raw: str) -> str:
    txt = re.sub(r"\s+", " ", raw).strip(" -:|•·\t\n")
    low = txt.lower()
    if low in BROKER_NAME_MAP:
        return BROKER_NAME_MAP[low]
    for k, v in BROKER_NAME_MAP.items():
        if len(k) >= 3 and low.startswith(k):
            return v
    return txt


def parse_tooltip_string(raw_text: str) -> dict | None:
    """
    Parses tooltip strings from circular broker badges:
      - 'IGI · Target: PKR 460'
      - 'Inter · Target: PKR 380'
      - 'Inter · Alpha Stock'
    """
    clean = re.sub(r"\s+", " ", raw_text).strip()
    if not clean or len(clean) > 140:
        return None

    m = re.search(
        r"^([A-Za-z0-9&.\s-]{2,35}?)\s*[·•|\-]\s*(?:Target\s*:?\s*(?:PKR|Rs\.?)\s*([\d,]+(?:\.\d+)?)|(Alpha\s+Stock|Top\s+Pick|Buy|Outperform))",
        clean,
        re.I,
    )
    if not m:
        return None

    broker_raw = m.group(1).strip()
    if not broker_raw or broker_raw.upper() in ("STOCK", "BROKERS", "TARGET", "PKR"):
        return None

    tp_str = m.group(2)
    tag_str = m.group(3)
    tp_val = None
    if tp_str:
        try:
            val = float(tp_str.replace(",", ""))
            if 1.0 <= val <= 50000.0:
                tp_val = round(val, 2)
        except ValueError:
            pass

    stance = "ALPHA STOCK" if (tag_str and "alpha" in tag_str.lower()) else "BUY"
    return {
        "broker": normalize_broker_name(broker_raw),
        "target_price_pkr": tp_val,
        "rating": stance,
    }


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
            print("   Authenticated Clerk session ready for Chromium.")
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
        by_broker[b_name] = cur

    return sorted(
        by_broker.values(),
        key=lambda x: (x.get("target_price_pkr") is None, -(x.get("target_price_pkr") or 0.0), x["broker"]),
    )


def _walk_json_for_picks(node, out: dict[str, dict], total_brokers: int) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_json_for_picks(item, out, total_brokers)
    elif isinstance(node, dict):
        sym = node.get("symbol") or node.get("ticker") or node.get("stockSymbol")
        if isinstance(sym, str) and re.fullmatch(r"[A-Z0-9]{2,8}", sym.strip().upper()):
            clean_sym = sym.strip().upper()
            if not VALID_SYMBOLS or clean_sym in VALID_SYMBOLS:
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
                                    })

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
                    out[clean_sym] = {
                        "symbol": clean_sym,
                        "fallback_tp": round(tp_val, 2) if tp_val else cur.get("fallback_tp"),
                        "broker_picks_count": cnt_val if cnt_val else cur.get("broker_picks_count"),
                        "total_brokers": total_brokers,
                        "broker_targets": merged_bt,
                    }

        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk_json_for_picks(v, out, total_brokers)


def extract_ssr_payloads(text: str, total_brokers: int) -> dict[str, dict]:
    extracted: dict[str, dict] = {}
    soup = BeautifulSoup(text, "lxml")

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


async def scrape_with_playwright(clerk_auth: dict | None, total_brokers: int) -> dict[str, dict]:
    if async_playwright is None:
        return {}

    collected: dict[str, dict] = {}

    def merge_row(sym: str, pick_cnt: int | None, bt_list: list[dict], fallback_tp: float | None = None):
        if VALID_SYMBOLS and sym not in VALID_SYMBOLS:
            return
        cur = collected.get(sym, {"symbol": sym, "broker_targets": []})
        merged_bt = merge_broker_target_list(cur.get("broker_targets", []), bt_list)
        collected[sym] = {
            "symbol": sym,
            "fallback_tp": fallback_tp or cur.get("fallback_tp"),
            "broker_picks_count": pick_cnt or cur.get("broker_picks_count") or (len(merged_bt) if merged_bt else None),
            "total_brokers": total_brokers,
            "broker_targets": merged_bt,
        }

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 1100},
        )

        if clerk_auth:
            cookies_to_add = [
                {
                    "name": "__session",
                    "value": clerk_auth["jwt"],
                    "domain": "www.tickeranalysts.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "Lax",
                },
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

        async def on_response(resp):
            try:
                url = resp.url
                if resp.status != 200 or "tickeranalysts.com" not in url:
                    return
                ctype = resp.headers.get("content-type", "")
                if any(t in ctype for t in ("json", "text/x-component", "text/plain")) or "_rsc=" in url:
                    body = await resp.text()
                    for sym, row in extract_ssr_payloads(body, total_brokers).items():
                        merge_row(sym, row.get("broker_picks_count"), row.get("broker_targets", []), row.get("fallback_tp"))
            except Exception:
                pass

        page.on("response", on_response)

        try:
            await page.goto(BROKER_PICKS_URL, wait_until="networkidle", timeout=35000)
            await page.wait_for_timeout(2000)

            if clerk_auth:
                await page.reload(wait_until="networkidle", timeout=35000)
                await page.wait_for_timeout(2000)

            # Scroll smoothly down the page so lazy/virtualized rows render
            for _ in range(10):
                await page.mouse.wheel(0, 1200)
                await page.wait_for_timeout(250)
            await page.evaluate("window.scrollTo(0, 0)")
            await page.wait_for_timeout(400)

            # STEP A: Inspect all table/grid rows + React fiber props + img alt/src attributes
            dom_rows = await page.evaluate(
                """() => {
                    const results = [];
                    const candidates = Array.from(document.querySelectorAll('tr, [role="row"], div'));
                    const seenSyms = new Set();

                    for (const el of candidates) {
                        const imgs = Array.from(el.querySelectorAll('img'));
                        // A stock row has 1 stock icon + 1..15 circular broker logos (total 2..18 imgs)
                        if (imgs.length < 2 || imgs.length > 20) continue;

                        const text = (el.innerText || '').trim();
                        if (!text || text.length > 260) continue;

                        const lines = text.split(/\\n+/).map(s => s.trim()).filter(Boolean);
                        if (!lines.length) continue;

                        const symMatch = lines[0].match(/^([A-Z0-9]{2,8})$/);
                        if (!symMatch) continue;
                        const sym = symMatch[1];
                        if (seenSyms.has(sym)) continue;

                        let pickCount = null;
                        if (lines.length >= 2 && /^\\d{1,2}$/.test(lines[1])) {
                            pickCount = parseInt(lines[1], 10);
                        }

                        // Inspect React fiber / props and HTML attributes on each circular broker badge
                        const tooltipStrings = [];
                        const imgAlts = [];
                        for (const img of imgs) {
                            if (img.alt) imgAlts.push(img.alt);
                            let cur = img;
                            for (let d = 0; d < 4 && cur; d++) {
                                if (cur.title) tooltipStrings.push(cur.title);
                                const aria = cur.getAttribute && cur.getAttribute('aria-label');
                                if (aria) tooltipStrings.push(aria);

                                for (const k of Object.keys(cur)) {
                                    if (k.startsWith('__reactProps') || k.startsWith('__reactFiber')) {
                                        try {
                                            const raw = JSON.stringify(cur[k], (key, val) => {
                                                if (key === 'children' || key === 'stateNode' || key === 'return' || key === 'alternate' || key === 'sibling') {
                                                    return typeof val === 'string' ? val : undefined;
                                                }
                                                return val;
                                            });
                                            if (raw && (raw.includes('Target:') || raw.includes('Alpha Stock'))) {
                                                tooltipStrings.push(raw);
                                            }
                                        } catch (e) {}
                                    }
                                }
                                cur = cur.parentElement;
                            }
                        }

                        seenSyms.add(sym);
                        results.push({ sym, pickCount, imgCount: imgs.length, tooltipStrings, imgAlts });
                    }
                    return results;
                }"""
            )

            print(f"   Found {len(dom_rows)} stock rows on /broker-picks.")

            for row in dom_rows:
                sym = row["sym"]
                bt_from_props: list[dict] = []
                for blob in row.get("tooltipStrings", []):
                    for m in re.finditer(
                        r"([A-Za-z0-9&.\s-]{2,30}?)\s*[·•]\s*(Target\s*:?\s*(?:PKR|Rs\.?)\s*[\d,]+(?:\.\d+)?|Alpha\s+Stock)",
                        blob,
                        re.I,
                    ):
                        parsed = parse_tooltip_string(m.group(0))
                        if parsed:
                            bt_from_props.append(parsed)
                merge_row(sym, row.get("pickCount"), bt_from_props)

            # STEP B: Hover over every circular broker logo badge in rows still missing per-broker targets
            rows_needing_hover = [
                r["sym"]
                for r in dom_rows
                if len(collected.get(r["sym"], {}).get("broker_targets", [])) < (r.get("pickCount") or 1)
            ]

            if rows_needing_hover:
                print(f"   Hovering circular broker badges across {len(rows_needing_hover)} stocks to read tooltips...")
                row_locators = page.locator("tr, [role='row'], div")
                total_loc = await row_locators.count()

                visited_syms: set[str] = set()
                for idx in range(total_loc):
                    if len(visited_syms) >= len(rows_needing_hover):
                        break
                    el = row_locators.nth(idx)
                    try:
                        txt = await el.inner_text(timeout=200)
                    except Exception:
                        continue
                    if not txt or len(txt) > 260:
                        continue
                    first_line = txt.strip().splitlines()[0].strip() if txt.strip() else ""
                    if first_line not in rows_needing_hover or first_line in visited_syms:
                        continue

                    imgs = el.locator("img")
                    img_cnt = await imgs.count()
                    if img_cnt < 2 or img_cnt > 20:
                        continue

                    visited_syms.add(first_line)
                    await el.scroll_into_view_if_needed(timeout=1500)

                    hovered_targets: list[dict] = []
                    # Index 0 is usually the company logo on the left; indices 1..img_cnt-1 are the circular broker badges
                    for b_i in range(img_cnt):
                        badge = imgs.nth(b_i)
                        try:
                            await badge.hover(force=True, timeout=600)
                            await page.wait_for_timeout(85)

                            tip_text = await page.evaluate(
                                """() => {
                                    const selectors = [
                                        '[role="tooltip"]',
                                        '[data-radix-popper-content-wrapper]',
                                        '[data-state="open"]',
                                        'div'
                                    ];
                                    for (const sel of selectors) {
                                        const nodes = document.querySelectorAll(sel);
                                        for (let i = nodes.length - 1; i >= 0; i--) {
                                            const t = (nodes[i].innerText || '').trim();
                                            if (t.length > 4 && t.length < 90 && (t.includes('Target:') || t.includes('Alpha Stock'))) {
                                                return t;
                                            }
                                        }
                                    }
                                    return '';
                                }"""
                            )
                            if tip_text:
                                parsed = parse_tooltip_string(tip_text)
                                if parsed:
                                    hovered_targets.append(parsed)
                        except Exception:
                            continue

                    if hovered_targets:
                        merge_row(first_line, None, hovered_targets)

        finally:
            await browser.close()

    return collected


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
    t0 = time.time()
    print("[Broker Picks] Scraping TickerAnalysts with per-broker target attribution...")
    total_brokers = 15
    clerk_auth = mint_clerk_session()

    picks = asyncio.run(scrape_with_playwright(clerk_auth, total_brokers)) if async_playwright else {}

    consensus_path = "data/consensus_estimates.json"
    consensus_data = load_json_safe(consensus_path, {"estimates": {}})
    estimates = consensus_data.get("estimates")
    if not isinstance(estimates, dict):
        estimates = {}

    # Load latest live PSX daily prices to compute accurate implied_upside_pct
    spot_prices: dict[str, float] = {}
    daily_prices_path = "data/psx_daily_prices.json"
    if os.path.exists(daily_prices_path):
        try:
            with open(daily_prices_path, "r", encoding="utf-8") as f:
                dp_doc = json.load(f)
            for s, info in (dp_doc.get("stocks") or {}).items():
                if isinstance(info, dict):
                    px = info.get("close") or info.get("last") or info.get("current")
                    if isinstance(px, (int, float)) and px > 0:
                        spot_prices[str(s).upper()] = float(px)
        except Exception as exc:
            print(f"[broker_picks] Warning: could not load {daily_prices_path}: {exc}")

    now_iso = datetime.now(timezone.utc).isoformat()
    updated_count = 0

    for sym, item in picks.items():
        cnt = item.get("broker_picks_count")
        bt_list = item.get("broker_targets") or []
        fallback_tp = item.get("fallback_tp")
        if not cnt and not bt_list and not fallback_tp:
            continue

        existing = estimates.get(sym, {})
        merged_bt = merge_broker_target_list(existing.get("broker_targets", []), bt_list)
        valid_tps = [x["target_price_pkr"] for x in merged_bt if isinstance(x.get("target_price_pkr"), (int, float))]

        final_tp = (
            round(sum(valid_tps) / len(valid_tps), 2)
            if valid_tps
            else (fallback_tp or existing.get("target_price_pkr"))
        )
        final_cnt = cnt or (len(merged_bt) if merged_bt else existing.get("broker_picks_count"))

        spot_px = spot_prices.get(sym.upper())
        implied_upside = None
        if isinstance(final_tp, (int, float)) and final_tp > 0 and spot_px and spot_px > 0:
            raw_up = round(((final_tp - spot_px) / spot_px) * 100.0, 2)
            # Guard against pre-split or misparsed broker targets outside [-75%, +250%]
            if -75.0 <= raw_up <= 250.0:
                implied_upside = raw_up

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
            "spot_price_pkr": round(spot_px, 2) if spot_px else existing.get("spot_price_pkr"),
            "implied_upside_pct": implied_upside,
            "eps_fy1_pkr": existing.get("eps_fy1_pkr"),
            "eps_fy2_pkr": existing.get("eps_fy2_pkr"),
            "broker_picks_count": final_cnt,
            "total_brokers": total_brokers,
            "broker_targets": merged_bt,
            "updated_at_utc": now_iso,
        }
        updated_count += 1

    # Also backfill implied_upside_pct for all existing estimates using fresh spot prices
    upsides: list[float] = []
    for sym, rec in estimates.items():
        if not isinstance(rec, dict):
            continue
        tp = rec.get("target_price_pkr")
        spot_px = spot_prices.get(sym.upper())
        if isinstance(tp, (int, float)) and tp > 0 and spot_px and spot_px > 0:
            up = round(((tp - spot_px) / spot_px) * 100.0, 2)
            rec["spot_price_pkr"] = round(spot_px, 2)
            if -75.0 <= up <= 250.0:
                rec["implied_upside_pct"] = up
                upsides.append(up)
            else:
                rec["implied_upside_pct"] = None

    consensus_data["updated_at_utc"] = now_iso
    consensus_data["kse100_broker_target_index"] = consensus_data.get("kse100_broker_target_index") or 210200
    consensus_data["broker_houses_surveyed"] = total_brokers
    consensus_data["covered_symbols"] = len(estimates)
    if upsides:
        consensus_data["avg_implied_upside_pct"] = round(sum(upsides) / len(upsides), 2)
    consensus_data["estimates"] = dict(sorted(estimates.items()))

    atomic_write_json(consensus_path, consensus_data)
    print(
        f"Done in {time.time() - t0:.1f}s! Merged {updated_count} TickerAnalysts stocks into {consensus_path} "
        f"(Total Covered: {len(estimates)}, Upside Computed: {len(upsides)})."
    )


if __name__ == "__main__":
    main()

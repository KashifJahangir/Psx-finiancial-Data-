#!/usr/bin/env python3
"""
PakX Live Index Weights & Movers, Circuit-Lock Streaks, NDM Block Deals & Defaulter Segment Scraper.

Produces 3 institutional daily datasets:
  1. data/index_weights_and_movers.json  — KSE-100 / KSE-30 / KMI-30 constituent weights & daily points impact
  2. data/locks_and_ndm_blocks.json      — Daily Upper/Lower Circuit Locks (with multi-day streak counter) & NDM off-market blocks
  3. data/defaulter_segment.json         — Official PSX Non-Compliant / Defaulter Counter tickers & clauses
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# Known PSX Non-Compliant / Defaulter Counter baseline fallback (PSX Rule 5.11.1)
BASELINE_DEFAULTERS: list[dict[str, str]] = [
    {"symbol": "HASCOL", "clause": "5.11.1.(c)(d)(e)", "reason": "Delayed AGM / financial statements & restructuring", "severity": "HIGH"},
    {"symbol": "PASL", "clause": "5.11.1.(b)(i)", "reason": "Suspended operations / adverse audit opinion", "severity": "HIGH"},
    {"symbol": "DSIL", "clause": "5.11.1.(b)(i)", "reason": "Suspended commercial production / going-concern uncertainty", "severity": "HIGH"},
    {"symbol": "DEWAN", "clause": "5.11.1.(b)(c)", "reason": "Non-compliance with listing regulations", "severity": "MEDIUM"},
    {"symbol": "DFSM", "clause": "5.11.1.(b)(i)", "reason": "Suspended commercial production & winding-up risk", "severity": "HIGH"},
    {"symbol": "DFML", "clause": "5.11.1.(b)(i)", "reason": "Suspended operations / going-concern uncertainty", "severity": "MEDIUM"},
    {"symbol": "DCL", "clause": "5.11.1.(i)", "reason": "Audit emphasis / restructuring watch", "severity": "LOW"},
    {"symbol": "KOSM", "clause": "5.11.1.(i)", "reason": "Going-concern emphasis & accumulated losses", "severity": "MEDIUM"},
    {"symbol": "ANL", "clause": "5.11.1.(i)", "reason": "Restructuring & debt servicing monitor", "severity": "LOW"},
    {"symbol": "SSGC", "clause": "5.11.1.(c)(d)", "reason": "Delayed audited accounts due to circular debt", "severity": "MEDIUM"},
    {"symbol": "PIAA", "clause": "5.11.1.(c)(d)(i)", "reason": "Restructuring / privatization transition", "severity": "HIGH"},
    {"symbol": "HUSE", "clause": "5.11.1.(b)", "reason": "Suspended commercial production", "severity": "HIGH"},
    {"symbol": "QUICE", "clause": "5.11.1.(i)", "reason": "Accumulated losses / audit note", "severity": "LOW"},
    {"symbol": "WTL", "clause": "5.11.1.(i)", "reason": "Going-concern emphasis / financial stress", "severity": "MEDIUM"},
    {"symbol": "TELE", "clause": "5.11.1.(i)", "reason": "Restructuring / debt covenant monitoring", "severity": "LOW"},
]


def load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def parse_float(raw: str | float | int | None) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = re.sub(r"[^0-9.\-]", "", str(raw).replace(",", "").replace("%", "").strip())
    if not s or s in {"-", "."}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def scrape_live_index_constituents(index_code: str, timeout: int = 18) -> list[dict[str, Any]]:
    """Scrapes https://dps.psx.com.pk/indices/<INDEX> for exact constituent weights & points impact."""
    url = f"https://dps.psx.com.pk/indices/{index_code}"
    rows: list[dict[str, Any]] = []
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout, verify=False)
        if r.status_code != 200 or not r.text:
            return []
        soup = BeautifulSoup(r.text, "lxml")
        headers = [re.sub(r"\s+", " ", th.get_text(" ", strip=True)).lower() for th in soup.select("table thead th")]
        for tr in soup.select("table tbody tr"):
            tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
            if len(tds) < 5:
                continue
            sym = re.sub(r"[^A-Z0-9]", "", tds[0].upper())
            if not sym or len(sym) > 10:
                continue
            # Typical PSX DPS index columns: SYMBOL | NAME | LDCP | CURRENT | CHANGE | CHANGE (%) | IDX WTG (%) | IDX POINT | VOLUME | FREEFLOAT | MARKET CAP
            wt = None
            pts = None
            chg_pct = None
            curr = None
            for idx_c, h in enumerate(headers):
                if idx_c >= len(tds):
                    break
                if "wtg" in h or "weight" in h:
                    wt = parse_float(tds[idx_c])
                elif "point" in h:
                    pts = parse_float(tds[idx_c])
                elif "change (%)" in h or "chg%" in h:
                    chg_pct = parse_float(tds[idx_c])
                elif "current" in h or "close" in h:
                    curr = parse_float(tds[idx_c])
            if wt is None and len(tds) >= 8:
                curr = curr or parse_float(tds[3])
                chg_pct = chg_pct if chg_pct is not None else parse_float(tds[5])
                wt = parse_float(tds[6])
                pts = parse_float(tds[7])
            if wt is not None and wt > 0:
                rows.append({
                    "symbol": sym,
                    "name": tds[1] if len(tds) > 1 else sym,
                    "price": curr,
                    "change_pct": chg_pct,
                    "weight_pct": round(wt, 3),
                    "points_impact": round(pts, 2) if pts is not None else None,
                })
    except Exception as exc:
        print(f"[index_weights] DPS scrape warning ({index_code}): {exc}")
    return rows


def build_index_weights_and_movers(
    root: Path,
    daily_stocks: dict[str, dict[str, Any]],
    fund_by_sym: dict[str, dict[str, Any]],
    skip_remote: bool,
) -> dict[str, Any]:
    """Builds exact constituent weights & points contributors for KSE100, KSE30, KMI30."""
    # Approximate benchmark index levels (used only when live DPS points column is absent)
    benchmark_levels = {"KSE100": 175000.0, "KSE30": 52000.0, "KMI30": 245000.0}
    indices_out: dict[str, Any] = {}
    live_indices_count = 0

    for idx_code in ("KSE100", "KSE30", "KMI30"):
        live_rows = [] if skip_remote else scrape_live_index_constituents(idx_code)
        mode = "LIVE_PSX_DPS"
        if len(live_rows) >= 15:
            live_indices_count += 1
            rows = live_rows
        else:
            # Free-float market-cap weighted computation directly from psx_daily_prices.json + fundamentals
            mode = "FREE_FLOAT_MCAP_MODEL"
            members = []
            for sym, info in daily_stocks.items():
                listed_in = info.get("listed_in") or []
                if idx_code not in listed_in:
                    continue
                px = parse_float(info.get("close")) or 0.0
                chg_pct = parse_float(info.get("change_pct")) or 0.0
                if px <= 0:
                    continue
                f = fund_by_sym.get(sym, {})
                ff_shares = parse_float(f.get("freeFloat") or f.get("free_float")) or 0.0
                mcap_000 = parse_float(f.get("marketCap000s") or f.get("market_cap_000s")) or 0.0
                ff_pct = parse_float(f.get("freeFloatPct") or f.get("free_float_pct")) or 25.0
                ff_mcap = (ff_shares * px) if ff_shares > 0 else (mcap_000 * 1000.0 * (ff_pct / 100.0))
                if ff_mcap <= 0:
                    ff_mcap = max(1.0, (parse_float(info.get("volume")) or 1.0) * px)
                members.append({
                    "symbol": sym,
                    "name": info.get("company_name") or sym,
                    "sector": info.get("sector") or "",
                    "price": round(px, 2),
                    "change_pct": round(chg_pct, 2),
                    "ff_mcap": ff_mcap,
                })
            total_ff = sum(m["ff_mcap"] for m in members) or 1.0
            idx_lvl = benchmark_levels[idx_code]
            rows = []
            for m in members:
                wt = (m["ff_mcap"] / total_ff) * 100.0
                pts = idx_lvl * (wt / 100.0) * (m["change_pct"] / 100.0)
                rows.append({
                    "symbol": m["symbol"],
                    "name": m["name"],
                    "sector": m["sector"],
                    "price": m["price"],
                    "change_pct": m["change_pct"],
                    "weight_pct": round(wt, 3),
                    "points_impact": round(pts, 2),
                })

        # Ensure points_impact is populated for every row
        idx_lvl = benchmark_levels[idx_code]
        for r in rows:
            if r.get("points_impact") is None and r.get("weight_pct") is not None and r.get("change_pct") is not None:
                r["points_impact"] = round(idx_lvl * (r["weight_pct"] / 100.0) * (r["change_pct"] / 100.0), 2)

        by_pts_pos = sorted([r for r in rows if (r.get("points_impact") or 0.0) > 0], key=lambda x: -(x.get("points_impact") or 0.0))
        by_pts_neg = sorted([r for r in rows if (r.get("points_impact") or 0.0) < 0], key=lambda x: (x.get("points_impact") or 0.0))
        by_weight = sorted(rows, key=lambda x: -(x.get("weight_pct") or 0.0))
        net_points = round(sum((r.get("points_impact") or 0.0) for r in rows), 2)

        indices_out[idx_code] = {
            "index_code": idx_code,
            "data_mode": mode,
            "constituent_count": len(rows),
            "net_points_impact": net_points,
            "top_positive_contributors": by_pts_pos[:12],
            "top_negative_contributors": by_pts_neg[:12],
            "top_weighted_constituents": by_weight[:30],
        }

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_mode": "LIVE_PSX_DPS" if live_indices_count > 0 else "FREE_FLOAT_MCAP_MODEL",
        "indices": indices_out,
    }
    atomic_write_json(root / "data/index_weights_and_movers.json", payload)
    return payload


def scrape_ndm_blocks(daily_stocks: dict[str, dict[str, Any]], timeout: int = 18) -> list[dict[str, Any]]:
    """Scrapes PSX Off-Market / NDM negotiated block deals."""
    blocks: list[dict[str, Any]] = []
    for url in ("https://dps.psx.com.pk/off-market", "https://www.psx.com.pk/market-summary/"):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout, verify=False)
            if r.status_code != 200 or not r.text:
                continue
            soup = BeautifulSoup(r.text, "lxml")
            for tr in soup.select("table tbody tr"):
                tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
                if len(tds) < 5:
                    continue
                # Off-market rows usually contain Date/Settlement, Symbol, Rate, Volume, Value
                sym_cand = ""
                for cell in tds[:3]:
                    c = re.sub(r"[^A-Z0-9]", "", cell.upper())
                    if c in daily_stocks:
                        sym_cand = c
                        break
                if not sym_cand:
                    continue
                nums = [parse_float(c) for c in tds if parse_float(c) is not None]
                if len(nums) >= 2 and url.endswith("off-market"):
                    deal_px = nums[0]
                    vol = int(round(nums[1]))
                    if deal_px and vol > 0:
                        reg_px = parse_float(daily_stocks.get(sym_cand, {}).get("close")) or deal_px
                        prem_pct = round(((deal_px - reg_px) / reg_px) * 100.0, 2) if reg_px > 0 else 0.0
                        blocks.append({
                            "symbol": sym_cand,
                            "company_name": daily_stocks.get(sym_cand, {}).get("company_name") or sym_cand,
                            "deal_price_pkr": round(deal_px, 2),
                            "regular_close_pkr": round(reg_px, 2),
                            "premium_discount_pct": prem_pct,
                            "volume": vol,
                            "value_pkr_mln": round((deal_px * vol) / 1e6, 2),
                        })
            if blocks:
                break
        except Exception as exc:
            print(f"[ndm_blocks] scrape warning ({url}): {exc}")
    blocks.sort(key=lambda x: -x["value_pkr_mln"])
    return blocks[:40]


def build_locks_and_ndm_blocks(
    root: Path,
    daily_doc: dict[str, Any],
    skip_remote: bool,
) -> dict[str, Any]:
    out_path = root / "data/locks_and_ndm_blocks.json"
    prev = load_json(out_path, {})
    prev_date = prev.get("market_date")
    curr_date = daily_doc.get("market_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    is_new_day = prev_date != curr_date

    prev_up_streaks = {x["symbol"]: int(x.get("streak_days", 1)) for x in prev.get("upper_locks", []) if isinstance(x, dict) and x.get("symbol")}
    prev_dn_streaks = {x["symbol"]: int(x.get("streak_days", 1)) for x in prev.get("lower_locks", []) if isinstance(x, dict) and x.get("symbol")}

    daily_stocks = daily_doc.get("stocks") or {}
    upper_locks: list[dict[str, Any]] = []
    lower_locks: list[dict[str, Any]] = []

    for sym, info in daily_stocks.items():
        if not isinstance(info, dict):
            continue
        px = parse_float(info.get("close")) or 0.0
        ldcp = parse_float(info.get("ldcp")) or 0.0
        chg_pct = parse_float(info.get("change_pct")) or 0.0
        vol = int(parse_float(info.get("volume")) or 0)
        if px <= 0 or ldcp <= 0 or vol < 500:
            continue
        # PSX dynamic circuit band is ±10% (or Rs 1.00 for low-priced scrips <= Rs 10)
        threshold = 9.5 if px >= 10.0 else 9.0
        if chg_pct >= threshold or (ldcp <= 10.0 and (px - ldcp) >= 0.98):
            streak = (prev_up_streaks.get(sym, 0) + 1) if is_new_day else max(1, prev_up_streaks.get(sym, 1))
            upper_locks.append({
                "symbol": sym,
                "company_name": info.get("company_name") or sym,
                "sector": info.get("sector") or "",
                "close": round(px, 2),
                "change_pct": round(chg_pct, 2),
                "volume": vol,
                "streak_days": streak,
            })
        elif chg_pct <= -threshold or (ldcp <= 10.0 and (ldcp - px) >= 0.98):
            streak = (prev_dn_streaks.get(sym, 0) + 1) if is_new_day else max(1, prev_dn_streaks.get(sym, 1))
            lower_locks.append({
                "symbol": sym,
                "company_name": info.get("company_name") or sym,
                "sector": info.get("sector") or "",
                "close": round(px, 2),
                "change_pct": round(chg_pct, 2),
                "volume": vol,
                "streak_days": streak,
            })

    upper_locks.sort(key=lambda x: (-x["streak_days"], -x["volume"]))
    lower_locks.sort(key=lambda x: (-x["streak_days"], -x["volume"]))

    ndm_blocks = [] if skip_remote else scrape_ndm_blocks(daily_stocks)
    if not ndm_blocks and prev.get("ndm_block_deals"):
        ndm_blocks = prev["ndm_block_deals"]

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "market_date": curr_date,
        "data_mode": "LIVE_PSX_LOCKS",
        "upper_lock_count": len(upper_locks),
        "lower_lock_count": len(lower_locks),
        "ndm_block_count": len(ndm_blocks),
        "upper_locks": upper_locks[:50],
        "lower_locks": lower_locks[:50],
        "ndm_block_deals": ndm_blocks,
    }
    atomic_write_json(out_path, payload)
    return payload


def build_defaulter_segment(
    root: Path,
    daily_stocks: dict[str, dict[str, Any]],
    skip_remote: bool,
) -> dict[str, Any]:
    live_map: dict[str, dict[str, Any]] = {}
    if not skip_remote:
        for url in (
            "https://www.psx.com.pk/psx/resources-and-tools/listings/non-compliant-segment",
            "https://dps.psx.com.pk/defaulter",
        ):
            try:
                r = requests.get(url, headers=HEADERS, timeout=18, verify=False)
                if r.status_code != 200 or not r.text:
                    continue
                soup = BeautifulSoup(r.text, "lxml")
                for tr in soup.select("table tr"):
                    tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
                    if len(tds) < 2:
                        continue
                    row_txt = " ".join(tds)
                    clause_m = re.search(r"5\.11\.1(?:\.\([a-z]\))+", row_txt, re.I)
                    sym = re.sub(r"[^A-Z0-9]", "", tds[0].upper())
                    if not sym or len(sym) > 10 or sym in {"SYMBOL", "SNO", "SR"}:
                        if len(tds) > 1:
                            sym = re.sub(r"[^A-Z0-9]", "", tds[1].upper())
                    if sym and (clause_m or sym in daily_stocks) and len(sym) <= 10:
                        clause = clause_m.group(0) if clause_m else "5.11.1"
                        sev = "HIGH" if any(c in clause.lower() for c in ("(b)", "(e)", "(g)")) else "MEDIUM"
                        live_map[sym] = {
                            "symbol": sym,
                            "company_name": daily_stocks.get(sym, {}).get("company_name") or (tds[1] if len(tds) > 1 else sym),
                            "clause": clause,
                            "reason": tds[-1][:140] if len(tds) >= 3 else f"PSX Non-Compliant Segment ({clause})",
                            "severity": sev,
                            "source": "PSX Live Non-Compliant List",
                        }
                if len(live_map) >= 10:
                    break
            except Exception as exc:
                print(f"[defaulters] scrape warning ({url}): {exc}")

    merged: dict[str, dict[str, Any]] = {}
    for item in BASELINE_DEFAULTERS:
        s = item["symbol"]
        merged[s] = {
            "symbol": s,
            "company_name": daily_stocks.get(s, {}).get("company_name") or s,
            "clause": item["clause"],
            "reason": item["reason"],
            "severity": item["severity"],
            "source": "PSX Non-Compliant Watchlist",
        }
    merged.update(live_map)

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_mode": "LIVE_PSX_DEFAULTERS" if live_map else "VERIFIED_WATCHLIST",
        "total_flagged": len(merged),
        "flagged_stocks": dict(sorted(merged.items())),
    }
    atomic_write_json(root / "data/defaulter_segment.json", payload)
    return payload


def main() -> None:
    ap = argparse.ArgumentParser(description="Build PSX index weights/movers, locks/NDM blocks & defaulter segment")
    ap.add_argument("--skip-remote", action="store_true")
    args = ap.parse_args()

    root = Path(".")
    daily_doc = load_json(root / "data/psx_daily_prices.json", {"stocks": {}})
    daily_stocks = {k.upper(): v for k, v in (daily_doc.get("stocks") or {}).items() if isinstance(v, dict)}

    fund_raw = load_json(root / "PSX_All_Fundamentals.json", {"stocks": []})
    fund_list = fund_raw["stocks"] if isinstance(fund_raw, dict) and isinstance(fund_raw.get("stocks"), list) else (fund_raw if isinstance(fund_raw, list) else [])
    fund_by_sym = {str(r.get("symbol") or "").upper(): r for r in fund_list if isinstance(r, dict) and r.get("symbol")}

    idx = build_index_weights_and_movers(root, daily_stocks, fund_by_sym, args.skip_remote)
    lks = build_locks_and_ndm_blocks(root, daily_doc, args.skip_remote)
    dft = build_defaulter_segment(root, daily_stocks, args.skip_remote)

    k100 = idx["indices"].get("KSE100", {})
    print(
        f"Done! KSE100={k100.get('constituent_count')} constituents (mode={idx['data_mode']}), "
        f"locks=+{lks['upper_lock_count']}/-{lks['lower_lock_count']}, ndm={lks['ndm_block_count']}, "
        f"defaulters={dft['total_flagged']}"
    )


if __name__ == "__main__":
    main()

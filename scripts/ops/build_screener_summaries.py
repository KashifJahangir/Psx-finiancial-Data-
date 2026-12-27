#!/usr/bin/env python3
"""
PakX Pre-Computed Lightweight Mobile Screener Summary Builder (<2s).

Transforms multi-megabyte annual-report extractor outputs into compact (<150 KB)
pre-calculated index JSONs inside `data/summaries/` for instant O(1) mobile
screening in PakX:
  1. data/summaries/investment_book_summary.json  — Hidden Assets / Investments-to-MCap %
  2. data/summaries/revenue_mix_summary.json      — Export % / FX-Hedge & Top Segment Concentration
  3. data/summaries/conglomerate_groups.json      — PSX Conglomerate Group Explorer & Group MCap
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EXPORT_SEG_RE = re.compile(
    r"\b(export|exports|international|foreign|overseas|north\s+america|europe|middle\s+east|"
    r"usa|u\.s\.a\.?|united\s+states|united\s+kingdom|\buk\b|uae|mena|apac|asia\s+pacific|"
    r"rest\s+of\s+the\s+world|outside\s+pakistan|indirect\s+export)\b",
    re.I,
)
DOMESTIC_SEG_RE = re.compile(r"\b(local|domestic|pakistan|inland)\b", re.I)
FIN_SECTOR_RE = re.compile(r"\b(bank|insurance|modaraba|leasing|investment|mutual|nbfc|broker|financial)\b", re.I)

CONGLOMERATE_RULES: list[tuple[str, list[str], list[str]]] = [
    ("Fauji Group", ["FFC", "FCCL", "FFL", "FCL", "AKBL", "MPCL", "MARI"], ["fauji foundation", "fauji fertilizer"]),
    ("Engro / Dawood Group", ["ENGROH", "ENGRO", "EFERT", "EPCL", "EPQL", "FCEPL", "DAWH", "CYAN"], ["engro", "dawood hercules", "dawood corporation"]),
    ("Lucky / Yunus Brothers Group", ["LUCK", "LCI", "GADT", "YTML"], ["yunus brothers", "lucky cement", "ybg"]),
    ("Nishat Group", ["NML", "DGKC", "MCB", "NCPL", "NPL", "PKGP", "LPL", "AICL", "PAKOXY"], ["nishat", "mansha"]),
    ("Packages Group", ["PKGS", "TRIPF", "IGIL", "IGIHL", "NESTLE"], ["packages limited", "packages group", "babur ali"]),
    ("Arif Habib Group", ["AHCL", "AHL", "POWER", "ASL", "FFBL", "FATIMA", "PAEL"], ["arif habib"]),
    ("Attock Group", ["POL", "ATRL", "APL", "ACPL", "NRL"], ["attock oil", "attock group", "pharaon"]),
    ("Ghulam Faruque Group", ["CHCC", "CPPL", "MIRKS", "GFIL", "UNI"], ["ghulam faruque", "cherat"]),
    ("Bestway Group", ["BWCL", "UBL"], ["bestway"]),
    ("JS Group", ["JSCL", "JSBL", "JSIL", "JSGCL", "EFUG", "EFUL"], ["jahangir siddiqui", "js group"]),
    ("House of Habib", ["INDU", "BAHL", "THALL", "AGIL", "SHBB"], ["house of habib", "habib group"]),
    ("Atlas Group", ["ATBA", "HCAR", "ATLH", "AICL", "ATIL"], ["atlas group", "shirazi"]),
    ("Crescent Group", ["CSAP", "CTM", "CCM", "CFL", "PIL"], ["crescent"]),
    ("Lakson Group", ["COLG", "CEPB", "CLOVER", "MERIT", "CLOV"], ["lakson"]),
]


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def unit_multiplier_to_pkr_mln(unit_str: str | None) -> float:
    u = (unit_str or "").lower()
    if "billion" in u or "bln" in u:
        return 1000.0
    if "million" in u or "mln" in u or "mn" in u:
        return 1.0
    if "thousand" in u or "000" in u:
        return 0.001
    # Exact Rupees
    return 1e-6


def load_market_meta(root: Path) -> dict[str, dict[str, Any]]:
    meta: dict[str, dict[str, Any]] = {}
    fund_p = root / "PSX_All_Fundamentals.json"
    if fund_p.exists():
        raw = json.loads(fund_p.read_text(encoding="utf-8"))
        stocks = raw["stocks"] if isinstance(raw, dict) and isinstance(raw.get("stocks"), list) else (raw if isinstance(raw, list) else [])
        for rec in stocks:
            if not isinstance(rec, dict):
                continue
            sym = str(rec.get("symbol") or "").upper()
            if not sym:
                continue
            sa = rec.get("saCompany") or rec.get("sa_company") or {}
            sector = str(rec.get("sector") or (sa.get("Sector") if isinstance(sa, dict) else "") or "")
            mcap_000 = rec.get("marketCap000s") or rec.get("market_cap_000s") or 0
            total_shares = rec.get("totalShares") or rec.get("total_shares") or 0
            meta[sym] = {
                "symbol": sym,
                "name": str(rec.get("name") or sym),
                "sector": sector,
                "market_cap_pkr_mln": round(float(mcap_000) / 1000.0, 2) if isinstance(mcap_000, (int, float)) and mcap_000 > 0 else None,
                "total_shares": float(total_shares) if isinstance(total_shares, (int, float)) and total_shares > 0 else None,
            }

    dp_p = root / "data/psx_daily_prices.json"
    if dp_p.exists():
        dp = json.loads(dp_p.read_text(encoding="utf-8"))
        for sym_k, info in (dp.get("stocks") or {}).items():
            if not isinstance(info, dict):
                continue
            sym = sym_k.upper()
            px = info.get("close")
            entry = meta.setdefault(sym, {"symbol": sym, "name": info.get("company_name") or sym, "sector": info.get("sector") or ""})
            if isinstance(px, (int, float)) and px > 0:
                entry["spot_price_pkr"] = round(float(px), 2)
                if entry.get("total_shares") and not entry.get("market_cap_pkr_mln"):
                    entry["market_cap_pkr_mln"] = round((entry["total_shares"] * float(px)) / 1e6, 2)
            if not entry.get("sector") and info.get("sector"):
                entry["sector"] = str(info["sector"])
    return meta


def build_investment_book_summary(root: Path, market_meta: dict[str, dict[str, Any]]) -> dict[str, Any]:
    src = root / "output/psx_investments_portfolio.json"
    if not src.exists():
        return {}
    doc = json.loads(src.read_text(encoding="utf-8"))
    stocks = doc.get("stocks") or {}

    items: list[dict[str, Any]] = []
    for sym, wrapper in stocks.items():
        if not isinstance(wrapper, dict) or wrapper.get("status") != "completed":
            continue
        data = wrapper.get("data")
        if not isinstance(data, dict):
            continue
        mult = unit_multiplier_to_pkr_mln(data.get("currency_unit"))
        lt_raw = data.get("total_long_term_value") or 0
        st_raw = data.get("total_short_term_value") or 0
        lt_mln = round(float(lt_raw) * mult, 2) if isinstance(lt_raw, (int, float)) else 0.0
        st_mln = round(float(st_raw) * mult, 2) if isinstance(st_raw, (int, float)) else 0.0
        total_mln = round(lt_mln + st_mln, 2)
        if total_mln <= 0:
            continue

        all_holdings = (data.get("long_term_investments") or []) + (data.get("short_term_investments") or [])
        parsed_h = []
        for h in all_holdings:
            if not isinstance(h, dict):
                continue
            val = h.get("carrying_or_market_value")
            if isinstance(val, (int, float)) and val > 0:
                parsed_h.append({
                    "name": str(h.get("investee_name") or "Unknown")[:60],
                    "psx_symbol": h.get("psx_symbol"),
                    "category": h.get("category") or "investment",
                    "value_pkr_mln": round(float(val) * mult, 2),
                })
        parsed_h.sort(key=lambda x: -x["value_pkr_mln"])

        m = market_meta.get(sym.upper(), {})
        mcap = m.get("market_cap_pkr_mln")
        sector = m.get("sector") or ""
        is_fin = bool(FIN_SECTOR_RE.search(sector))
        inv_to_mcap = None
        if isinstance(mcap, (int, float)) and mcap > 10.0:
            ratio = round((total_mln / mcap) * 100.0, 2)
            # Filter out unit-mismatch glitches (> 5000% on non-financials)
            if ratio <= 5000.0:
                inv_to_mcap = ratio

        items.append({
            "symbol": sym.upper(),
            "company_name": data.get("company_name") or m.get("name") or sym.upper(),
            "sector": sector,
            "is_financial_sector": is_fin,
            "period_label": data.get("period_label") or "",
            "spot_price_pkr": m.get("spot_price_pkr"),
            "market_cap_pkr_mln": mcap,
            "long_term_inv_pkr_mln": lt_mln,
            "short_term_inv_pkr_mln": st_mln,
            "total_investments_pkr_mln": total_mln,
            "investments_to_mcap_pct": inv_to_mcap,
            "is_hidden_asset_candidate": bool((not is_fin) and inv_to_mcap is not None and inv_to_mcap >= 25.0),
            "holdings_count": len(parsed_h),
            "top_holdings": parsed_h[:3],
        })

    items.sort(key=lambda x: (-(x["investments_to_mcap_pct"] or -1.0), -x["total_investments_pkr_mln"]))
    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_companies": len(items),
        "hidden_asset_candidates": sum(1 for x in items if x["is_hidden_asset_candidate"]),
        "items": items,
    }
    atomic_write_json(root / "data/summaries/investment_book_summary.json", payload)
    return payload


def build_revenue_mix_summary(root: Path, market_meta: dict[str, dict[str, Any]]) -> dict[str, Any]:
    src = root / "output/psx_revenue_breakdowns.json"
    if not src.exists():
        return {}
    doc = json.loads(src.read_text(encoding="utf-8"))
    stocks = doc.get("stocks") or {}

    items: list[dict[str, Any]] = []
    for sym, wrapper in stocks.items():
        if not isinstance(wrapper, dict):
            continue
        data = wrapper.get("data")
        if not isinstance(data, dict):
            continue
        segs = data.get("segments") or []
        if not segs:
            continue
        net_rev = data.get("official_net_revenue_pkr_mn")
        valid_segs = [s for s in segs if isinstance(s, dict) and isinstance(s.get("share_pct"), (int, float))]
        if not valid_segs:
            continue
        valid_segs.sort(key=lambda x: -(x.get("share_pct") or 0.0))
        top = valid_segs[0]

        export_pct = 0.0
        domestic_pct = 0.0
        for s in valid_segs:
            sname = str(s.get("name") or "")
            spct = float(s.get("share_pct") or 0.0)
            if EXPORT_SEG_RE.search(sname):
                export_pct += spct
            elif DOMESTIC_SEG_RE.search(sname):
                domestic_pct += spct

        export_pct = round(min(100.0, export_pct), 2)
        if domestic_pct == 0.0 and export_pct > 0.0:
            domestic_pct = round(max(0.0, 100.0 - export_pct), 2)
        else:
            domestic_pct = round(min(100.0, domestic_pct), 2)

        fx_tier = (
            "PURE_EXPORTER" if export_pct >= 70.0
            else "STRONG_EXPORTER" if export_pct >= 40.0
            else "MIXED_FX" if export_pct >= 15.0
            else "DOMESTIC"
        )

        m = market_meta.get(sym.upper(), {})
        items.append({
            "symbol": sym.upper(),
            "company_name": data.get("company_name") or m.get("name") or sym.upper(),
            "sector": m.get("sector") or data.get("sector_template") or "",
            "period_label": data.get("period_label") or "",
            "spot_price_pkr": m.get("spot_price_pkr"),
            "official_net_revenue_pkr_mln": round(float(net_rev), 2) if isinstance(net_rev, (int, float)) else None,
            "segment_count": len(valid_segs),
            "top_segment_name": str(top.get("name") or "")[:60],
            "top_segment_pct": round(float(top.get("share_pct") or 0.0), 2),
            "export_pct": export_pct,
            "domestic_pct": domestic_pct,
            "fx_hedge_tier": fx_tier,
        })

    items.sort(key=lambda x: (-x["export_pct"], -(x["official_net_revenue_pkr_mln"] or 0.0)))
    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_companies": len(items),
        "exporter_count": sum(1 for x in items if x["export_pct"] >= 15.0),
        "items": items,
    }
    atomic_write_json(root / "data/summaries/revenue_mix_summary.json", payload)
    return payload


def build_conglomerate_groups(root: Path, market_meta: dict[str, dict[str, Any]]) -> dict[str, Any]:
    src = root / "output/psx_corporate_graph.json"
    if not src.exists():
        return {}
    doc = json.loads(src.read_text(encoding="utf-8"))
    stocks = doc.get("stocks") or {}

    groups: dict[str, dict[str, Any]] = {}
    for gname, seed_syms, _ in CONGLOMERATE_RULES:
        groups[gname] = {
            "group_name": gname,
            "member_symbols": set(),
            "total_subsidiaries": 0,
            "total_associates": 0,
        }

    for sym, wrapper in stocks.items():
        if not isinstance(wrapper, dict) or wrapper.get("status") != "completed":
            continue
        data = wrapper.get("data")
        if not isinstance(data, dict):
            continue
        sym_u = sym.upper()
        parent = str(data.get("parent_company") or "").lower()
        comp = str(data.get("company_name") or "").lower()
        subs = data.get("subsidiaries") or []
        assocs = data.get("associates") or []

        for gname, seed_syms, keywords in CONGLOMERATE_RULES:
            if sym_u in seed_syms or any(kw in parent or kw in comp for kw in keywords):
                g = groups[gname]
                g["member_symbols"].add(sym_u)
                g["total_subsidiaries"] += len(subs)
                g["total_associates"] += len(assocs)
                break

    # Ensure well-known listed flagship tickers present in market_meta are included even if graph pending
    for gname, seed_syms, _ in CONGLOMERATE_RULES:
        for s in seed_syms:
            if s in market_meta:
                groups[gname]["member_symbols"].add(s)

    out_groups = []
    for gname, g in groups.items():
        members = sorted(g["member_symbols"])
        if len(members) < 2:
            continue
        total_mcap = round(
            sum(float(market_meta.get(s, {}).get("market_cap_pkr_mln") or 0.0) for s in members),
            2,
        )
        member_details = [
            {
                "symbol": s,
                "name": market_meta.get(s, {}).get("name") or s,
                "sector": market_meta.get(s, {}).get("sector") or "",
                "spot_price_pkr": market_meta.get(s, {}).get("spot_price_pkr"),
                "market_cap_pkr_mln": market_meta.get(s, {}).get("market_cap_pkr_mln"),
            }
            for s in members
        ]
        member_details.sort(key=lambda x: -(x.get("market_cap_pkr_mln") or 0.0))
        out_groups.append({
            "group_name": gname,
            "listed_count": len(members),
            "combined_market_cap_pkr_bln": round(total_mcap / 1000.0, 2),
            "total_subsidiaries": g["total_subsidiaries"],
            "total_associates": g["total_associates"],
            "members": member_details,
        })

    out_groups.sort(key=lambda x: -x["combined_market_cap_pkr_bln"])
    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_groups": len(out_groups),
        "groups": out_groups,
    }
    atomic_write_json(root / "data/summaries/conglomerate_groups.json", payload)
    return payload


def build_annual_deep_summary(root: Path, market_meta: dict[str, dict[str, Any]]) -> dict[str, Any]:
    src = root / "output/psx_annual_deep_intelligence.json"
    if not src.exists():
        return {}
    doc = json.loads(src.read_text(encoding="utf-8"))
    companies = doc.get("companies") or {}

    items: list[dict[str, Any]] = []
    for sym, rec in sorted(companies.items()):
        if not isinstance(rec, dict) or rec.get("status") != "completed":
            continue
        intel = rec.get("intelligence")
        if not isinstance(intel, dict):
            continue
        sh = intel.get("pattern_of_shareholding") or {}
        en = intel.get("energy_and_cost_structure") or {}
        ag = intel.get("auditor_governance") or {}
        cc = intel.get("contingencies_commitments") or {}
        mo = intel.get("management_outlook") or {}
        kmi = ((intel.get("shariah_compliance") or {}).get("computed_kmi_screening")) or {}
        caps = intel.get("capacity_utilization") or []

        valid_utils = [
            float(c["utilization_pct"])
            for c in caps
            if isinstance(c, dict) and isinstance(c.get("utilization_pct"), (int, float))
        ]
        avg_util = round(sum(valid_utils) / len(valid_utils), 1) if valid_utils else None
        solar_mw = en.get("captive_solar_wind_mw")
        foreign_pct = sh.get("foreign_investors_pct")
        funds_pct = sh.get("mutual_funds_pct")
        smart_money_pct = (
            round(float(foreign_pct or 0.0) + float(funds_pct or 0.0), 2)
            if (foreign_pct is not None or funds_pct is not None)
            else None
        )
        op = ag.get("opinion_type")
        gc = bool(ag.get("going_concern_warning"))
        is_flagged = gc or op in ("QUALIFIED", "ADVERSE", "DISCLAIMER") or bool(ag.get("emphasis_of_matter"))

        m = market_meta.get(sym.upper(), {})
        items.append({
            "symbol": sym.upper(),
            "company_name": rec.get("company_name") or m.get("name") or sym.upper(),
            "sector": rec.get("sector") or m.get("sector") or "",
            "fiscal_year": intel.get("fiscal_year") or rec.get("period_ended") or "",
            "tone": mo.get("tone") or "NEUTRAL",
            "is_big4": bool(ag.get("is_big4")),
            "auditor_opinion": op or "UNKNOWN",
            "going_concern_warning": gc,
            "audit_risk_flag": is_flagged,
            "captive_solar_wind_mw": round(float(solar_mw), 2) if isinstance(solar_mw, (int, float)) else None,
            "avg_utilization_pct": avg_util,
            "is_turnaround_capacity": bool(avg_util is not None and 20.0 <= avg_util < 70.0),
            "foreign_investors_pct": foreign_pct,
            "mutual_funds_pct": funds_pct,
            "smart_money_pct": smart_money_pct,
            "dividend_purification_pct": kmi.get("dividend_purification_pct"),
            "tax_gidc_disputes_pkr_mln": cc.get("tax_gidc_disputes_pkr_mln"),
            "contingency_kind": cc.get("contingency_kind"),
            "expansions_count": len(mo.get("expansion_projects") or []),
            "kams_count": len(ag.get("key_audit_matters") or []),
        })

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_companies": len(items),
        "solar_leaders_count": sum(1 for x in items if (x["captive_solar_wind_mw"] or 0.0) > 0),
        "capacity_turnaround_count": sum(1 for x in items if x["is_turnaround_capacity"]),
        "audit_flags_count": sum(1 for x in items if x["audit_risk_flag"]),
        "items": items,
    }
    atomic_write_json(root / "data/summaries/annual_deep_summary.json", payload)
    return payload


def main() -> None:
    root = Path(".")
    market_meta = load_market_meta(root)
    inv = build_investment_book_summary(root, market_meta)
    rev = build_revenue_mix_summary(root, market_meta)
    grp = build_conglomerate_groups(root, market_meta)
    ann = build_annual_deep_summary(root, market_meta)
    print(
        f"Built summaries: investments={inv.get('total_companies', 0)} "
        f"(hidden_assets={inv.get('hidden_asset_candidates', 0)}), "
        f"revenue_mix={rev.get('total_companies', 0)} (exporters={rev.get('exporter_count', 0)}), "
        f"conglomerates={grp.get('total_groups', 0)}, "
        f"annual_deep={ann.get('total_companies', 0)} (solar={ann.get('solar_leaders_count', 0)})"
    )


if __name__ == "__main__":
    main()

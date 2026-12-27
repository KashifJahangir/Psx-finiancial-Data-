#!/usr/bin/env python3
"""
PakX Multi-Horizon "Top Picks" Quantitative Engine (GitHub Actions Canonical Pipeline).

Runs post-PSX close (Mon-Fri) on GitHub Actions to publish a single canonical snapshot:
  <assets-dir>/top_picks.json

Every PakX user downloads the exact same ranked Weekly, Monthly, and Yearly Top 20
(All PSX + KMI Shariah) lists with zero per-device drift and instant <300ms load times.

1:1 Quantitative Port of Kotlin `TopPicksEngine`:
  1. WEEKLY  (55% Technical Momentum & Breakouts · 25% Near-Term Catalysts · 20% Liquidity & Floor)
  2. MONTHLY (40% Forecast Upside & Earnings Accel · 30% 50-DMA Swing Trend · 30% Relative Value & Div)
  3. YEARLY  (50% Core Compounding Quality · 30% Intrinsic Value & GARP · 20% Div & 200-DMA Trend)

Safeguards:
  - Hard hygiene guardrails exclude PSX 5.11.1 defaulters, penny stocks (< Rs. 3), dead/illiquid
    counters, corrupted quotes, and chronic loss-makers / negative-equity companies in Yearly.
  - Event-catalyst non-null baselines prevent null-renormalization inversion.
  - Value-trap & ATR volatility blow-off guardrails penalize collapsing earnings and wild whipsaws.
  - Cross-sectional percentile blending (88% absolute + 12% universe rank) sharpens top-decile spread.
  - Cross-horizon confluence tagging (2/3, ALL 3) highlights stocks leading multiple timeframes.
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import http.cookiejar
import json
import lzma
import math
import os
import re
import sqlite3
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from statistics import median as py_median
from typing import Any, Dict, List, Optional, Set, Tuple

ENGINE_VERSION = "top-picks-v2.0-institutional"
PSX_BASE_URL = "https://dps.psx.com.pk"
PSX_EOD_URL = "https://dps.psx.com.pk/timeseries/eod/{symbol}"
YAHOO_EOD_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}.KA?range=1y&interval=1d"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

MIN_PRICE_PKR = 3.0
WEEKLY_MIN_TURNOVER_PKR = 1_500_000.0
WEEKLY_MIN_VOLUME = 20_000
MONTHLY_MIN_TURNOVER_PKR = 500_000.0
YEARLY_MIN_MCAP_PKR = 3_000_000_000.0
YEARLY_MIN_TURNOVER_PKR = 250_000.0

FY_REGEX = re.compile(r"^20\d\d$")

BULLISH_CANDLES = {
    "Bullish Engulfing",
    "Hammer",
    "Inverted Hammer",
    "Morning Star",
    "Piercing Line",
    "Three White Soldiers",
    "Dragonfly Doji",
    "Bullish Marubozu",
}
BEARISH_CANDLES = {
    "Bearish Engulfing",
    "Shooting Star",
    "Evening Star",
    "Dark Cloud Cover",
    "Three Black Crows",
    "Hanging Man",
    "Gravestone Doji",
    "Bearish Marubozu",
}

FINANCIAL_SECTOR_KEYWORDS = (
    "BANK",
    "INSURANCE",
    "MODARABA",
    "LEASING",
    "INVESTMENT",
    "INV. BANKS",
    "FINANCIAL",
    "NBFC",
)


# =============================================================================
# MATH & SCORING PRIMITIVES
# =============================================================================

def is_finite(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(val) else None
    if isinstance(val, str):
        s = val.strip().replace(",", "").replace("%", "")
        if not s or s.lower() in ("n/a", "na", "null", "-", "--", "none"):
            return None
        mult = 1.0
        if s.endswith(("B", "b")):
            mult, s = 1e9, s[:-1]
        elif s.endswith(("M", "m")):
            mult, s = 1e6, s[:-1]
        elif s.endswith(("K", "k")):
            mult, s = 1e3, s[:-1]
        try:
            v = float(s) * mult
            return v if math.isfinite(v) else None
        except ValueError:
            return None
    return None


def round1(val: float) -> float:
    return round(val, 1) if is_finite(val) else 0.0


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def piecewise_score(value: Optional[float], knots: List[Tuple[float, float]]) -> Optional[float]:
    if value is None or not is_finite(value) or not knots:
        return None
    if value <= knots[0][0]:
        return clamp(knots[0][1], 0.0, 1.0)
    if value >= knots[-1][0]:
        return clamp(knots[-1][1], 0.0, 1.0)
    for i in range(len(knots) - 1):
        x0, y0 = knots[i]
        x1, y1 = knots[i + 1]
        if x0 <= value <= x1:
            if x1 == x0:
                return clamp(y1, 0.0, 1.0)
            t = (value - x0) / (x1 - x0)
            return clamp(y0 + t * (y1 - y0), 0.0, 1.0)
    return clamp(knots[-1][1], 0.0, 1.0)


def aggregate_sub_metrics(components: List[Tuple[float, Optional[float]]]) -> Tuple[Optional[float], float]:
    total_w = 0.0
    avail_w = 0.0
    w_sum = 0.0
    for w, s in components:
        if not is_finite(w) or w <= 0.0:
            continue
        total_w += w
        if s is not None and is_finite(s):
            avail_w += w
            w_sum += w * clamp(s, 0.0, 1.0)
    if total_w <= 0.0 or avail_w <= 0.0:
        return None, 0.0
    return clamp(w_sum / avail_w, 0.0, 1.0), clamp(avail_w / total_w, 0.0, 1.0)


def factor_grade(norm: Optional[float]) -> str:
    if norm is None or not is_finite(norm):
        return "—"
    pct = norm * 100.0
    if pct >= 90.0:
        return "A+"
    if pct >= 82.0:
        return "A"
    if pct >= 74.0:
        return "A-"
    if pct >= 66.0:
        return "B+"
    if pct >= 58.0:
        return "B"
    if pct >= 48.0:
        return "C+"
    if pct >= 38.0:
        return "C"
    if pct >= 25.0:
        return "D"
    return "F"


def conviction_label(score: float) -> str:
    if score >= 82.0:
        return "Strong Buy"
    if score >= 70.0:
        return "Outperform"
    if score >= 58.0:
        return "Buy"
    return "Watchlist"


def safe_median(values: List[float]) -> Optional[float]:
    clean = [v for v in values if is_finite(v)]
    return float(py_median(clean)) if clean else None


# =============================================================================
# DATA LOADERS (FUNDAMENTALS DB/JSON, DAILY PRICES, INTELLIGENCE FEEDS, EOD)
# =============================================================================

def load_json_safe(path: str) -> Any:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def load_fundamentals(search_paths: List[str]) -> Dict[str, Dict[str, Any]]:
    records: Dict[str, Dict[str, Any]] = {}

    def ingest_sqlite(db_path: str) -> None:
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.cursor()
            cur.execute("SELECT json_payload FROM stock_records")
            for (payload,) in cur.fetchall():
                try:
                    rec = json.loads(payload)
                    sym = str(rec.get("symbol") or "").strip().upper()
                    if sym:
                        records[sym] = rec
                except Exception:
                    continue
        finally:
            conn.close()

    for p in search_paths:
        if not p or not os.path.exists(p):
            continue
        lower = p.lower()
        try:
            if lower.endswith(".db.xz"):
                with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
                    tmp_path = tmp.name
                try:
                    with lzma.open(p, "rb") as fin, open(tmp_path, "wb") as fout:
                        fout.write(fin.read())
                    ingest_sqlite(tmp_path)
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                if len(records) >= 50:
                    return records
            elif lower.endswith(".db.gz"):
                with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
                    tmp_path = tmp.name
                try:
                    with gzip.open(p, "rb") as fin, open(tmp_path, "wb") as fout:
                        fout.write(fin.read())
                    ingest_sqlite(tmp_path)
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                if len(records) >= 50:
                    return records
            elif lower.endswith(".db"):
                ingest_sqlite(p)
                if len(records) >= 50:
                    return records
            elif lower.endswith(".json"):
                data = load_json_safe(p)
                raw_list = data.get("stocks") if isinstance(data, dict) else data
                if isinstance(raw_list, list):
                    for rec in raw_list:
                        if not isinstance(rec, dict):
                            continue
                        sym = str(rec.get("symbol") or "").strip().upper()
                        if sym:
                            records[sym] = rec
                if len(records) >= 50:
                    return records
        except Exception as exc:
            print(f"[warn] failed reading fundamentals from {p}: {exc}")

    return records


_PSX_OPENER: Optional[urllib.request.OpenerDirector] = None


def init_psx_session() -> urllib.request.OpenerDirector:
    global _PSX_OPENER
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [
        ("User-Agent", USER_AGENT),
        ("Accept", "application/json, text/plain, */*"),
        ("Referer", f"{PSX_BASE_URL}/"),
    ]
    try:
        opener.open(f"{PSX_BASE_URL}/", timeout=10).read(512)
    except Exception:
        pass
    _PSX_OPENER = opener
    return opener


def fetch_eod_from_psx(symbol: str, timeout: int = 10) -> List[Dict[str, float]]:
    opener = _PSX_OPENER or init_psx_session()
    url = PSX_EOD_URL.format(symbol=symbol)
    try:
        with opener.open(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload.get("data") or []
        candles: List[Dict[str, float]] = []
        for row in rows:
            if not isinstance(row, list) or len(row) < 3:
                continue
            ts = int(row[0])
            close = to_float(row[1])
            vol = to_float(row[2]) or 0.0
            if close is None or close <= 0.0:
                continue
            op = to_float(row[3]) if len(row) > 3 else None
            hi = to_float(row[4]) if len(row) > 4 else None
            lo = to_float(row[5]) if len(row) > 5 else None
            op = op if (op is not None and op > 0.0) else close
            hi = hi if (hi is not None and hi > 0.0) else max(op, close)
            lo = lo if (lo is not None and lo > 0.0) else min(op, close)
            candles.append({
                "ts": float(ts),
                "open": op,
                "high": max(hi, op, close),
                "low": min(lo, op, close),
                "close": close,
                "volume": max(0.0, vol),
            })
        candles.sort(key=lambda c: c["ts"])
        return candles[-320:]
    except Exception:
        return []


def fetch_eod_from_yahoo(symbol: str, timeout: int = 10) -> List[Dict[str, float]]:
    url = YAHOO_EOD_URL.format(symbol=symbol)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        results = (payload.get("chart") or {}).get("result") or []
        if not results:
            return []
        res0 = results[0]
        timestamps = res0.get("timestamp") or []
        quote = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        vols = quote.get("volume") or []
        candles: List[Dict[str, float]] = []
        for i, ts in enumerate(timestamps):
            c = to_float(closes[i]) if i < len(closes) else None
            if c is None or c <= 0.0:
                continue
            o = to_float(opens[i]) if i < len(opens) else None
            h = to_float(highs[i]) if i < len(highs) else None
            l = to_float(lows[i]) if i < len(lows) else None
            v = to_float(vols[i]) if i < len(vols) else 0.0
            o = o if (o is not None and o > 0.0) else c
            h = h if (h is not None and h > 0.0) else max(o, c)
            l = l if (l is not None and l > 0.0) else min(o, c)
            candles.append({
                "ts": float(ts),
                "open": o,
                "high": max(h, o, c),
                "low": min(l, o, c),
                "close": c,
                "volume": max(0.0, v or 0.0),
            })
        candles.sort(key=lambda x: x["ts"])
        return candles[-320:]
    except Exception:
        return []


def fetch_eod_candles(symbol: str, timeout: int = 10) -> List[Dict[str, float]]:
    candles = fetch_eod_from_psx(symbol, timeout=timeout)
    if len(candles) >= 20:
        return candles
    return fetch_eod_from_yahoo(symbol, timeout=timeout)


# =============================================================================
# TECHNICAL INDICATOR ENGINE (Matches Kotlin IndicatorEngine)
# =============================================================================

def calc_sma(values: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return out
    window_sum = sum(values[:period])
    out[period - 1] = window_sum / period
    for i in range(period, len(values)):
        window_sum += values[i] - values[i - period]
        out[i] = window_sum / period
    return out


def calc_ema(values: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    for i in range(period, len(values)):
        ema = (values[i] - ema) * k + ema
        out[i] = ema
    return out


def calc_rsi(closes: List[float], period: int = 14) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses += -diff
    avg_gain = gains / period
    avg_loss = losses / period

    def to_rsi(g: float, l: float) -> float:
        if l == 0.0:
            return 100.0 if g > 0.0 else 50.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    out[period] = to_rsi(avg_gain, avg_loss)
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gain = diff if diff > 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = to_rsi(avg_gain, avg_loss)
    return out


def calc_macd(closes: List[float]) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    ema12 = calc_ema(closes, 12)
    ema26 = calc_ema(closes, 26)
    n = len(closes)
    line: List[Optional[float]] = [None] * n
    valid_vals: List[float] = []
    valid_idx: List[int] = []
    for i in range(n):
        if ema12[i] is not None and ema26[i] is not None:
            v = ema12[i] - ema26[i]
            line[i] = v
            valid_vals.append(v)
            valid_idx.append(i)
    sig_raw = calc_ema(valid_vals, 9)
    signal: List[Optional[float]] = [None] * n
    hist: List[Optional[float]] = [None] * n
    for j, idx in enumerate(valid_idx):
        if sig_raw[j] is not None:
            signal[idx] = sig_raw[j]
            hist[idx] = line[idx] - sig_raw[j]
    return line, signal, hist


def calc_atr_adx(candles: List[Dict[str, float]], period: int = 14) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    n = len(candles)
    if n <= period + 2:
        return None, None, None, None
    trs: List[float] = []
    plus_dm: List[float] = []
    minus_dm: List[float] = []
    for i in range(1, n):
        hi, lo, p_close = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        tr = max(hi - lo, abs(hi - p_close), abs(lo - p_close))
        trs.append(tr)
        up = hi - candles[i - 1]["high"]
        dn = candles[i - 1]["low"] - lo
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)

    atr = sum(trs[:period]) / period
    sm_plus = sum(plus_dm[:period]) / period
    sm_minus = sum(minus_dm[:period]) / period
    dx_list: List[float] = []
    last_pdi = None
    last_mdi = None
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        sm_plus = (sm_plus * (period - 1) + plus_dm[i]) / period
        sm_minus = (sm_minus * (period - 1) + minus_dm[i]) / period
        if atr > 0:
            pdi = 100.0 * sm_plus / atr
            mdi = 100.0 * sm_minus / atr
            last_pdi, last_mdi = pdi, mdi
            denom = pdi + mdi
            dx_list.append(100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0)
    adx = None
    if len(dx_list) >= period:
        adx = sum(dx_list[:period]) / period
        for d in dx_list[period:]:
            adx = (adx * (period - 1) + d) / period
    return atr, adx, last_pdi, last_mdi


def detect_cross_above(fast: List[Optional[float]], slow: List[Optional[float]], lookback: int = 30) -> Optional[int]:
    n = len(fast)
    for days_ago in range(0, min(lookback + 1, n - 1)):
        idx = n - 1 - days_ago
        prev = idx - 1
        if prev < 0:
            break
        f0, s0, f1, s1 = fast[prev], slow[prev], fast[idx], slow[idx]
        if f0 is not None and s0 is not None and f1 is not None and s1 is not None:
            if f0 <= s0 and f1 > s1:
                return days_ago
    return None


def detect_value_cross_above(series: List[Optional[float]], level: float, lookback: int = 10) -> Optional[int]:
    n = len(series)
    for days_ago in range(0, min(lookback + 1, n - 1)):
        idx = n - 1 - days_ago
        prev = idx - 1
        if prev < 0:
            break
        v0, v1 = series[prev], series[idx]
        if v0 is not None and v1 is not None and v0 <= level < v1:
            return days_ago
    return None


def detect_candlestick_pattern(candles: List[Dict[str, float]]) -> Optional[str]:
    if len(candles) < 3:
        return None
    c = candles[-1]
    p = candles[-2]
    p2 = candles[-3]
    body = abs(c["close"] - c["open"])
    rng = max(c["high"] - c["low"], 1e-9)
    upper_wick = c["high"] - max(c["open"], c["close"])
    lower_wick = min(c["open"], c["close"]) - c["low"]
    is_bull = c["close"] > c["open"]
    p_bull = p["close"] > p["open"]

    if is_bull and not p_bull and c["open"] <= p["close"] and c["close"] >= p["open"] and body > abs(p["close"] - p["open"]):
        return "Bullish Engulfing"
    if not is_bull and p_bull and c["open"] >= p["close"] and c["close"] <= p["open"] and body > abs(p["close"] - p["open"]):
        return "Bearish Engulfing"
    if lower_wick >= 2.0 * max(body, rng * 0.05) and upper_wick <= rng * 0.18 and body / rng <= 0.35:
        return "Hammer"
    if upper_wick >= 2.0 * max(body, rng * 0.05) and lower_wick <= rng * 0.18 and body / rng <= 0.35:
        return "Shooting Star"
    if is_bull and body / rng >= 0.85:
        return "Bullish Marubozu"
    if (p2["close"] < p2["open"]) and (abs(p["close"] - p["open"]) / max(p["high"] - p["low"], 1e-9) < 0.30) and is_bull and c["close"] > (p2["open"] + p2["close"]) / 2.0:
        return "Morning Star"
    return None


def compute_technicals(candles: List[Dict[str, float]], live_close: float) -> Optional[Dict[str, Any]]:
    if len(candles) < 15:
        return None
    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    vols = [c["volume"] for c in candles]
    n = len(candles)
    close = live_close if live_close > 0 else closes[-1]

    ema9 = calc_ema(closes, 9)
    ema20 = calc_ema(closes, 20)
    ema50 = calc_ema(closes, 50)
    ema200 = calc_ema(closes, 200)
    sma50 = calc_sma(closes, 50)
    sma200 = calc_sma(closes, 200)
    rsi = calc_rsi(closes, 14)
    macd_line, macd_sig, macd_hist = calc_macd(closes)
    atr, adx, pdi, mdi = calc_atr_adx(candles, 14)

    avg_vol_20 = sum(vols[-20:]) / min(20, len(vols)) if vols else 0.0
    rvol = (vols[-1] / avg_vol_20) if avg_vol_20 > 0 else 0.0

    def ret_over(days: int) -> Optional[float]:
        if n > days and closes[-1 - days] > 0:
            return ((close - closes[-1 - days]) / closes[-1 - days]) * 100.0
        return None

    high20 = max(highs[-21:-1]) if n >= 21 else None
    low20 = min(lows[-21:-1]) if n >= 21 else None
    high50 = max(highs[-51:-1]) if n >= 51 else None
    high52w = max(highs[-252:]) if n >= 20 else None

    # Bollinger squeeze check
    bb_squeeze = False
    if n >= 20:
        w20 = closes[-20:]
        mean20 = sum(w20) / 20.0
        std20 = math.sqrt(sum((x - mean20) ** 2 for x in w20) / 20.0)
        bw_pct = ((4.0 * std20) / mean20) * 100.0 if mean20 > 0 else 99.0
        bb_squeeze = bw_pct <= 7.5

    # Simple Supertrend proxy (Close vs EMA20 - 1.5*ATR)
    supertrend_sig = None
    if ema20[-1] is not None and atr is not None:
        supertrend_sig = "BUY" if close > ema20[-1] else "SELL"

    return {
        "close": close,
        "candle_count": n,
        "ema9": ema9[-1],
        "ema20": ema20[-1],
        "ema50": ema50[-1],
        "sma50": sma50[-1],
        "sma200": sma200[-1],
        "ema200": ema200[-1],
        "ema20_above_ema50": (ema20[-1] is not None and ema50[-1] is not None and ema20[-1] > ema50[-1]),
        "ema50_above_ema200": (ema50[-1] is not None and ema200[-1] is not None and ema50[-1] > ema200[-1]),
        "ema200_rising": (n >= 220 and ema200[-1] is not None and ema200[-21] is not None and ema200[-1] > ema200[-21]),
        "golden_cross_days": detect_cross_above(sma50, sma200, 30) or detect_cross_above(ema50, ema200, 30),
        "death_cross_days": detect_cross_above(sma200, sma50, 30),
        "rsi14": rsi[-1],
        "rsi_cross_above_30_days": detect_value_cross_above(rsi, 30.0, 7),
        "macd_line": macd_line[-1],
        "macd_signal": macd_sig[-1],
        "macd_hist": macd_hist[-1],
        "macd_bull_cross_days": detect_cross_above(macd_line, macd_sig, 15),
        "macd_bear_cross_days": detect_cross_above(macd_sig, macd_line, 10),
        "macd_hist_rising": (n >= 3 and macd_hist[-1] is not None and macd_hist[-2] is not None and macd_hist[-1] > macd_hist[-2]),
        "adx14": adx,
        "plus_di14": pdi,
        "minus_di14": mdi,
        "supertrend_signal": supertrend_sig,
        "atr_pct": ((atr / close) * 100.0) if (atr is not None and close > 0) else None,
        "bollinger_squeeze": bb_squeeze,
        "is_new_52w_high": (high52w is not None and close >= high52w * 0.998),
        "is_breakout_50d": (high50 is not None and close > high50),
        "is_breakout_20d": (high20 is not None and close > high20),
        "is_breakdown_20d": (low20 is not None and close < low20),
        "avg_volume_20d": int(avg_vol_20),
        "relative_volume": rvol,
        "return_1w": ret_over(5),
        "return_1m": ret_over(21),
        "return_1y": ret_over(245),
        "candlestick_pattern": detect_candlestick_pattern(candles),
    }


# =============================================================================
# FUNDAMENTAL & INTRINSIC SNAPSHOT EXTRACTOR
# =============================================================================

def parse_quarter_key(k: str) -> Tuple[int, int]:
    m = re.search(r"Q([1-4])\s*(20\d\d)", k, re.IGNORECASE)
    if m:
        return int(m.group(2)), int(m.group(1))
    m2 = re.search(r"(20\d\d)[^0-9]*Q([1-4])", k, re.IGNORECASE)
    if m2:
        return int(m2.group(1)), int(m2.group(2))
    return 0, 0


def compute_cagr(series: List[Tuple[int, float]], min_years: int = 2) -> Optional[float]:
    pos = [(y, v) for y, v in series if v is not None and v > 0]
    if len(pos) < 2:
        return None
    y0, v0 = pos[0]
    y1, v1 = pos[-1]
    span = y1 - y0
    if span < min_years or v0 <= 0 or v1 <= 0:
        return None
    try:
        return ((v1 / v0) ** (1.0 / span) - 1.0) * 100.0
    except Exception:
        return None


def extract_fundamental_snapshot(
    sym: str,
    rec: Optional[Dict[str, Any]],
    price: float,
    sector: str,
    mcap_live: float,
) -> Optional[Dict[str, Any]]:
    if not rec:
        return None

    is_fin = any(kw in sector.upper() for kw in FINANCIAL_SECTOR_KEYWORDS)
    ann_map = rec.get("annual") or {}
    inc_map = rec.get("income_statement") or {}
    bs_map = rec.get("balance_sheet") or {}
    cf_map = rec.get("cash_flow") or {}
    q_map = rec.get("quarterly") or {}
    stats = rec.get("statistics") or {}

    years = sorted({int(y) for y in list(ann_map.keys()) + list(inc_map.keys()) + list(bs_map.keys()) if FY_REGEX.match(str(y))})
    recent_years = years[-6:]

    rev_series: List[Tuple[int, float]] = []
    eps_series: List[Tuple[int, float]] = []
    roe_series: List[Tuple[int, float]] = []
    roce_series: List[Tuple[int, float]] = []
    margin_series: List[Tuple[int, float]] = []
    ocf_series: List[Tuple[int, float]] = []
    pat_series: List[Tuple[int, float]] = []
    eq_series: List[Tuple[int, float]] = []

    profitable_years = 0
    total_years = 0
    latest_de = None
    latest_cr = None
    latest_icr = None
    latest_roa = None
    latest_eq_assets = None
    latest_debt = None
    latest_cash = None
    latest_equity = None

    for yr in recent_years:
        k = str(yr)
        ann = ann_map.get(k) or {}
        inc = inc_map.get(k) or {}
        bs = bs_map.get(k) or {}
        cf = cf_map.get(k) or {}

        sales = to_float(inc.get("revenue") or inc.get("Revenue") or inc.get("total_revenue") or ann.get("Sales"))
        pat = to_float(inc.get("net_income") or inc.get("Net Income") or ann.get("PAT"))
        eps = to_float(ann.get("EPS") or inc.get("eps") or inc.get("EPS"))
        ebit = to_float(inc.get("operating_income") or inc.get("Operating Income") or inc.get("ebit"))
        int_exp = to_float(inc.get("interest_expense") or inc.get("Interest Expense"))

        equity = to_float(bs.get("total_equity") or bs.get("Shareholders Equity") or bs.get("shareholders_equity"))
        assets = to_float(bs.get("total_assets") or bs.get("Total Assets") or ann.get("Total_Assets"))
        debt = to_float(bs.get("total_debt") or bs.get("Total Debt") or ann.get("Total_Debt"))
        cash = to_float(bs.get("cash_and_equivalents") or bs.get("Cash & Equivalents") or bs.get("cash"))
        curr_a = to_float(bs.get("current_assets") or bs.get("Total Current Assets"))
        curr_l = to_float(bs.get("current_liabilities") or bs.get("Total Current Liabilities"))
        ocf = to_float(cf.get("operating_cash_flow") or cf.get("Operating Cash Flow") or ann.get("Operating_Cash_Flow"))

        if sales is not None and sales > 0:
            rev_series.append((yr, sales))
        if eps is not None:
            eps_series.append((yr, eps))
            total_years += 1
            if eps > 0:
                profitable_years += 1
        elif pat is not None:
            total_years += 1
            if pat > 0:
                profitable_years += 1
        if pat is not None:
            pat_series.append((yr, pat))
        if equity is not None:
            eq_series.append((yr, equity))
            latest_equity = equity

        roe = to_float(ann.get("Return_On_Equity") or ann.get("ROE"))
        if roe is None and pat is not None and equity is not None and equity > 0:
            roe = (pat / equity) * 100.0
        if roe is not None and -100.0 <= roe <= 150.0:
            roe_series.append((yr, roe))

        if not is_fin and ebit is not None and assets is not None and curr_l is not None and (assets - curr_l) > 0:
            roce = (ebit / (assets - curr_l)) * 100.0
            if -100.0 <= roce <= 150.0:
                roce_series.append((yr, roce))

        nm = to_float(ann.get("Net_Profit_Margin"))
        if nm is None and pat is not None and sales is not None and sales > 0:
            nm = (pat / sales) * 100.0
        if nm is not None and -80.0 <= nm <= 85.0:
            margin_series.append((yr, nm))

        if ocf is not None:
            ocf_series.append((yr, ocf))

        de = to_float(ann.get("Debt_To_Equity"))
        if de is None and debt is not None and equity is not None and equity > 0:
            de = debt / equity
        if de is not None and de >= 0:
            latest_de = de
        if debt is not None:
            latest_debt = debt
        if cash is not None:
            latest_cash = cash

        cr = to_float(ann.get("Current_Ratio"))
        if cr is None and curr_a is not None and curr_l is not None and curr_l > 0:
            cr = curr_a / curr_l
        if cr is not None and cr > 0:
            latest_cr = cr

        if ebit is not None and int_exp is not None and abs(int_exp) > 0:
            latest_icr = ebit / abs(int_exp)

        roa = to_float(ann.get("Return_On_Assets") or ann.get("ROA"))
        if roa is None and pat is not None and assets is not None and assets > 0:
            roa = (pat / assets) * 100.0
        if roa is not None:
            latest_roa = roa
        if equity is not None and assets is not None and assets > 0:
            latest_eq_assets = (equity / assets) * 100.0

    # Quarterly YoY acceleration (match same quarter prior year or sequential)
    q_eps_yoy = None
    q_rev_yoy = None
    if isinstance(q_map, dict) and q_map:
        parsed_q = [(parse_quarter_key(str(k)), v) for k, v in q_map.items() if isinstance(v, dict)]
        parsed_q = [(ky, v) for ky, v in parsed_q if ky[0] > 0]
        parsed_q.sort(key=lambda x: x[0])
        if parsed_q:
            (ly, lq), latest_q = parsed_q[-1]
            prior = next((v for (py, pq), v in parsed_q if py == ly - 1 and pq == lq), None)
            if prior:
                e1, e0 = to_float(latest_q.get("EPS")), to_float(prior.get("EPS"))
                if e1 is not None and e0 is not None and abs(e0) > 0.01:
                    q_eps_yoy = clamp(((e1 - e0) / abs(e0)) * 100.0, -150.0, 300.0)
                s1, s0 = to_float(latest_q.get("Sales")), to_float(prior.get("Sales"))
                if s1 is not None and s0 is not None and s0 > 0:
                    q_rev_yoy = clamp(((s1 - s0) / s0) * 100.0, -90.0, 300.0)

    latest_eps = eps_series[-1][1] if eps_series else to_float(stats.get("EPS"))
    latest_eps_yoy = None
    if len(eps_series) >= 2 and abs(eps_series[-2][1]) > 0.01:
        latest_eps_yoy = clamp(((eps_series[-1][1] - eps_series[-2][1]) / abs(eps_series[-2][1])) * 100.0, -150.0, 300.0)

    pe = (price / latest_eps) if (latest_eps is not None and latest_eps > 0.05 and price > 0) else to_float(stats.get("PE Ratio") or stats.get("P/E"))
    if pe is not None and not (0.5 <= pe <= 150.0):
        pe = None

    total_shares = to_float(rec.get("total_shares"))
    mcap = mcap_live if mcap_live > 0 else ((to_float(rec.get("market_cap_000s")) or 0.0) * 1000.0)
    if mcap <= 0 and total_shares and price > 0:
        mcap = total_shares * price

    bvps = None
    if latest_equity is not None and total_shares and total_shares > 0:
        # Handle 000s scaling in PSX balance sheets cleanly
        raw_bvps = (latest_equity * 1000.0) / total_shares
        if raw_bvps > price * 40.0:
            raw_bvps = latest_equity / total_shares
        if raw_bvps > 0:
            bvps = raw_bvps
    pb = (price / bvps) if (bvps is not None and bvps > 0 and price > 0) else to_float(stats.get("PB Ratio") or stats.get("P/B"))
    if pb is not None and not (0.05 <= pb <= 30.0):
        pb = None

    eps_cagr_3y = compute_cagr(eps_series[-4:]) if len(eps_series) >= 3 else None
    rev_cagr_3y = compute_cagr(rev_series[-4:]) if len(rev_series) >= 3 else None
    bv_cagr_3y = compute_cagr(eq_series[-4:]) if len(eq_series) >= 3 else None
    peg = (pe / eps_cagr_3y) if (pe is not None and eps_cagr_3y is not None and eps_cagr_3y > 2.0) else None

    ocf_to_ni = None
    if ocf_series and pat_series:
        pat_by_y = dict(pat_series[-3:])
        ocf_by_y = dict(ocf_series[-3:])
        common = set(pat_by_y.keys()) & set(ocf_by_y.keys())
        if common:
            sum_pat = sum(pat_by_y[y] for y in common)
            sum_ocf = sum(ocf_by_y[y] for y in common)
            if sum_pat > 0:
                ocf_to_ni = clamp(sum_ocf / sum_pat, -2.0, 4.0)

    # Lightweight Piotroski proxy (0..9) from available signals
    f_score = 0
    f_checks = 0
    if latest_eps is not None:
        f_checks += 1
        if latest_eps > 0:
            f_score += 2
    if ocf_series:
        f_checks += 1
        if ocf_series[-1][1] > 0:
            f_score += 2
    if ocf_to_ni is not None:
        f_checks += 1
        if ocf_to_ni >= 0.85:
            f_score += 1
    if len(roe_series) >= 2:
        f_checks += 1
        if roe_series[-1][1] >= roe_series[-2][1]:
            f_score += 1
    if len(margin_series) >= 2:
        f_checks += 1
        if margin_series[-1][1] >= margin_series[-2][1]:
            f_score += 1
    if latest_cr is not None:
        f_checks += 1
        if latest_cr >= 1.2:
            f_score += 1
    if latest_de is not None:
        f_checks += 1
        if latest_de <= 0.8:
            f_score += 1
    piotroski = min(9, f_score) if f_checks >= 4 else None

    # Dividend extraction
    div_det = (rec.get("dividends") or {}).get("summary") or {}
    latest_ann = ann_map.get(str(recent_years[-1])) if recent_years else {}
    latest_dps = to_float((latest_ann or {}).get("DPS")) or to_float(div_det.get("annual_dividend"))
    div_yield = None
    if latest_dps is not None and latest_dps > 0 and price > 0:
        cand = (latest_dps / price) * 100.0
        if 0.0 < cand <= 45.0:
            div_yield = cand
    if div_yield is None:
        cand = to_float(div_det.get("dividend_yield_pct")) or to_float((latest_ann or {}).get("Dividend_Yield"))
        if cand is not None and 0.0 <= cand <= 45.0:
            div_yield = cand

    payout_ratio = to_float(div_det.get("payout_ratio_pct")) or to_float((latest_ann or {}).get("Payout_Ratio"))
    by_fy = (rec.get("dividends") or {}).get("by_fiscal_year") or {}
    fy_paid = [y for y, v in by_fy.items() if FY_REGEX.match(str(y)) and (to_float(v) or 0.0) > 0]
    ann_paid = [y for y, d in ann_map.items() if FY_REGEX.match(str(y)) and isinstance(d, dict) and (to_float(d.get("DPS")) or 0.0) > 0]
    div_consistency_5y = min(5, max(len(sorted(fy_paid)[-5:]), len(sorted(ann_paid)[-5:])))

    return {
        "is_financial": is_fin,
        "latest_fy": str(recent_years[-1]) if recent_years else None,
        "market_cap_pkr": mcap,
        "latest_eps": latest_eps,
        "latest_roe": roe_series[-1][1] if roe_series else None,
        "median_roe_3y": safe_median([v for _, v in roe_series[-3:]]),
        "latest_roce": roce_series[-1][1] if roce_series else None,
        "median_roce_3y": safe_median([v for _, v in roce_series[-3:]]),
        "latest_roa": latest_roa,
        "latest_net_margin": margin_series[-1][1] if margin_series else None,
        "eps_cagr_3y": eps_cagr_3y,
        "rev_cagr_3y": rev_cagr_3y,
        "latest_eps_yoy": latest_eps_yoy,
        "q_eps_yoy": q_eps_yoy,
        "q_rev_yoy": q_rev_yoy,
        "profitable_years": profitable_years,
        "total_years": total_years,
        "debt_to_equity": latest_de,
        "is_net_cash": (latest_cash is not None and latest_debt is not None and latest_cash > latest_debt),
        "interest_coverage": latest_icr,
        "current_ratio": latest_cr,
        "equity_to_assets": latest_eq_assets,
        "bv_cagr_3y": bv_cagr_3y,
        "total_equity": latest_equity,
        "ocf_to_ni": ocf_to_ni,
        "pe": pe,
        "pb": pb,
        "peg": peg,
        "piotroski": piotroski,
        "dividend_yield": div_yield,
        "payout_ratio": payout_ratio,
        "div_consistency_5y": div_consistency_5y,
        "last_ex_div_date": div_det.get("last_ex_dividend_date"),
    }


def compute_intrinsic_forecast_upside(
    snap: Optional[Dict[str, Any]],
    price: float,
    sector_median_pe: Optional[float],
) -> Tuple[Optional[float], Optional[float], int]:
    """
    Conservative intrinsic fair-value ensemble (sector-relative P/E + Graham / P/B anchor)
    used when broker consensus target is absent or blended 65/35 with Street consensus.
    """
    if not snap or price <= 0:
        return None, None, 0
    eps = snap.get("latest_eps")
    if eps is None or eps <= 0:
        return None, None, 0

    targets: List[float] = []
    # 1. Forward EPS x damped sector-median P/E
    growth = snap.get("eps_cagr_3y")
    if growth is None:
        growth = snap.get("latest_eps_yoy")
    g_damped = clamp((growth or 8.0) / 100.0, -0.15, 0.25)
    fwd_eps = eps * (1.0 + g_damped * 0.65)
    fair_pe = sector_median_pe if (sector_median_pe and 3.0 <= sector_median_pe <= 22.0) else (6.5 if snap["is_financial"] else 10.5)
    roe = snap.get("median_roe_3y") or snap.get("latest_roe") or 14.0
    quality_mult = clamp(0.85 + (roe - 14.0) * 0.012, 0.72, 1.22)
    pe_target = fwd_eps * fair_pe * quality_mult
    if pe_target > 0:
        targets.append(pe_target)

    # 2. Book-value / ROE justified P/B target
    pb = snap.get("pb")
    if pb and pb > 0:
        bvps = price / pb
        justified_pb = clamp(roe / 16.0, 0.55, 3.2)
        pb_target = bvps * justified_pb
        if pb_target > 0:
            targets.append(pb_target)

    if not targets:
        return None, None, 0
    median_tp = float(py_median(targets))
    raw_upside = ((median_tp - price) / price) * 100.0
    # Smooth Bayesian shrinkage toward +10% equilibrium to prevent extreme outlier targets
    shrunk_upside = clamp(raw_upside * 0.68 + 10.0 * 0.32, -45.0, 85.0)
    final_tp = round(price * (1.0 + shrunk_upside / 100.0), 2)
    conf = 82 if len(targets) >= 2 and snap.get("profitable_years", 0) >= 3 else 68
    return round1(shrunk_upside), final_tp, conf


# =============================================================================
# MULTI-HORIZON TOP PICKS ENGINE (1:1 PARITY WITH KOTLIN TopPicksEngine)
# =============================================================================

def effective_upside(stock: Dict[str, Any]) -> Optional[float]:
    fu = stock.get("forecast_upside")
    cu = stock.get("consensus_upside")
    if fu is not None:
        fu = clamp(fu, -55.0, 125.0)
    if cu is not None:
        cu = clamp(cu, -55.0, 125.0)
    if fu is not None and cu is not None:
        return round1(fu * 0.65 + cu * 0.35)
    if fu is not None:
        return round1(fu)
    if cu is not None:
        return round1(cu)
    return None


def effective_target(stock: Dict[str, Any]) -> Optional[float]:
    ft = stock.get("forecast_target")
    ct = stock.get("consensus_target")
    if ft and ct:
        return round1(ft * 0.65 + ct * 0.35)
    return round1(ft) if ft else (round1(ct) if ct else None)


def effective_div_yield(stock: Dict[str, Any]) -> Optional[float]:
    snap = stock.get("fundamentals") or {}
    dy = snap.get("dividend_yield")
    if dy is not None and is_finite(dy) and 0.0 <= dy <= 45.0:
        return round1(dy)
    return None


def effective_turnover(stock: Dict[str, Any]) -> float:
    return max(stock.get("avg_turnover_20d", 0.0), stock.get("turnover_today", 0.0))


def is_eligible(stock: Dict[str, Any], horizon: str) -> bool:
    if not stock.get("symbol") or stock.get("price", 0.0) < MIN_PRICE_PKR:
        return False
    if stock.get("is_defaulter"):
        return False
    eff_t = effective_turnover(stock)
    eff_v = max(stock.get("avg_volume_20d", 0), stock.get("today_volume", 0))
    mcap = stock.get("market_cap", 0.0)
    is_kse = stock.get("is_kse100", False)
    has_tech = bool(stock.get("technicals") and stock["technicals"].get("candle_count", 0) >= 15)

    if horizon == "WEEKLY":
        liquid = (
            eff_t >= WEEKLY_MIN_TURNOVER_PKR
            or (eff_v >= WEEKLY_MIN_VOLUME and stock["price"] >= 10.0)
            or (is_kse and (eff_t >= 500_000.0 or eff_v >= 10_000))
        )
        has_act = has_tech or stock.get("board_meeting_days") is not None or stock.get("ex_div_days") is not None
        return liquid and has_act
    if horizon == "MONTHLY":
        liquid = (
            eff_t >= MONTHLY_MIN_TURNOVER_PKR
            or (eff_v >= 10_000 and mcap >= 1_000_000_000.0)
            or (is_kse and (eff_v > 0 or mcap >= 5_000_000_000.0))
        )
        has_data = has_tech or effective_upside(stock) is not None or stock.get("fundamentals") is not None
        return liquid and has_data
    # YEARLY
    snap = stock.get("fundamentals")
    if not snap:
        return False
    if not (mcap >= YEARLY_MIN_MCAP_PKR or is_kse):
        return False
    if snap.get("total_years", 0) >= 2 and snap.get("profitable_years", 0) == 0:
        return False
    eq = snap.get("total_equity")
    if eq is not None and eq <= 0:
        return False
    return eff_t >= YEARLY_MIN_TURNOVER_PKR or eff_v >= 5_000 or is_kse


def score_board_meeting(stock: Dict[str, Any], chips: List[Dict[str, Any]], weekly: bool) -> float:
    days = stock.get("board_meeting_days")
    if days is not None:
        if 0 <= days <= 7:
            lbl = "Results Today" if days == 0 else f"Results in {days}d"
            chips.append({"label": lbl, "tone": "GOLD", "priority": 96.0 if weekly else 89.0})
            return 1.00
        if 8 <= days <= 16:
            chips.append({"label": "Results Soon", "tone": "GOLD", "priority": 85.0 if weekly else 84.0})
            return 0.84 if weekly else 0.92
        if 17 <= days <= 35:
            if not weekly:
                chips.append({"label": f"Results in {days}d", "tone": "INFO", "priority": 78.0})
            return 0.60 if weekly else 0.82
        return 0.28
    if stock.get("has_recent_filing"):
        chips.append({"label": "Fresh Results", "tone": "INFO", "priority": 74.0})
        return 0.74
    return 0.28


def score_ex_div(stock: Dict[str, Any], chips: List[Dict[str, Any]], weekly: bool) -> float:
    ex_days = stock.get("ex_div_days")
    if ex_days is not None and ex_days >= 0:
        if ex_days <= 10:
            chips.append({"label": f"Ex-Div {ex_days}d", "tone": "POSITIVE", "priority": 93.0})
            return 1.00
        if ex_days <= 25:
            chips.append({"label": "Ex-Div Soon", "tone": "POSITIVE", "priority": 80.0})
            return 0.76 if weekly else 0.88
    dy = effective_div_yield(stock)
    if dy is not None and dy >= 6.0:
        return piecewise_score(dy, [(6.0, 0.45), (10.0, 0.65), (14.0, 0.74)]) or 0.45
    return 0.26


def score_liquidity(stock: Dict[str, Any]) -> float:
    t = effective_turnover(stock)
    if t <= 0:
        return 0.58 if stock.get("is_kse100") else 0.22
    base = piecewise_score(
        t,
        [(500_000.0, 0.20), (2_500_000.0, 0.45), (10_000_000.0, 0.68), (35_000_000.0, 0.86), (100_000_000.0, 1.00)],
    ) or 0.35
    return clamp(base + (0.08 if stock.get("is_kse100") else 0.0), 0.0, 1.0)


def score_forecast_and_consensus(
    stock: Dict[str, Any],
    upside: Optional[float],
    chips: List[Dict[str, Any]],
    monthly_boost: bool,
) -> Optional[float]:
    up_score = None
    if upside is not None:
        raw = piecewise_score(upside, [(-20.0, 0.05), (-5.0, 0.22), (5.0, 0.48), (15.0, 0.72), (28.0, 0.92), (45.0, 1.00)]) or 0.50
        conf = stock.get("forecast_confidence") or 0
        cw = (0.65 + 0.35 * (clamp(conf, 0, 100) / 100.0)) if conf > 0 else 0.85
        up_score = clamp(raw * cw + 0.50 * (1.0 - cw), 0.0, 1.0)
        if upside >= 14.0:
            chips.append({"label": f"Upside +{round(upside)}%", "tone": "GOLD", "priority": 94.0 if monthly_boost else 90.0})

    rating = str(stock.get("consensus_rating") or "").strip().upper()
    rat_score = None
    if rating:
        if "STRONG BUY" in rating:
            chips.append({"label": "Street Buy", "tone": "GOLD", "priority": 83.0})
            rat_score = 1.00
        elif "BUY" in rating or "OUTPERFORM" in rating or "ACCUMULATE" in rating:
            chips.append({"label": "Street Buy", "tone": "INFO", "priority": 71.0})
            rat_score = 0.84
        elif "HOLD" in rating or "NEUTRAL" in rating:
            rat_score = 0.50
        elif "SELL" in rating or "UNDERPERFORM" in rating:
            rat_score = 0.12

    agg, _ = aggregate_sub_metrics([(0.80, up_score), (0.20, rat_score)])
    return agg


def score_relative_valuation(
    snap: Optional[Dict[str, Any]],
    bench: Optional[Dict[str, Any]],
    chips: List[Dict[str, Any]],
) -> Optional[float]:
    if not snap:
        return None
    pe = snap.get("pe")
    sec_pe = (bench or {}).get("median_pe")
    pe_score = None
    if pe is not None and 1.0 <= pe <= 120.0:
        if sec_pe is not None and 2.0 <= sec_pe <= 60.0:
            rel = pe / sec_pe
            if rel <= 0.82 and pe <= 16.0:
                chips.append({"label": f"P/E {pe:.1f}x", "tone": "INFO", "priority": 77.0})
            pe_score = piecewise_score(rel, [(0.45, 1.00), (0.75, 0.88), (1.00, 0.68), (1.35, 0.38), (2.00, 0.12)])
        else:
            if pe <= 9.0:
                chips.append({"label": f"P/E {pe:.1f}x", "tone": "INFO", "priority": 74.0})
            pe_score = piecewise_score(pe, [(4.0, 1.00), (8.0, 0.86), (13.0, 0.64), (22.0, 0.32), (35.0, 0.10)])

    pb = snap.get("pb")
    pb_score = None
    if pb is not None and 0.1 <= pb <= 25.0:
        if snap.get("is_financial"):
            pb_score = piecewise_score(pb, [(0.45, 1.00), (0.85, 0.88), (1.25, 0.68), (2.00, 0.35), (3.00, 0.12)])
        else:
            pb_score = piecewise_score(pb, [(0.60, 0.98), (1.30, 0.82), (2.50, 0.58), (5.00, 0.25), (9.00, 0.08)])

    pw = 0.50 if snap.get("is_financial") else 0.68
    agg, _ = aggregate_sub_metrics([(pw, pe_score), (1.0 - pw, pb_score)])
    return agg


def value_trap_penalty(snap: Optional[Dict[str, Any]], tech: Optional[Dict[str, Any]], is_yearly: bool) -> float:
    if not snap:
        return 0.0
    pen = 0.0
    qe = snap.get("q_eps_yoy")
    ae = snap.get("latest_eps_yoy")
    if qe is not None and qe <= -35.0:
        pen += 4.0 if is_yearly else 6.5
    elif ae is not None and ae <= -40.0:
        pen += 4.5
    if not snap.get("is_financial"):
        ocf_conv = snap.get("ocf_to_ni")
        if ocf_conv is not None and ocf_conv < 0.0:
            pen += 6.0 if is_yearly else 3.5
    if tech:
        ma200 = tech.get("sma200") or tech.get("ema200")
        if ma200 and ma200 > 0:
            dist = ((tech["close"] - ma200) / ma200) * 100.0
            if dist <= -25.0:
                pen += 4.0
    return min(14.0, pen)


def select_chips(candidates: List[Dict[str, Any]], stock: Dict[str, Any], horizon: str) -> List[Dict[str, Any]]:
    ordered = sorted(candidates, key=lambda c: c["priority"], reverse=True)
    seen: Set[str] = set()
    picked: List[Dict[str, Any]] = []
    for c in ordered:
        key = c["label"].lower()[:6]
        if key not in seen:
            seen.add(key)
            picked.append(c)
        if len(picked) == 3:
            break
    if len(picked) < 2:
        up = effective_upside(stock)
        if up is not None and up > 5.0 and not any(c["label"].startswith("Upside") for c in picked):
            picked.append({"label": f"Upside +{round(up)}%", "tone": "GOLD", "priority": 50.0})
    if len(picked) < 2:
        dy = effective_div_yield(stock)
        if dy is not None and dy >= 3.0 and not any(c["label"].startswith("Div") for c in picked):
            picked.append({"label": f"Div {dy:.1f}%", "tone": "POSITIVE", "priority": 45.0})
    if len(picked) < 2 and stock.get("is_kse100"):
        picked.append({"label": "KSE-100 Liquid", "tone": "NEUTRAL", "priority": 30.0})
    if not picked:
        fb = {"WEEKLY": "Momentum Setup", "MONTHLY": "Balanced Swing", "YEARLY": "Quality Core"}[horizon]
        picked.append({"label": fb, "tone": "NEUTRAL", "priority": 20.0})
    return picked[:3]


def finalize_item(
    stock: Dict[str, Any],
    horizon: str,
    raw_pillars: List[Dict[str, Any]],
    chips: List[Dict[str, Any]],
    trap_pen: float,
) -> Optional[Dict[str, Any]]:
    total_base = sum(p["weight"] for p in raw_pillars) or 100.0
    active_w = sum(p["weight"] for p in raw_pillars if p["norm"] is not None)
    if active_w <= 0.0:
        return None
    w_cov = sum(p["weight"] * clamp(p["cov"], 0.0, 1.0) for p in raw_pillars if p["norm"] is not None)
    cov_pct = round1(clamp((w_cov / total_base) * 100.0, 0.0, 100.0))

    missing_crit = any(p["critical"] and p["norm"] is None for p in raw_pillars)
    if missing_crit:
        conf, prior = 0.55, 0.44
    elif cov_pct < 88.0:
        conf, prior = clamp(0.68 + 0.32 * (cov_pct / 88.0), 0.68, 1.0), 0.50
    else:
        conf, prior = 1.0, 0.50

    scale = 100.0 / active_w
    total_pts = 0.0
    final_pillars: List[Dict[str, Any]] = []
    for p in raw_pillars:
        norm = p["norm"]
        if norm is not None:
            eff_max = p["weight"] * scale
            shrunk = clamp(norm, 0.0, 1.0) * conf + prior * (1.0 - conf)
            pts = shrunk * eff_max
            total_pts += pts
            final_pillars.append({
                "id": p["id"],
                "title": p["title"],
                "short_label": p["short_label"],
                "score": round1(pts),
                "max_points": round1(eff_max),
                "normalized_pct": int(clamp(round(shrunk * 100.0), 0, 100)),
                "grade": factor_grade(shrunk),
                "metric_summary": p["summary"],
                "is_missing": False,
            })
        else:
            final_pillars.append({
                "id": p["id"],
                "title": p["title"],
                "short_label": p["short_label"],
                "score": 0.0,
                "max_points": 0.0,
                "normalized_pct": 0,
                "grade": "—",
                "metric_summary": "N/A",
                "is_missing": True,
            })

    final_score = round1(clamp(total_pts - trap_pen, 0.0, 100.0))
    snap = stock.get("fundamentals") or {}
    tech = stock.get("technicals") or {}
    return {
        "rank": 0,
        "symbol": stock["symbol"],
        "name": stock["name"],
        "sector": stock["sector"],
        "price_pkr": round(stock["price"], 2),
        "day_change": round(stock.get("day_change", 0.0), 2),
        "day_change_pct": round(stock.get("day_change_pct", 0.0), 2),
        "total_score": final_score,
        "conviction_label": conviction_label(final_score),
        "forecast_upside_pct": effective_upside(stock),
        "target_price_pkr": effective_target(stock),
        "dividend_yield_pct": effective_div_yield(stock),
        "rsi14": round1(tech["rsi14"]) if tech.get("rsi14") is not None else None,
        "roe_pct": round1(snap["median_roe_3y"] or snap["latest_roe"]) if (snap.get("median_roe_3y") or snap.get("latest_roe")) is not None else None,
        "pe_ratio": round1(snap["pe"]) if snap.get("pe") is not None else None,
        "market_cap_pkr": round(stock.get("market_cap", 0.0), 0),
        "avg_turnover_20d_pkr": round(effective_turnover(stock), 0),
        "data_coverage_pct": cov_pct,
        "is_kse100": bool(stock.get("is_kse100", False)),
        "is_shariah": bool(stock.get("is_shariah", False)),
        "multi_horizon_count": 1,
        "pillars": final_pillars,
        "signal_chips": select_chips(chips, stock, horizon),
    }


def score_weekly(stock: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tech = stock.get("technicals")
    snap = stock.get("fundamentals")
    chips: List[Dict[str, Any]] = []

    # 1. RSI
    rsi_s = None
    if tech and tech.get("rsi14") is not None:
        r = tech["rsi14"]
        cross30 = tech.get("rsi_cross_above_30_days") is not None and tech["rsi_cross_above_30_days"] <= 5
        bounce = cross30 or (30.0 <= r <= 42.0 and (stock.get("day_change_pct", 0.0) > 0.5 or (tech.get("return_1w") or 0.0) > 0.5))
        if cross30:
            rsi_s = 0.96
        elif bounce:
            rsi_s = 0.88
        elif 52.0 <= r <= 66.0:
            rsi_s = clamp(1.0 - abs(r - 59.0) * 0.015, 0.85, 1.0)
        elif 42.0 <= r < 52.0:
            rsi_s = piecewise_score(r, [(42.0, 0.62), (52.0, 0.86)])
        elif 66.0 < r <= 75.0:
            rsi_s = piecewise_score(r, [(66.0, 0.88), (75.0, 0.55)])
        elif r > 75.0:
            rsi_s = piecewise_score(r, [(75.0, 0.52), (85.0, 0.18)])
        else:
            rsi_s = piecewise_score(r, [(18.0, 0.20), (30.0, 0.45)])
        if bounce:
            chips.append({"label": f"RSI Bounce ({round(r)})", "tone": "POSITIVE", "priority": 92.0})
        elif 52.0 <= r <= 68.0:
            chips.append({"label": f"RSI {round(r)}", "tone": "INFO", "priority": 72.0})

    # 2. Trend & Golden Cross
    cross_s = None
    if tech and tech.get("candle_count", 0) >= 20:
        s = 0.25
        gc = tech.get("golden_cross_days")
        if gc is not None and gc <= 30:
            s = max(s, 0.98 if gc <= 10 else 0.86)
            chips.append({"label": "Golden Cross", "tone": "GOLD", "priority": 98.0})
        if tech.get("ema9") and tech.get("ema20"):
            s += 0.18 if tech["ema9"] > tech["ema20"] else -0.08
        if tech.get("ema20") and tech.get("ema50"):
            if tech.get("ema20_above_ema50"):
                s += 0.22
                if gc is None:
                    chips.append({"label": "EMA 20>50", "tone": "POSITIVE", "priority": 68.0})
            else:
                s -= 0.10
        if tech.get("ema20") and tech["close"] > tech["ema20"]:
            s += 0.16
        if tech.get("ema50_above_ema200"):
            s += 0.12
        if tech.get("supertrend_signal") == "BUY":
            s += 0.14
            chips.append({"label": "Supertrend Buy", "tone": "POSITIVE", "priority": 76.0})
        elif tech.get("supertrend_signal") == "SELL":
            s -= 0.14
        if tech.get("death_cross_days") is not None and tech["death_cross_days"] <= 20:
            s -= 0.28
        cross_s = clamp(s, 0.05, 1.0)

    # 3. MACD
    macd_s = None
    if tech and (tech.get("macd_hist") is not None or tech.get("macd_line") is not None):
        bc = tech.get("macd_bull_cross_days")
        brc = tech.get("macd_bear_cross_days")
        h = tech.get("macd_hist")
        if bc is not None and bc <= 5:
            chips.append({"label": "MACD Cross", "tone": "POSITIVE", "priority": 90.0})
            macd_s = 0.98
        elif bc is not None and bc <= 12:
            chips.append({"label": "MACD Bullish", "tone": "POSITIVE", "priority": 78.0})
            macd_s = 0.86
        elif brc is not None and brc <= 5:
            macd_s = 0.12
        elif h is not None and h > 0 and tech.get("macd_hist_rising"):
            chips.append({"label": "MACD Rising", "tone": "POSITIVE", "priority": 70.0})
            macd_s = 0.84
        elif h is not None and h > 0:
            macd_s = 0.66
        elif h is not None and h <= 0 and tech.get("macd_hist_rising"):
            macd_s = 0.54
        else:
            macd_s = 0.22

    # 4. Volume breakout
    vol_s = None
    rvol = (tech or {}).get("relative_volume") or 0.0
    if rvol > 0:
        constructive = stock.get("day_change_pct", 0.0) >= -0.5 or ((tech or {}).get("return_1w") or 0.0) >= 0.5
        if constructive:
            vol_s = piecewise_score(rvol, [(0.4, 0.20), (0.9, 0.45), (1.3, 0.70), (1.8, 0.88), (2.5, 0.98), (3.5, 1.00)])
            if rvol >= 1.6:
                chips.append({"label": f"Vol {rvol:.1f}x", "tone": "GOLD", "priority": 84.0 + min(4.0, rvol) * 2.0})
        else:
            vol_s = 0.12 if (rvol >= 1.8 and stock.get("day_change_pct", 0.0) <= -2.0) else 0.35

    # 5. Breakouts & candlesticks
    pat_s = None
    if tech:
        ps = 0.45
        if tech.get("is_new_52w_high"):
            ps += 0.35
            chips.append({"label": "52W High", "tone": "GOLD", "priority": 93.0})
        elif tech.get("is_breakout_50d"):
            ps += 0.30
            chips.append({"label": "50D Breakout", "tone": "POSITIVE", "priority": 87.0})
        elif tech.get("is_breakout_20d"):
            ps += 0.24
            chips.append({"label": "20D Breakout", "tone": "POSITIVE", "priority": 82.0})
        elif tech.get("is_breakdown_20d"):
            ps -= 0.32
        pat = tech.get("candlestick_pattern")
        if pat in BULLISH_CANDLES:
            ps += 0.28
            short_p = "Bull Engulfing" if pat == "Bullish Engulfing" else pat
            chips.append({"label": short_p, "tone": "POSITIVE", "priority": 86.0})
        elif pat in BEARISH_CANDLES:
            ps -= 0.25
        r1w = tech.get("return_1w")
        if r1w is not None:
            ws = piecewise_score(r1w, [(-8.0, 0.15), (-1.0, 0.42), (2.0, 0.72), (7.0, 0.94), (14.0, 0.85), (25.0, 0.50)]) or 0.50
            ps = ps * 0.60 + ws * 0.40
        if tech.get("bollinger_squeeze") and stock.get("day_change_pct", 0.0) > 0.5:
            ps += 0.14
            chips.append({"label": "BB Squeeze", "tone": "INFO", "priority": 79.0})
        pat_s = clamp(ps, 0.05, 1.0)

    raw_tech, tech_cov = aggregate_sub_metrics([(0.24, rsi_s), (0.24, cross_s), (0.18, macd_s), (0.18, vol_s), (0.16, pat_s)])
    tech_norm = None
    if raw_tech is not None:
        atr_pct = (tech or {}).get("atr_pct")
        vpen = clamp((atr_pct - 7.5) * 0.025, 0.0, 0.14) if (atr_pct and atr_pct > 7.5) else 0.0
        tech_norm = clamp(raw_tech - vpen, 0.05, 1.0)

    tech_sum_parts = []
    if tech and tech.get("rsi14") is not None:
        tech_sum_parts.append(f"RSI {round(tech['rsi14'])}")
    if rvol > 0:
        tech_sum_parts.append(f"Vol {rvol:.1f}x")
    tech_sum = " · ".join(tech_sum_parts) if tech_sum_parts else "Limited EOD"

    # Pillar 2: Catalysts (25)
    b_s = score_board_meeting(stock, chips, weekly=True)
    d_s = score_ex_div(stock, chips, weekly=True)
    r1w_s = piecewise_score((tech or {}).get("return_1w"), [(-6.0, 0.12), (0.0, 0.45), (3.0, 0.76), (8.0, 0.95), (18.0, 0.65)])
    up = effective_upside(stock)
    up_s = piecewise_score(up, [(-10.0, 0.15), (0.0, 0.40), (12.0, 0.72), (25.0, 0.95), (40.0, 1.00)])
    if up is not None and up >= 18.0:
        chips.append({"label": f"Upside +{round(up)}%", "tone": "GOLD", "priority": 74.0})
    ins_act = stock.get("insider_action")
    ins_s = 0.98 if ins_act == "BUY" else (0.15 if ins_act == "SELL" else 0.35)
    if ins_act == "BUY":
        chips.append({"label": "Insider Buy", "tone": "GOLD", "priority": 88.0})
    mom_cat, _ = aggregate_sub_metrics([(0.45, r1w_s), (0.35, up_s), (0.20, ins_s)])
    cat_norm, cat_cov = aggregate_sub_metrics([(0.40, b_s), (0.28, d_s), (0.32, mom_cat)])
    cat_sum = (
        f"Results in {stock['board_meeting_days']}d" if stock.get("board_meeting_days") is not None and stock["board_meeting_days"] <= 21
        else f"Ex-Div in {stock['ex_div_days']}d" if stock.get("ex_div_days") is not None and stock["ex_div_days"] <= 21
        else "Insider Buy" if ins_act == "BUY"
        else f"1W {tech['return_1w']:+.1f}%" if (tech and tech.get("return_1w") is not None)
        else "Momentum setup"
    )

    # Pillar 3: Liquidity & Floor (20)
    liq_s = score_liquidity(stock)
    fl_s = None
    if snap:
        eps_p = (0.90 if snap["latest_eps"] > 0 else 0.15) if snap.get("latest_eps") is not None else None
        roe_p = piecewise_score(snap.get("latest_roe") or snap.get("median_roe_3y"), [(-5.0, 0.10), (5.0, 0.45), (14.0, 0.78), (22.0, 1.00)])
        lev_p = (
            piecewise_score(snap.get("equity_to_assets"), [(3.0, 0.25), (6.0, 0.72), (9.0, 1.00)])
            if snap.get("is_financial")
            else (1.0 if snap.get("is_net_cash") else piecewise_score(snap.get("debt_to_equity"), [(0.0, 1.00), (0.8, 0.75), (1.8, 0.42), (3.5, 0.10)]))
        )
        fl_s, _ = aggregate_sub_metrics([(0.35, eps_p), (0.35, roe_p), (0.30, lev_p)])
    saf_norm, saf_cov = aggregate_sub_metrics([(0.55, liq_s), (0.45, fl_s)])
    t_val = effective_turnover(stock)
    saf_sum = f"Rs.{t_val/1e9:.1f}B/d" if t_val >= 1e9 else (f"Rs.{t_val/1e6:.1f}M/d" if t_val >= 1e6 else f"Rs.{t_val/1e3:.0f}K/d")

    return finalize_item(
        stock,
        "WEEKLY",
        [
            {"id": "weekly_tech", "title": "Technicals", "short_label": "Tech", "weight": 55.0, "norm": tech_norm, "cov": tech_cov, "summary": tech_sum, "critical": True},
            {"id": "weekly_cat", "title": "Catalysts", "short_label": "Cat", "weight": 25.0, "norm": cat_norm, "cov": cat_cov, "summary": cat_sum, "critical": False},
            {"id": "weekly_safety", "title": "Liquidity & Floor", "short_label": "Liq", "weight": 20.0, "norm": saf_norm, "cov": saf_cov, "summary": saf_sum, "critical": False},
        ],
        chips,
        trap_pen=0.0,
    )


def score_monthly(stock: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tech = stock.get("technicals")
    snap = stock.get("fundamentals")
    chips: List[Dict[str, Any]] = []

    # Pillar 1: Forecast & Earnings Momentum (40)
    up = effective_upside(stock)
    f_s = score_forecast_and_consensus(stock, up, chips, monthly_boost=True)
    b_s = score_board_meeting(stock, chips, weekly=False)
    qe = (snap or {}).get("q_eps_yoy")
    qr = (snap or {}).get("q_rev_yoy")
    ae = (snap or {}).get("latest_eps_yoy")
    qe_s = piecewise_score(qe, [(-25.0, 0.06), (-5.0, 0.28), (5.0, 0.54), (18.0, 0.80), (35.0, 0.96), (60.0, 1.00)])
    qr_s = piecewise_score(qr, [(-15.0, 0.12), (0.0, 0.40), (12.0, 0.72), (25.0, 0.95), (40.0, 1.00)])
    ae_s = piecewise_score(ae, [(-20.0, 0.08), (0.0, 0.38), (15.0, 0.74), (30.0, 0.95)])
    acc_s = None
    if qe is not None and (snap or {}).get("eps_cagr_3y") is not None:
        acc_pp = qe - snap["eps_cagr_3y"]
        if acc_pp >= 8.0 and qe >= 15.0:
            chips.append({"label": "EPS Accel", "tone": "POSITIVE", "priority": 87.0})
        acc_s = piecewise_score(acc_pp, [(-25.0, 0.15), (0.0, 0.55), (10.0, 0.85), (25.0, 1.00)])
    pio_s = piecewise_score((snap or {}).get("piotroski"), [(2.0, 0.15), (5.0, 0.55), (7.0, 0.85), (9.0, 1.00)])
    if qe is not None and qe >= 18.0:
        chips.append({"label": f"Q-EPS +{min(999, round(qe))}%", "tone": "POSITIVE", "priority": 85.0})
    elif ae is not None and ae >= 20.0:
        chips.append({"label": f"EPS +{min(999, round(ae))}%", "tone": "POSITIVE", "priority": 76.0})
    em_s, _ = aggregate_sub_metrics([(0.26, b_s), (0.28, qe_s if qe_s is not None else ae_s), (0.16, acc_s), (0.15, qr_s), (0.15, pio_s)])
    f_norm, f_cov = aggregate_sub_metrics([(0.54, f_s), (0.46, em_s)])
    f_sum = f"Upside {up:+.0f}%" if up is not None else (f"Q-EPS {qe:+.0f}%" if qe is not None else "Earnings watch")

    # Pillar 2: 50-DMA Swing Trend (30)
    t50_s = None
    if tech and tech.get("candle_count", 0) >= 20:
        ma50 = tech.get("sma50") or tech.get("ema50")
        s = 0.30
        if ma50 and ma50 > 0:
            d50 = ((tech["close"] - ma50) / ma50) * 100.0
            s = piecewise_score(d50, [(-15.0, 0.12), (-3.0, 0.38), (0.0, 0.62), (4.0, 0.88), (12.0, 0.96), (25.0, 0.72)]) or 0.50
            if 0.5 <= d50 <= 18.0:
                chips.append({"label": "Above 50-DMA", "tone": "INFO", "priority": 73.0})
        if tech.get("golden_cross_days") is not None and tech["golden_cross_days"] <= 30:
            s = min(1.0, s + 0.18)
            chips.append({"label": "Golden Cross", "tone": "GOLD", "priority": 90.0})
        elif tech.get("ema50_above_ema200"):
            s = min(1.0, s + 0.10)
        adx = tech.get("adx14")
        if adx is not None and tech.get("plus_di14") is not None and tech.get("minus_di14") is not None:
            if adx >= 18.0 and tech["plus_di14"] > tech["minus_di14"]:
                s = min(1.0, s + 0.10)
            elif adx >= 22.0 and tech["minus_di14"] > tech["plus_di14"]:
                s = max(0.05, s - 0.15)
        t50_s = clamp(s, 0.05, 1.0)

    rsi_m = None
    if tech:
        r = tech.get("rsi14")
        rp = None
        if r is not None:
            if 46.0 <= r <= 65.0:
                rp = 0.94
                chips.append({"label": f"RSI {round(r)}", "tone": "INFO", "priority": 64.0})
            elif 36.0 <= r < 46.0:
                rp = piecewise_score(r, [(36.0, 0.68), (46.0, 0.90)])
            elif 65.0 < r <= 74.0:
                rp = piecewise_score(r, [(65.0, 0.90), (74.0, 0.56)])
            elif r > 74.0:
                rp = piecewise_score(r, [(74.0, 0.54), (85.0, 0.22)])
            else:
                rp = piecewise_score(r, [(20.0, 0.35), (36.0, 0.65)])
        r1m = piecewise_score(tech.get("return_1m"), [(-15.0, 0.18), (-3.0, 0.45), (3.0, 0.78), (12.0, 0.95), (25.0, 0.70), (40.0, 0.45)])
        rsi_m, _ = aggregate_sub_metrics([(0.55, rp), (0.45, r1m)])

    rv = (tech or {}).get("relative_volume") or 0.0
    rv_p = None
    if rv > 0:
        rv_p = piecewise_score(rv, [(0.5, 0.35), (1.0, 0.65), (1.8, 0.92), (3.0, 1.00)]) if (((tech or {}).get("return_1m") or stock.get("day_change_pct", 0.0)) >= -2.0) else 0.30
    ins_act = stock.get("insider_action")
    ins_p = 0.98 if ins_act == "BUY" else (0.15 if ins_act == "SELL" else 0.40)
    if ins_act == "BUY":
        chips.append({"label": "Insider Buy", "tone": "GOLD", "priority": 82.0})
    acc_m, _ = aggregate_sub_metrics([(0.45, score_liquidity(stock)), (0.35, rv_p), (0.20, ins_p)])
    t_norm, t_cov = aggregate_sub_metrics([(0.42, t50_s), (0.33, rsi_m), (0.25, acc_m)])
    t_sum = (
        "Golden Cross" if (tech and tech.get("golden_cross_days") is not None)
        else "Above 50-DMA" if (tech and tech.get("sma50") and tech["close"] > tech["sma50"])
        else f"RSI {round(tech['rsi14'])}" if (tech and tech.get("rsi14") is not None)
        else "Trend pending"
    )

    # Pillar 3: Relative Valuation & Dividend (30)
    rv_s = score_relative_valuation(snap, stock.get("sector_benchmark"), chips)
    dy = effective_div_yield(stock)
    dy_s = piecewise_score(dy, [(0.0, 0.15), (3.0, 0.45), (6.0, 0.72), (9.0, 0.90), (13.0, 1.00)])
    if dy is not None and dy >= 7.0:
        chips.append({"label": f"Div {dy:.1f}%", "tone": "POSITIVE", "priority": 78.0 + min(15.0, dy) * 0.5})
    pr = (snap or {}).get("payout_ratio")
    pr_s = (0.95 if 25 <= pr <= 75 else 0.72 if 10 <= pr < 25 else 0.65 if 75 < pr <= 95 else 0.32) if pr is not None else None
    ex_s = score_ex_div(stock, chips, weekly=False)
    div_s, _ = aggregate_sub_metrics([(0.55, dy_s), (0.20, pr_s), (0.25, ex_s)])
    vd_norm, vd_cov = aggregate_sub_metrics([(0.55, rv_s), (0.45, div_s)])
    vd_parts = []
    if snap and snap.get("pe"):
        vd_parts.append(f"P/E {snap['pe']:.1f}x")
    if dy and dy > 0:
        vd_parts.append(f"Div {dy:.1f}%")
    vd_sum = " · ".join(vd_parts) if vd_parts else "Valuation N/A"

    return finalize_item(
        stock,
        "MONTHLY",
        [
            {"id": "monthly_forecast", "title": "Forecast & Earnings", "short_label": "Fcast", "weight": 40.0, "norm": f_norm, "cov": f_cov, "summary": f_sum, "critical": True},
            {"id": "monthly_tech", "title": "50-DMA Trend", "short_label": "Trend", "weight": 30.0, "norm": t_norm, "cov": t_cov, "summary": t_sum, "critical": False},
            {"id": "monthly_val_div", "title": "Value & Dividend", "short_label": "Val", "weight": 30.0, "norm": vd_norm, "cov": vd_cov, "summary": vd_sum, "critical": False},
        ],
        chips,
        trap_pen=value_trap_penalty(snap, tech, is_yearly=False),
    )


def score_yearly(stock: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    snap = stock.get("fundamentals")
    if not snap:
        return None
    tech = stock.get("technicals")
    bench = stock.get("sector_benchmark") or {}
    chips: List[Dict[str, Any]] = []

    # Pillar 1: Core Fundamentals (50)
    roe = snap.get("median_roe_3y") or snap.get("latest_roe")
    roe_s = piecewise_score(roe, [(0.0, 0.05), (8.0, 0.35), (15.0, 0.68), (22.0, 0.90), (30.0, 1.00)])
    if roe is not None and roe >= 20.0:
        chips.append({"label": f"ROE {min(99, round(roe))}%", "tone": "GOLD", "priority": 91.0})
    sec_eff = (
        piecewise_score(snap.get("latest_roa"), [(0.3, 0.15), (0.8, 0.50), (1.4, 0.80), (2.2, 1.00)])
        if snap.get("is_financial")
        else piecewise_score(snap.get("median_roce_3y") or snap.get("latest_roce"), [(0.0, 0.05), (10.0, 0.42), (18.0, 0.78), (26.0, 1.00)])
    )
    cap_eff, _ = aggregate_sub_metrics([(0.60, roe_s), (0.40, sec_eff)])

    rev_c = snap.get("rev_cagr_3y")
    eps_c = snap.get("eps_cagr_3y") or snap.get("latest_eps_yoy")
    rev_s = piecewise_score(rev_c, [(-10.0, 0.05), (0.0, 0.28), (10.0, 0.62), (18.0, 0.85), (28.0, 1.00)])
    eps_s = piecewise_score(eps_c, [(-15.0, 0.05), (0.0, 0.25), (10.0, 0.60), (20.0, 0.88), (32.0, 1.00)])
    st_s = (
        piecewise_score(snap["profitable_years"] / snap["total_years"], [(0.4, 0.20), (0.75, 0.65), (1.0, 1.00)])
        if snap.get("total_years", 0) >= 2
        else None
    )
    if eps_c is not None and eps_c >= 16.0:
        chips.append({"label": f"EPS CAGR +{min(200, round(eps_c))}%", "tone": "POSITIVE", "priority": 88.0})
    growth, _ = aggregate_sub_metrics([(0.35, rev_s), (0.40, eps_s), (0.25, st_s)])

    if snap.get("is_financial"):
        ea_s = piecewise_score(snap.get("equity_to_assets"), [(3.5, 0.20), (6.0, 0.62), (8.5, 0.88), (12.0, 1.00)])
        bv_s = piecewise_score(snap.get("bv_cagr_3y"), [(0.0, 0.25), (10.0, 0.65), (18.0, 0.92), (25.0, 1.00)])
        bs_s, _ = aggregate_sub_metrics([(0.55, ea_s), (0.45, bv_s)])
    else:
        if snap.get("is_net_cash"):
            chips.append({"label": "Net Cash", "tone": "POSITIVE", "priority": 82.0})
            de_s = 1.00
        else:
            de_s = piecewise_score(snap.get("debt_to_equity"), [(0.0, 1.00), (0.35, 0.90), (0.75, 0.68), (1.30, 0.40), (2.50, 0.10)])
        icr_s = piecewise_score(snap.get("interest_coverage"), [(1.0, 0.15), (3.0, 0.55), (6.0, 0.85), (12.0, 1.00)])
        cr_s = piecewise_score(snap.get("current_ratio"), [(0.7, 0.20), (1.2, 0.62), (1.8, 0.90), (2.5, 1.00)])
        bs_s, _ = aggregate_sub_metrics([(0.55, de_s), (0.25, icr_s), (0.20, cr_s)])

    nm = snap.get("latest_net_margin")
    med_nm = bench.get("median_net_margin")
    nm_s = (
        piecewise_score(nm / med_nm, [(0.2, 0.12), (0.7, 0.48), (1.0, 0.72), (1.4, 0.94), (1.8, 1.00)])
        if (nm is not None and med_nm and med_nm > 0)
        else piecewise_score(nm, [(0.0, 0.10), (6.0, 0.48), (14.0, 0.80), (22.0, 1.00)])
    )
    cf_s = piecewise_score(snap.get("ocf_to_ni"), [(-0.2, 0.08), (0.4, 0.45), (0.85, 0.82), (1.15, 1.00)])
    pio = snap.get("piotroski")
    pio_s = piecewise_score(pio, [(2.0, 0.15), (5.0, 0.55), (7.0, 0.86), (9.0, 1.00)])
    if pio is not None and pio >= 7:
        chips.append({"label": f"F-Score {pio}/9", "tone": "INFO", "priority": 79.0})
    mc_s, _ = aggregate_sub_metrics([(0.35, nm_s), (0.40, cf_s), (0.25, pio_s)])

    f_norm, f_cov = aggregate_sub_metrics([(0.30, cap_eff), (0.28, growth), (0.22, bs_s), (0.20, mc_s)])
    f_parts = []
    if roe is not None:
        f_parts.append(f"ROE {roe:.0f}%")
    if eps_c is not None:
        f_parts.append(f"CAGR {eps_c:+.0f}%")
    f_sum = " · ".join(f_parts) if f_parts else "Core Quality"

    # Pillar 2: Intrinsic Value & GARP (30)
    up = effective_upside(stock)
    int_s = score_forecast_and_consensus(stock, up, chips, monthly_boost=False)
    rv_s = score_relative_valuation(snap, bench, chips)
    peg = snap.get("peg")
    peg_s = None
    if peg is not None and peg > 0:
        if peg <= 0.85:
            chips.append({"label": f"PEG {peg:.2f}", "tone": "GOLD", "priority": 80.0})
        peg_s = piecewise_score(peg, [(0.4, 1.00), (0.9, 0.85), (1.4, 0.60), (2.2, 0.28), (3.5, 0.08)])
    garp_s, _ = aggregate_sub_metrics([(0.60, rv_s), (0.40, peg_s)])
    v_norm, v_cov = aggregate_sub_metrics([(0.55, int_s), (0.45, garp_s)])
    v_sum = f"Upside {up:+.0f}%" if up is not None else (f"P/E {snap['pe']:.1f}x" if snap.get("pe") else "Valuation N/A")

    # Pillar 3: Dividends & 200-DMA (20)
    dy = effective_div_yield(stock)
    dy_s = piecewise_score(dy, [(0.0, 0.12), (3.0, 0.45), (6.0, 0.72), (10.0, 0.92), (14.0, 1.00)])
    cons = snap.get("div_consistency_5y", 0)
    cons_s = piecewise_score(float(cons), [(0.0, 0.15), (2.0, 0.50), (4.0, 0.85), (5.0, 1.00)]) if (cons > 0 or dy is not None) else None
    if dy is not None and dy >= 6.5:
        lbl = f"Div {dy:.1f}% ({cons}Y)" if cons >= 4 else f"Div {dy:.1f}%"
        chips.append({"label": lbl, "tone": "POSITIVE", "priority": 84.0})
    div_rel, _ = aggregate_sub_metrics([(0.55, dy_s), (0.45, cons_s)])

    st_norm = None
    if tech:
        ma200 = tech.get("sma200") or tech.get("ema200")
        d200_s = None
        if ma200 and ma200 > 0:
            dist = ((tech["close"] - ma200) / ma200) * 100.0
            if dist >= 0 and tech.get("ema200_rising"):
                chips.append({"label": "200-DMA Uptrend", "tone": "INFO", "priority": 75.0})
            b = piecewise_score(dist, [(-25.0, 0.15), (-5.0, 0.45), (0.0, 0.70), (8.0, 0.92), (22.0, 0.95), (45.0, 0.72)]) or 0.50
            d200_s = clamp(b + (0.08 if tech.get("ema200_rising") else 0.0) + (0.06 if tech.get("ema50_above_ema200") else 0.0), 0.05, 1.0)
        r1y_s = piecewise_score(tech.get("return_1y"), [(-30.0, 0.12), (0.0, 0.48), (18.0, 0.78), (40.0, 0.96), (80.0, 0.88)])
        st_norm, _ = aggregate_sub_metrics([(0.65, d200_s), (0.35, r1y_s)])

    dt_norm, dt_cov = aggregate_sub_metrics([(0.55, div_rel), (0.45, st_norm)])
    dt_sum = f"Div {dy:.1f}%" if (dy and dy >= 3.0) else ("Above 200-DMA" if (tech and tech.get("sma200") and tech["close"] > tech["sma200"]) else "Structural")

    return finalize_item(
        stock,
        "YEARLY",
        [
            {"id": "yearly_quality", "title": "Core Quality", "short_label": "Qual", "weight": 50.0, "norm": f_norm, "cov": f_cov, "summary": f_sum, "critical": True},
            {"id": "yearly_valuation", "title": "Intrinsic Value", "short_label": "Val", "weight": 30.0, "norm": v_norm, "cov": v_cov, "summary": v_sum, "critical": False},
            {"id": "yearly_div_trend", "title": "Div & 200-DMA", "short_label": "Div/LT", "weight": 20.0, "norm": dt_norm, "cov": dt_cov, "summary": dt_sum, "critical": False},
        ],
        chips,
        trap_pen=value_trap_penalty(snap, tech, is_yearly=True),
    )


def evaluate_horizon(stocks: List[Dict[str, Any]], horizon: str, market_date: str) -> Dict[str, Any]:
    scorer = {"WEEKLY": score_weekly, "MONTHLY": score_monthly, "YEARLY": score_yearly}[horizon]
    raw_scored: List[Dict[str, Any]] = []
    filtered_out = 0
    for st in stocks:
        if not is_eligible(st, horizon):
            filtered_out += 1
            continue
        item = scorer(st)
        if item is not None:
            raw_scored.append(item)
        else:
            filtered_out += 1

    # Cross-sectional percentile calibration (88% absolute + 12% universe rank)
    if len(raw_scored) >= 10:
        asc = sorted(it["total_score"] for it in raw_scored)
        denom = max(1.0, float(len(asc) - 1))
        for it in raw_scored:
            # last index <= score
            r_idx = 0
            for idx, v in enumerate(asc):
                if v <= it["total_score"]:
                    r_idx = idx
            pct_rank = (r_idx / denom) * 100.0
            blended = round1(clamp(it["total_score"] * 0.88 + pct_rank * 0.12, 0.0, 100.0))
            it["total_score"] = blended
            it["conviction_label"] = conviction_label(blended)

    raw_scored.sort(
        key=lambda x: (-x["total_score"], -x["data_coverage_pct"], -x["avg_turnover_20d_pkr"], -x["market_cap_pkr"], x["symbol"])
    )

    top20 = []
    for idx, it in enumerate(raw_scored[:20], start=1):
        copy_it = dict(it)
        copy_it["rank"] = idx
        top20.append(copy_it)

    shariah_top20 = []
    for idx, it in enumerate([x for x in raw_scored if x["is_shariah"]][:20], start=1):
        copy_it = dict(it)
        copy_it["rank"] = idx
        shariah_top20.append(copy_it)

    top10 = top20[:10]
    avg_score = round1(sum(x["total_score"] for x in top10) / len(top10)) if top10 else 0.0
    upsides = [x["forecast_upside_pct"] for x in top10 if x.get("forecast_upside_pct") is not None]
    avg_up = round1(sum(upsides) / len(upsides)) if upsides else None

    return {
        "horizon": horizon,
        "total_universe_evaluated": len(stocks),
        "eligible_count": len(raw_scored),
        "filtered_out_count": filtered_out,
        "average_top10_score": avg_score,
        "average_top10_upside_pct": avg_up,
        "data_as_of_label": f"Global Sync · {market_date}",
        "top20": top20,
        "shariah_top20": shariah_top20,
    }


def parse_days_from_today(date_str: Optional[str], ref_date: datetime.date) -> Optional[int]:
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%b %d, %Y", "%d-%m-%Y"):
        try:
            dt = datetime.datetime.strptime(str(date_str).strip(), fmt).date()
            return (dt - ref_date).days
        except ValueError:
            continue
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate canonical multi-horizon Top Picks JSON for PakX")
    parser.add_argument("--assets-dir", default="data", help="Directory containing JSON feeds & output top_picks.json")
    parser.add_argument("--fundamentals", default="", help="Optional explicit path to PSX fundamentals DB/JSON")
    parser.add_argument("--output", default="", help="Optional explicit output path (defaults to <assets-dir>/top_picks.json)")
    parser.add_argument("--max-eod", type=int, default=160, help="Max liquid PSX symbols to fetch live EOD candles for")
    parser.add_argument("--offline", action="store_true", help="Skip live PSX EOD HTTP calls (use local files only)")
    args = parser.parse_args()

    assets_dir = args.assets_dir
    os.makedirs(assets_dir, exist_ok=True)
    out_path = args.output or os.path.join(assets_dir, "top_picks.json")

    # 1. Load fundamentals
    fund_candidates = [
        args.fundamentals,
        os.path.join(assets_dir, "PSX_All_Fundamentals.db.gz"),
        os.path.join(assets_dir, "PSX_All_Fundamentals.db.xz"),
        os.path.join(assets_dir, "PSX_All_Fundamentals.json"),
        "PSX_All_Fundamentals.db.gz",
        "PSX_All_Fundamentals.json",
        "app/PSX_All_Fundamentals.json",
        "fundamentals_pack/src/main/assets/PSX_All_Fundamentals.db.xz",
        "../fundamentals_pack/src/main/assets/PSX_All_Fundamentals.db.xz",
    ]
    fundamentals_map = load_fundamentals(fund_candidates)
    print(f"[top-picks] loaded fundamentals for {len(fundamentals_map)} stocks")

    # 2. Load intelligence & price feeds (check assets_dir then fallback to app/src/main/assets)
    def load_feed(filename: str) -> Any:
        for base in (assets_dir, "data", "app/src/main/assets", "../app/src/main/assets"):
            data = load_json_safe(os.path.join(base, filename))
            if data is not None:
                return data
        return None

    daily_prices = load_feed("psx_daily_prices.json") or {}
    daily_stocks = daily_prices.get("stocks") or {}
    market_date = str(daily_prices.get("market_date") or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"))

    consensus_feed = load_feed("consensus_estimates.json") or {}
    consensus_map = {str(k).upper(): v for k, v in (consensus_feed.get("estimates") or {}).items()}
    forecast_feed = load_feed("forecast_summaries.json") or {}
    forecast_summaries_map = {str(k).upper(): v for k, v in (forecast_feed.get("summaries") or {}).items()}
    if forecast_summaries_map:
        print(f"[top-picks] loaded canonical ForecastEngine summaries for {len(forecast_summaries_map)} stocks")

    macro_cal = load_feed("macro_calendar.json") or {}
    insiders_feed = load_feed("insider_and_shareholding.json") or {}
    defaulter_feed = load_feed("defaulter_segment.json") or {}
    filings_feed = load_feed("psx_filings_parsed.json") or {}

    today_date = datetime.datetime.now(datetime.timezone.utc).date()

    defaulter_syms = {str(k).strip().upper() for k in (defaulter_feed.get("flagged_stocks") or {}).keys()}
    board_days_map: Dict[str, int] = {}
    for ev in (macro_cal.get("upcoming_board_meetings") or []):
        sym = str(ev.get("symbol") or "").strip().upper()
        d = parse_days_from_today(ev.get("date"), today_date)
        if sym and d is not None and 0 <= d <= 45:
            if sym not in board_days_map or d < board_days_map[sym]:
                board_days_map[sym] = d

    insider_action_map: Dict[str, str] = {}
    ins_counts: Dict[str, List[int]] = {}
    for tx in (insiders_feed.get("insider_transactions") or []):
        sym = str(tx.get("symbol") or "").strip().upper()
        act = str(tx.get("action") or "").lower()
        if not sym:
            continue
        c = ins_counts.setdefault(sym, [0, 0])
        if "buy" in act:
            c[0] += 1
        elif "sell" in act:
            c[1] += 1
    for sym, (b, s) in ins_counts.items():
        if b > s:
            insider_action_map[sym] = "BUY"
        elif s > b:
            insider_action_map[sym] = "SELL"

    recent_filings_syms = {
        str(f.get("symbol") or "").strip().upper()
        for f in (filings_feed.get("filings") or [])
        if f.get("symbol")
    }

    # 3. Build unified symbol list & prioritize top liquid symbols for EOD candle fetch
    all_symbols = sorted(set(fundamentals_map.keys()) | {str(k).strip().upper() for k in daily_stocks.keys()})
    print(f"[top-picks] unified PSX universe: {len(all_symbols)} symbols")

    eod_candles: Dict[str, List[Dict[str, float]]] = {}
    if not args.offline and args.max_eod > 0:
        init_psx_session()
        def priority_key(sym: str) -> float:
            ds = daily_stocks.get(sym) or {}
            listed = ds.get("listed_in") or []
            is_kse = "KSE100" in listed or bool((fundamentals_map.get(sym) or {}).get("in_kse100"))
            px = to_float(ds.get("close")) or 0.0
            vol = to_float(ds.get("volume")) or 0.0
            return (1e12 if is_kse else 0.0) + (px * vol)

        to_fetch = sorted(all_symbols, key=priority_key, reverse=True)[: args.max_eod]
        print(f"[top-picks] fetching live PSX EOD candles for top {len(to_fetch)} liquid stocks…")
        with ThreadPoolExecutor(max_workers=10) as ex:
            futs = {ex.submit(fetch_eod_candles, sym): sym for sym in to_fetch}
            for fut in as_completed(futs):
                sym = futs[fut]
                res = fut.result()
                if len(res) >= 15:
                    eod_candles[sym] = res
        print(f"[top-picks] received EOD history for {len(eod_candles)} stocks")

    # 4. Extract fundamentals & compute sector benchmarks
    snapshots: Dict[str, Dict[str, Any]] = {}
    sector_pes: Dict[str, List[float]] = {}
    sector_margins: Dict[str, List[float]] = {}

    for sym in all_symbols:
        ds = daily_stocks.get(sym) or {}
        rec = fundamentals_map.get(sym)
        candles = eod_candles.get(sym) or []
        price = (
            to_float(ds.get("close"))
            or (candles[-1]["close"] if candles else None)
            or to_float((rec or {}).get("current_price_implied"))
            or 0.0
        )
        if price <= 0.0:
            continue
        sector = str(ds.get("sector") or ((rec or {}).get("sa_company") or {}).get("Sector") or "General").strip()
        snap = extract_fundamental_snapshot(sym, rec, price, sector, 0.0)
        if snap:
            snapshots[sym] = snap
            if snap.get("pe") and 1.5 <= snap["pe"] <= 80.0:
                sector_pes.setdefault(sector, []).append(snap["pe"])
            if snap.get("latest_net_margin") is not None and -50.0 <= snap["latest_net_margin"] <= 75.0:
                sector_margins.setdefault(sector, []).append(snap["latest_net_margin"])

    sector_benchmarks = {
        sec: {
            "median_pe": safe_median(sector_pes.get(sec, [])),
            "median_net_margin": safe_median(sector_margins.get(sec, [])),
        }
        for sec in set(sector_pes.keys()) | set(sector_margins.keys())
    }

    # 5. Assemble unified stock inputs
    stock_inputs: List[Dict[str, Any]] = []
    stocks_with_tech = 0
    stocks_with_forecast = 0

    for sym in all_symbols:
        ds = daily_stocks.get(sym) or {}
        rec = fundamentals_map.get(sym)
        candles = eod_candles.get(sym) or []
        price = (
            to_float(ds.get("close"))
            or (candles[-1]["close"] if candles else None)
            or to_float((rec or {}).get("current_price_implied"))
            or 0.0
        )
        if price <= 0.0:
            continue

        name = str(ds.get("company_name") or (rec or {}).get("name") or sym).strip()
        sector = str(ds.get("sector") or ((rec or {}).get("sa_company") or {}).get("Sector") or "PSX Equity").strip()
        listed = [str(x).upper() for x in (ds.get("listed_in") or [])]
        is_kse100 = "KSE100" in listed or bool((rec or {}).get("in_kse100"))
        is_shariah = (
            "KMI30" in listed
            or "KMIALLSHR" in listed
            or "MII30" in listed
            or "compliant" in str(((rec or {}).get("sa_company") or {}).get("Shariah") or "").lower()
        )

        tech = compute_technicals(candles, price)
        if tech:
            stocks_with_tech += 1

        snap = snapshots.get(sym)
        bench = sector_benchmarks.get(sector)
        fc_entry = forecast_summaries_map.get(sym)
        if fc_entry and not fc_entry.get("isForecastUnusable"):
            f_up = to_float(fc_entry.get("upsidePct"))
            f_tp = to_float(fc_entry.get("targetPriceP50"))
            f_conf = int(to_float(fc_entry.get("confidenceScore")) or 75)
            fwd_div = to_float(fc_entry.get("forwardDividendYieldPct"))
            if snap is not None and snap.get("dividend_yield") is None and fwd_div is not None and 0.0 <= fwd_div <= 45.0:
                snap["dividend_yield"] = fwd_div
        else:
            f_up, f_tp, f_conf = compute_intrinsic_forecast_upside(snap, price, (bench or {}).get("median_pe"))

        cons = consensus_map.get(sym) or {}
        c_tp = to_float(cons.get("target_price_pkr"))
        c_up = to_float(cons.get("implied_upside_pct"))
        if c_up is None and c_tp and c_tp > 0 and price > 0:
            c_up = ((c_tp - price) / price) * 100.0
        if f_up is not None or c_up is not None:
            stocks_with_forecast += 1

        today_vol = int(to_float(ds.get("volume")) or (candles[-1]["volume"] if candles else 0))
        avg_vol_20 = int((tech or {}).get("avg_volume_20d") or today_vol)
        ex_div_days = parse_days_from_today((snap or {}).get("last_ex_div_date"), today_date)
        if ex_div_days is not None and not (0 <= ex_div_days <= 45):
            ex_div_days = None

        stock_inputs.append({
            "symbol": sym,
            "name": name,
            "sector": sector,
            "price": price,
            "day_change": to_float(ds.get("change")) or 0.0,
            "day_change_pct": to_float(ds.get("change_pct")) or 0.0,
            "today_volume": today_vol,
            "avg_volume_20d": avg_vol_20,
            "turnover_today": price * today_vol,
            "avg_turnover_20d": price * avg_vol_20,
            "market_cap": (snap or {}).get("market_cap_pkr") or 0.0,
            "is_kse100": is_kse100,
            "is_shariah": is_shariah,
            "fundamentals": snap,
            "sector_benchmark": bench,
            "technicals": tech,
            "forecast_upside": f_up,
            "forecast_target": f_tp,
            "forecast_confidence": f_conf,
            "consensus_upside": c_up,
            "consensus_target": c_tp,
            "consensus_rating": cons.get("consensus_rating"),
            "board_meeting_days": board_days_map.get(sym),
            "ex_div_days": ex_div_days,
            "has_recent_filing": sym in recent_filings_syms,
            "insider_action": insider_action_map.get(sym),
            "is_defaulter": sym in defaulter_syms,
        })

    # 6. Score all 3 horizons & tag cross-horizon confluence
    weekly = evaluate_horizon(stock_inputs, "WEEKLY", market_date)
    monthly = evaluate_horizon(stock_inputs, "MONTHLY", market_date)
    yearly = evaluate_horizon(stock_inputs, "YEARLY", market_date)

    w_set = {x["symbol"] for x in weekly["top20"]}
    m_set = {x["symbol"] for x in monthly["top20"]}
    y_set = {x["symbol"] for x in yearly["top20"]}

    for res in (weekly, monthly, yearly):
        for bucket in ("top20", "shariah_top20"):
            for it in res[bucket]:
                s = it["symbol"]
                it["multi_horizon_count"] = (1 if s in w_set else 0) + (1 if s in m_set else 0) + (1 if s in y_set else 0)

    payload = {
        "engine_version": ENGINE_VERSION,
        "source": "github_actions_canonical",
        "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "market_date": market_date,
        "stocks_with_technicals": stocks_with_tech,
        "stocks_with_forecasts": stocks_with_forecast,
        "weekly": weekly,
        "monthly": monthly,
        "yearly": yearly,
    }

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    w10 = [x["symbol"] for x in weekly["top20"][:10]]
    m10 = [x["symbol"] for x in monthly["top20"][:10]]
    y10 = [x["symbol"] for x in yearly["top20"][:10]]
    print(f"[top-picks] wrote {out_path} ({os.path.getsize(out_path):,} bytes)")
    print(f"[top-picks] Weekly  Top 5: {w10[:5]} (eligible={weekly['eligible_count']})")
    print(f"[top-picks] Monthly Top 5: {m10[:5]} (eligible={monthly['eligible_count']})")
    print(f"[top-picks] Yearly  Top 5: {y10[:5]} (eligible={yearly['eligible_count']})")
    print(f"[top-picks] Overlap W∩Y={len(set(w10) & set(y10))}/10, W∩M={len(set(w10) & set(m10))}/10, M∩Y={len(set(m10) & set(y10))}/10")


if __name__ == "__main__":
    main()

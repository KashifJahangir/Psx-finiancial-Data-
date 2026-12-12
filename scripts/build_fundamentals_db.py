import argparse
import gzip
import json
import os
import sqlite3
import tempfile
import time


def to_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        cleaned = str(val).replace(",", "").replace("%", "").strip()
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def extract_records(raw_data) -> list[dict]:
    if isinstance(raw_data, dict):
        if isinstance(raw_data.get("stocks"), list):
            return [r for r in raw_data["stocks"] if isinstance(r, dict)]
        # Fallback if keyed by symbol map
        records = []
        for sym, val in raw_data.items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault("symbol", sym)
                records.append(item)
        return records
    if isinstance(raw_data, list):
        return [r for r in raw_data if isinstance(r, dict)]
    return []


def build_sqlite_gz(json_path: str, out_gz_path: str) -> None:
    if not os.path.exists(json_path):
        raise FileNotFoundError(f"Input JSON not found: {json_path}")

    t0 = time.time()
    raw_mb = os.path.getsize(json_path) / (1024 * 1024)
    print(f"1. Loading {json_path} ({raw_mb:.2f} MB)...")

    with open(json_path, "r", encoding="utf-8") as f:
        raw_data = json.load(f)

    records = extract_records(raw_data)
    if len(records) <= 10:
        raise RuntimeError(f"Aborted: found only {len(records)} stock records in {json_path}.")
    print(f"   Parsed {len(records)} stock records in {time.time() - t0:.2f}s.")

    now_ms = int(time.time() * 1000)
    rows_to_insert = []
    seen_symbols = set()

    for rec in records:
        raw_sym = str(rec.get("symbol") or "").strip()
        clean_sym = raw_sym.replace(".PSX", "").replace(".psx", "").strip().upper()
        if not clean_sym or clean_sym in seen_symbols:
            continue
        seen_symbols.add(clean_sym)

        name = rec.get("name")
        name_str = str(name).strip() if name is not None else None

        sa_comp = rec.get("saCompany") or rec.get("sa_company")
        sector = sa_comp.get("Sector") if isinstance(sa_comp, dict) else None
        sector_str = str(sector).strip() if sector is not None else None

        mcap = to_float(rec.get("marketCap000s") if "marketCap000s" in rec else rec.get("market_cap_000s"))
        ff_pct = to_float(rec.get("freeFloatPct") if "freeFloatPct" in rec else rec.get("free_float_pct"))

        # Compact JSON payload minimizes SQLite & GZIP footprint while preserving all fields for Gson
        payload = json.dumps(rec, separators=(",", ":"), ensure_ascii=False)
        rows_to_insert.append((clean_sym, name_str, sector_str, mcap, ff_pct, payload, now_ms))

    fd, temp_db_path = tempfile.mkstemp(prefix="pakx_fundamentals_", suffix=".db")
    os.close(fd)

    try:
        print(f"2. Writing SQLite database ({len(rows_to_insert)} unique symbols)...")
        conn = sqlite3.connect(temp_db_path)
        try:
            # Self-contained DELETE journal mode required for Android SQLiteDatabase.OPEN_READONLY
            conn.execute("PRAGMA page_size = 4096;")
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.execute("PRAGMA synchronous = OFF;")
            conn.execute("PRAGMA user_version = 1;")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_records (
                    symbol TEXT PRIMARY KEY,
                    name TEXT,
                    sector TEXT,
                    market_cap_000s REAL,
                    free_float_pct REAL,
                    json_payload TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_stock_sector ON stock_records(sector)"
            )

            conn.executemany(
                """
                INSERT OR REPLACE INTO stock_records
                (symbol, name, sector, market_cap_000s, free_float_pct, json_payload, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            conn.commit()
            conn.execute("VACUUM;")
        finally:
            conn.close()

        db_mb = os.path.getsize(temp_db_path) / (1024 * 1024)
        print(f"   Uncompressed SQLite size: {db_mb:.2f} MB. Compressing with GZIP level 9...")

        os.makedirs(os.path.dirname(out_gz_path) or ".", exist_ok=True)
        temp_gz_path = out_gz_path + ".tmp"
        with open(temp_db_path, "rb") as f_in, open(temp_gz_path, "wb") as raw_out:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=9, mtime=0) as gz_out:
                while True:
                    chunk = f_in.read(1024 * 1024)
                    if not chunk:
                        break
                    gz_out.write(chunk)

        os.replace(temp_gz_path, out_gz_path)
        gz_mb = os.path.getsize(out_gz_path) / (1024 * 1024)
        ratio = (raw_mb / gz_mb) if gz_mb > 0 else 0
        print(
            f"3. Done! Created {out_gz_path} ({gz_mb:.2f} MB vs {raw_mb:.2f} MB JSON — {ratio:.1f}x smaller) "
            f"in {time.time() - t0:.2f}s."
        )
    finally:
        if os.path.exists(temp_db_path):
            os.remove(temp_db_path)


def main():
    parser = argparse.ArgumentParser(description="Convert PSX_All_Fundamentals.json to PSX_All_Fundamentals.db.gz")
    parser.add_argument("--input", default="PSX_All_Fundamentals.json", help="Source fundamentals JSON path")
    parser.add_argument("--output", default="PSX_All_Fundamentals.db.gz", help="Output .db.gz path")
    args = parser.parse_args()
    build_sqlite_gz(args.input, args.output)


if __name__ == "__main__":
    main()

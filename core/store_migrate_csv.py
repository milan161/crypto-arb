# -*- coding: utf-8 -*-
"""把旧的 data\\funding_YYYYMMDD.csv 一次性导入 SQLite（data\\crypto_arb.db）。

背景：2026-12-19 起实时费率快照只写 SQLite，不再写 funding_*.csv。
本脚本把历史 CSV 补进 funding_snapshots，幂等（同 (ts, exchange, base) 不覆盖库里已有记录）。
CSV 的 time 是本地时间 HH:MM:SS，日期取文件名 funding_YYYYMMDD.csv，按本机时区换算 Unix 秒。

用法（在 crypto 根目录）:
    python src\\core\\store_migrate_csv.py --dry-run     # 只解析统计，不写库
    python src\\core\\store_migrate_csv.py               # 导入
    python src\\core\\store_migrate_csv.py --archive     # 导入后把已导入的 CSV 移到 data\\csv_archive\\
"""
import argparse
import csv
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

CORE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CORE_DIR))

import store  # noqa: E402
from config import DATA_DIR  # noqa: E402

BATCH = 5000


def parse_funding_csv(path, log=print):
    """产出 (ts, exchange, base, rate, interval_h, interval_known, apr)；跳过坏行并统计。"""
    date_s = path.stem.split("_", 1)[1]          # YYYYMMDD
    if len(date_s) != 8 or not date_s.isdigit():
        raise ValueError(f"文件名不是 funding_YYYYMMDD.csv：{path.name}")
    base_date = datetime.strptime(date_s, "%Y%m%d")
    bad = 0
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f)
        header = next(rd, None)
        for line_no, row in enumerate(rd, 2):
            try:
                if len(row) < 7:
                    raise ValueError("列数不足")
                t = datetime.strptime(row[0].strip(), "%H:%M:%S")
                ts = int(base_date.replace(hour=t.hour, minute=t.minute, second=t.second).timestamp())
                ex = row[1].strip()
                base = row[2].strip()
                if not ex or not base:
                    raise ValueError("空交易所或币名")
                rate = float(row[3])
                try:
                    ih = float(row[4]) if row[4].strip() else None
                except ValueError:
                    ih = None
                known = 1 if row[5].strip() not in ("", "0", "0.0", "False", "false") else 0
                apr = float(row[6])
                rows.append((ts, ex, base, rate, ih, known, apr))
            except Exception:  # noqa: BLE001
                bad += 1
                if bad <= 5:
                    log(f"  [跳过坏行] {path.name}:{line_no}: {row[:7]}")
    return rows, bad


def import_dir(csv_dir, db_path=None, dry_run=False, log=print):
    files = sorted(Path(csv_dir).glob("funding_*.csv"))
    if db_path is not None:
        store.DB_PATH = Path(db_path)
    total_rows = total_bad = total_inserted = 0
    details = []
    conn = None
    if not dry_run:
        store.init_db()
        conn = sqlite3.connect(str(store.DB_PATH), timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA synchronous = NORMAL")
    try:
        for p in files:
            rows, bad = parse_funding_csv(p, log=log)
            total_rows += len(rows)
            total_bad += bad
            inserted = 0
            if not dry_run and rows:
                before = conn.total_changes
                with conn:
                    for i in range(0, len(rows), BATCH):
                        conn.executemany(
                            "INSERT OR IGNORE INTO funding_snapshots"
                            "(ts, exchange, base, rate, interval_h, interval_known, apr) "
                            "VALUES (?,?,?,?,?,?,?)",
                            rows[i:i + BATCH],
                        )
                inserted = conn.total_changes - before
            total_inserted += inserted
            details.append((p.name, len(rows), bad, inserted))
            log(f"{p.name}: 解析 {len(rows)} 行，坏行 {bad}，新增 {inserted}")
    finally:
        if conn is not None:
            conn.close()
    return {"files": len(files), "rows": total_rows, "bad": total_bad,
            "inserted": total_inserted, "details": details}


def archive_csvs(csv_dir, archive_dir, log=print):
    src = Path(csv_dir)
    dst = Path(archive_dir)
    dst.mkdir(parents=True, exist_ok=True)
    moved = []
    for p in sorted(src.glob("funding_*.csv")):
        target = dst / p.name
        if target.exists():
            target = dst / (p.stem + "_dup" + p.suffix)
        shutil.move(str(p), str(target))
        moved.append(p.name)
    log(f"已归档 {len(moved)} 个 CSV -> {dst}")
    return moved


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv-dir", default=str(DATA_DIR))
    ap.add_argument("--db", default=None, help="覆盖数据库路径（默认 data\\crypto_arb.db）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--archive", action="store_true", help="导入成功后把 funding_*.csv 移到 data\\csv_archive\\")
    args = ap.parse_args()
    print(f"CSV 目录：{args.csv_dir}；数据库：{args.db or store.DB_PATH}；dry_run={args.dry_run}")
    res = import_dir(args.csv_dir, db_path=args.db, dry_run=args.dry_run)
    print(f"完成：{res['files']} 个文件，解析 {res['rows']} 行，坏行 {res['bad']}，新增入库 {res['inserted']} 行")
    if args.archive and not args.dry_run:
        archive_csvs(args.csv_dir, Path(args.csv_dir) / "csv_archive")


if __name__ == "__main__":
    main()

"""SQLite 持久化（只写本机 data\\crypto_arb.db，不入库）。

目的（教学 + 研究）：
  - 原来每轮资金费率只在 data\\funding_YYYYMMDD.csv，榜单点历史只留最近 120 点（重启/重写会丢）。
  - 这里把每轮原始费率快照、进场结论、跨所价差结果追加进 SQLite（WAL 模式），方便：
      1) 跨所价差持续性验证；
      2) 事后 SQL 查询 / 课堂练习；
      3) 以后执行层回放共用一份本地历史。
  - 2026-12-19 起按东哥要求停写 CSV（funding_*.csv / dashboard_*.csv），数据库是唯一落盘；旧 CSV 由 store_migrate_csv.py 导入。
  - 自动清理：funding_snapshots 保留 30 天、verdict/xspread 保留 180 天（每天最多检查一次），避免库无限长。
  - 2026-12-19 精简：删掉已下线的 gate/bitget 旧行（旧 CSV 仍在 data\\csv_archive\\ 作冷备份），保留期从 90 天改为 30 天。

设计约定（借 LOFarb 100_1 的教训）：
  - 数据库是唯一权威；路径只在 `DB_PATH` 定义一次，统一用 config.DATA_DIR；
  - 标准库 sqlite3，不用 ORM，表名/列名直接可读；
  - 写入失败由调用方捕获打印，不让持久化失败拖垮页面；
  - 新建库/已有库都要校验，不把 0 字节空库当正常库。
"""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager

from config import DATA_DIR

DB_PATH = DATA_DIR / "crypto_arb.db"
SCHEMA_VERSION = 1
FUNDING_KEEP_DAYS = 30      # 原始费率快照保留天数（10 分钟一轮约 22 万行/25~35MB 每天，30 天约 0.8~1 GB）
RUN_KEEP_DAYS = 180         # 进场结论/跨所价差保留天数
PRUNE_EVERY_SEC = 86400     # 清理检查间隔
_INIT_LOCK = threading.Lock()
_READY = False
_LAST_PRUNE_CHECK = [0.0]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- 每轮每所每个币的原始费率快照（对应 funding_YYYYMMDD.csv，同时多存几个字段）
CREATE TABLE IF NOT EXISTS funding_snapshots (
  ts             INTEGER NOT NULL,   -- 本轮时间（Unix 秒）
  exchange       TEXT    NOT NULL,
  base           TEXT    NOT NULL,
  rate           REAL    NOT NULL,   -- 单次费率
  interval_h     REAL,               -- 结算周期（小时）
  interval_known INTEGER NOT NULL DEFAULT 0,
  apr            REAL    NOT NULL,   -- 年化 = rate * (24/interval_h) * 365
  is_default     INTEGER,            -- 是否交易所默认基准费率（1/0，取不到为 NULL）
  vlm_usd        REAL,               -- 24h 成交额（该所提供时）
  mark           REAL,
  next_ts        INTEGER,            -- 下次结算时间（毫秒，原文）
  PRIMARY KEY (ts, exchange, base)
);
CREATE INDEX IF NOT EXISTS idx_funding_base_ts ON funding_snapshots(base, ts);
CREATE INDEX IF NOT EXISTS idx_funding_ex_ts   ON funding_snapshots(exchange, ts);

-- 每轮进场结论分布（对应 verdict_dump.json 的 count）
CREATE TABLE IF NOT EXISTS verdict_runs (
  ts        INTEGER PRIMARY KEY,
  at        TEXT,
  rows      INTEGER,
  n_do      INTEGER,
  n_careful INTEGER,
  n_wait    INTEGER,
  n_no      INTEGER
);

-- 每轮非"不做"结论明细（对应 verdict_dump.json 的 items）
CREATE TABLE IF NOT EXISTS verdict_items (
  ts              INTEGER NOT NULL,
  base            TEXT    NOT NULL,
  k               TEXT    NOT NULL,   -- do / careful / wait
  exchange        TEXT,               -- 做期现的那一家
  net_apr         REAL,               -- 小数（页面显示再 ×100）
  breakeven_days  REAL,
  vlm_usd         REAL,
  why             TEXT,
  PRIMARY KEY (ts, base)
);
CREATE INDEX IF NOT EXISTS idx_verdict_base_ts ON verdict_items(base, ts);

-- 跨所价差榜每轮统计（对应 xspread.json 的 stats）
CREATE TABLE IF NOT EXISTS xspread_runs (
  ts              INTEGER PRIMARY KEY,
  at              TEXT,
  both            INTEGER,
  dropped_default INTEGER,
  dropped_vlm     INTEGER,
  kept            INTEGER
);

-- 跨所价差榜每轮上榜行（对应 xspread.json 的 rows）
CREATE TABLE IF NOT EXISTS xspread_items (
  ts            INTEGER NOT NULL,
  base          TEXT    NOT NULL,
  short_ex      TEXT,
  long_ex       TEXT,
  gross_apr     REAL,
  net_taker     REAL,
  net_maker     REAL,
  breakeven_days REAL,
  vlm_min       REAL,
  bn_apr        REAL,
  hl_apr        REAL,
  bn_interval_h REAL,
  hl_interval_h REAL,
  PRIMARY KEY (ts, base)
);
CREATE INDEX IF NOT EXISTS idx_xspread_base_ts ON xspread_items(base, ts);
"""


def _connect():
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    """建表/升级（幂等）。已有 0 字节空库直接报错，不静默当新库用。"""
    global _READY
    with _INIT_LOCK:
        if _READY and DB_PATH.exists() and DB_PATH.stat().st_size > 0:
            return DB_PATH
        if DB_PATH.exists() and DB_PATH.stat().st_size == 0:
            raise RuntimeError(f"数据库文件是 0 字节空库，拒绝使用：{DB_PATH}")
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = _connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            with conn:
                conn.executescript(SCHEMA_SQL)
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if row is None:
                    conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
                else:
                    try:
                        ver = int(row["value"])
                    except (TypeError, ValueError):
                        raise RuntimeError(f"meta.schema_version 不是整数：{row['value']!r}")
                    if ver > SCHEMA_VERSION:
                        raise RuntimeError(f"数据库 schema 版本 {ver} 高于当前代码支持的 {SCHEMA_VERSION}，拒绝打开")
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('last_init_at', ?)", (str(int(time.time())),))
        finally:
            conn.close()
        _READY = True
        return DB_PATH


@contextmanager
def _tx():
    init_db()
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _as_optional_float(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _as_optional_int(v):
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


def prune_old(now=None, force=False):
    """删除超过保留期的旧数据。每天最多真正执行一次（meta.last_prune_at）。
    返回本次删除行数摘要；未到清理时间返回 None。"""
    now = int(now if now is not None else time.time())
    if not force and _LAST_PRUNE_CHECK[0] and now - int(_LAST_PRUNE_CHECK[0]) < PRUNE_EVERY_SEC:
        return None
    with _tx() as conn:
        if not force:
            row = conn.execute("SELECT value FROM meta WHERE key='last_prune_at'").fetchone()
            try:
                last = int(row["value"]) if row else 0
            except (TypeError, ValueError):
                last = 0
            if now - last < PRUNE_EVERY_SEC:
                _LAST_PRUNE_CHECK[0] = now
                return None
        f_cut = now - FUNDING_KEEP_DAYS * 86400
        r_cut = now - RUN_KEEP_DAYS * 86400
        n_f = conn.execute("DELETE FROM funding_snapshots WHERE ts < ?", (f_cut,)).rowcount
        n_v = conn.execute("DELETE FROM verdict_items WHERE ts < ?", (r_cut,)).rowcount
        n_vr = conn.execute("DELETE FROM verdict_runs WHERE ts < ?", (r_cut,)).rowcount
        n_x = conn.execute("DELETE FROM xspread_items WHERE ts < ?", (r_cut,)).rowcount
        n_xr = conn.execute("DELETE FROM xspread_runs WHERE ts < ?", (r_cut,)).rowcount
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('last_prune_at', ?)", (str(now),))
        _LAST_PRUNE_CHECK[0] = now
        return {"funding": n_f, "verdict_items": n_v, "verdict_runs": n_vr,
                "xspread_items": n_x, "xspread_runs": n_xr}


def _maybe_prune():
    """每 24 小时最多清理一次；失败只打印，不影响写入。"""
    try:
        res = prune_old()
        if res and any(res.values()):
            print(f"[存储] 清理过期数据：{res}")
    except Exception as e:  # noqa: BLE001
        print(f"[存储] 清理过期数据失败：{type(e).__name__}: {e}")


def record_funding_snapshot(ts, rows):
    """写入一轮原始费率快照（rows 与 _save_funding_snapshot 收到的一致）。返回写入行数。"""
    ts = int(ts)
    vals = []
    for r in rows or []:
        try:
            ex = str(r["exchange"])
            base = str(r["base"])
            rate = float(r["rate"])
            apr = float(r["apr"])
        except (KeyError, TypeError, ValueError):
            continue
        vals.append((
            ts, ex, base, rate,
            _as_optional_float(r.get("interval_h")),
            1 if r.get("interval_known") else 0,
            apr,
            None if r.get("is_default") is None else (1 if r.get("is_default") else 0),
            _as_optional_float(r.get("vlm_usd")),
            _as_optional_float(r.get("mark")),
            _as_optional_int(r.get("next_ts")),
        ))
    if not vals:
        return 0
    with _tx() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO funding_snapshots"
            "(ts, exchange, base, rate, interval_h, interval_known, apr, is_default, vlm_usd, mark, next_ts) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            vals,
        )
    _maybe_prune()
    return len(vals)


def record_verdict(ts, out):
    """写入一轮进场结论（out = _verdict_dump 的字典）。"""
    ts = int(ts)
    cnt = (out or {}).get("count") or {}
    rows = [r for r in ((out or {}).get("items") or []) if r.get("base") and r.get("k") in ("do", "careful", "wait")]

    def _pct_to_dec(v):
        # verdict_dump.json 的 net 是百分数（例如 12.5 表示 12.5%），库里统一存小数（0.125）
        f = _as_optional_float(v)
        return None if f is None else f / 100.0

    with _tx() as conn:
        conn.execute("DELETE FROM verdict_items WHERE ts=?", (ts,))
        conn.execute(
            "INSERT OR REPLACE INTO verdict_runs(ts, at, rows, n_do, n_careful, n_wait, n_no) VALUES (?,?,?,?,?,?,?)",
            (ts, str((out or {}).get("at") or ""), _as_optional_int((out or {}).get("rows")),
             _as_optional_int(cnt.get("do")) or 0, _as_optional_int(cnt.get("careful")) or 0,
             _as_optional_int(cnt.get("wait")) or 0, _as_optional_int(cnt.get("no")) or 0),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO verdict_items(ts, base, k, exchange, net_apr, breakeven_days, vlm_usd, why) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                (ts, str(r["base"]), str(r["k"]), r.get("exchange") or r.get("ex"),
                 _pct_to_dec(r.get("net")), _as_optional_float(r.get("be")),
                 None if r.get("vlm_m") is None else _as_optional_float(r.get("vlm_m")) * 1e6,
                 str(r.get("why") or "")[:500])
                for r in rows
            ],
        )
    return len(rows)


def record_xspread(ts, payload):
    """写入一轮跨所价差榜结果（payload = xspread.json 的字典）。"""
    ts = int(ts)
    st = (payload or {}).get("stats") or {}
    rows = (payload or {}).get("rows") or []
    with _tx() as conn:
        conn.execute("DELETE FROM xspread_items WHERE ts=?", (ts,))
        conn.execute(
            "INSERT OR REPLACE INTO xspread_runs(ts, at, both, dropped_default, dropped_vlm, kept) VALUES (?,?,?,?,?,?)",
            (ts, str((payload or {}).get("at") or ""), _as_optional_int(st.get("both")),
             _as_optional_int(st.get("dropped_default")), _as_optional_int(st.get("dropped_vlm")),
             _as_optional_int(st.get("kept")) if st.get("kept") is not None else len(rows)),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO xspread_items"
            "(ts, base, short_ex, long_ex, gross_apr, net_taker, net_maker, breakeven_days, vlm_min, "
            " bn_apr, hl_apr, bn_interval_h, hl_interval_h) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (ts, str(r.get("base")), r.get("short_ex"), r.get("long_ex"),
                 _as_optional_float(r.get("gross_apr")), _as_optional_float(r.get("net_taker")),
                 _as_optional_float(r.get("net_maker")), _as_optional_float(r.get("breakeven_days")),
                 _as_optional_float(r.get("vlm_min")), _as_optional_float(r.get("bn_apr")),
                 _as_optional_float(r.get("hl_apr")), _as_optional_float(r.get("bn_interval_h")),
                 _as_optional_float(r.get("hl_interval_h")))
                for r in rows if r.get("base")
            ],
        )
    return len(rows)


def xspread_history(hours=24, base=None):
    """最近 N 小时跨所价差榜每次上榜记录（按时间倒序）。给持续性验证/课堂 SQL 用。"""
    init_db()
    since = int(time.time() - float(hours) * 3600)
    sql = "SELECT * FROM xspread_items WHERE ts >= ?"
    args = [since]
    if base:
        sql += " AND base = ?"
        args.append(str(base))
    sql += " ORDER BY ts DESC, base"
    with _tx() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def xspread_summary(hours=None, now=None):
    """跨所价差持续性汇总：统计窗口内每轮榜单（xspread_runs）和每个币上榜情况（xspread_items）。
    hours=None / 0 表示不设起始时间（库里全部历史）。返回 {rounds, first_ts, last_ts, since, now, bases{}}。"""
    init_db()
    now = int(now if now is not None else time.time())
    since = 0 if not hours else int(now - float(hours) * 3600)
    with _tx() as conn:
        rr = conn.execute(
            "SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b FROM xspread_runs WHERE ts >= ?", (since,)
        ).fetchone()
        rounds = int(rr["n"] or 0)
        first_ts, last_ts = rr["a"], rr["b"]
        bases = {}
        if rounds:
            q = """
                SELECT base, COUNT(*) rounds, MIN(ts) first_ts, MAX(ts) last_ts,
                       AVG(net_taker) avg_net_taker, AVG(net_maker) avg_net_maker,
                       MAX(net_taker) max_net_taker, MIN(net_taker) min_net_taker,
                       AVG(gross_apr) avg_gross_apr,
                       SUM(CASE WHEN net_taker > 0 THEN 1 ELSE 0 END) pos_rounds
                FROM xspread_items WHERE ts >= ? GROUP BY base
            """
            for r in conn.execute(q, (since,)).fetchall():
                d = dict(r)
                lr = conn.execute(
                    "SELECT * FROM xspread_items WHERE base=? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                    (d["base"], since),
                ).fetchone()
                if lr:
                    d["last"] = dict(lr)
                n = d["rounds"] or 0
                d["appear_pct"] = (n / rounds) if rounds else 0.0
                d["pos_share"] = ((d["pos_rounds"] or 0) / n) if n else 0.0
                bases[d["base"]] = d
    return {"rounds": rounds, "first_ts": first_ts, "last_ts": last_ts,
            "since": since or (first_ts or now), "now": now, "bases": bases}


def xspread_series(base, hours=None, now=None):
    """某币在窗口内每一轮的跨所价差记录（按时间正序）；没上榜的轮次字段为 None（保留轮次占位）。"""
    init_db()
    now = int(now if now is not None else time.time())
    since = 0 if not hours else int(now - float(hours) * 3600)
    q = """
        SELECT r.ts AS ts, i.base AS base, i.short_ex, i.long_ex, i.gross_apr, i.net_taker,
               i.net_maker, i.breakeven_days, i.vlm_min, i.bn_apr, i.hl_apr,
               i.bn_interval_h, i.hl_interval_h
        FROM xspread_runs r
        LEFT JOIN xspread_items i ON i.ts = r.ts AND i.base = ?
        WHERE r.ts >= ? ORDER BY r.ts
    """
    with _tx() as conn:
        return [dict(r) for r in conn.execute(q, (str(base), since)).fetchall()]


def summary():
    """库状态摘要（自检/接口/课堂演示用）。"""
    init_db()
    with _tx() as conn:
        def one(sql, args=()):
            return conn.execute(sql, args).fetchone()[0]
        return {
            "path": str(DB_PATH),
            "size_bytes": DB_PATH.stat().st_size if DB_PATH.exists() else 0,
            "schema_version": SCHEMA_VERSION,
            "funding_snapshots": one("SELECT COUNT(*) FROM funding_snapshots"),
            "funding_last_ts": one("SELECT MAX(ts) FROM funding_snapshots"),
            "verdict_runs": one("SELECT COUNT(*) FROM verdict_runs"),
            "verdict_items": one("SELECT COUNT(*) FROM verdict_items"),
            "xspread_runs": one("SELECT COUNT(*) FROM xspread_runs"),
            "xspread_items": one("SELECT COUNT(*) FROM xspread_items"),
        }

"""crypto-arb 仪表盘后端（FastAPI，端口见 .env 的 DASH_BACKEND_PORT，默认 8105）。

后台线程循环运行价差扫描（复用 core/day03_scanner 的逻辑），网页通过 /api/* 读取结果。
启动：双击程序根目录 start_dashboard.bat；或在程序根目录执行
    python src\\backend\\app.py
"""
import re
import os
import asyncio
import sys
import json
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

# 含 core/ 的目录（本地 = src/，ARM = 程序根），只用来放进 sys.path
SRC_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SRC_ROOT / "core"))

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402

import day03_scanner as sc  # noqa: E402
import funding as fd  # noqa: E402
import lp  # noqa: E402
import lp_sim  # noqa: E402
import basis_sim  # noqa: E402
import hl  # noqa: E402
import binance as bn  # noqa: E402
from config import DATA_DIR  # noqa: E402   # 币安线程/自检落盘用
import exit_sim  # noqa: E402
from config import LOG_DIR  # noqa: E402
import store  # noqa: E402   # 本地 SQLite 持久化（data/crypto_arb.db）

PORT = int(os.getenv("DASH_BACKEND_PORT", "8105"))   # 端口在 .env 配置，避开 ARB 下其他程序；ARM 上用 8106（8105 被宽基资金跟踪占用）
# 部署到 https://域名/crypto/ 时：DASH_BASE_PATH=/crypto。nginx 反代 location /crypto/ 时已去掉前缀（proxy_pass 末尾带 /），
# 所以后端内部路由不变；这里只用来告诉静态页"自己挂在哪"。本机开发保持空。
BASE_PATH = os.getenv("DASH_BASE_PATH", "").rstrip("/")
SERVE_DIST = os.getenv("DASH_SERVE_DIST", "") == "1"      # ARM 上设为 1：由本后端提供前端构建产物 dist
# 价差扫描线程（第一周的"现货跨所搬砖"）会独占一整套 ccxt 实例（约 220MB）。结论早已确定（净价差恒为负），
# 线上不需要它：线上（DASH_SERVE_DIST=1）默认不启动，本机默认开启；需要时可用 DASH_ENABLE_SCAN=1/0 强制。
ENABLE_SCAN = os.getenv("DASH_ENABLE_SCAN", "0" if SERVE_DIST else "1") != "0"
DIST_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"
HISTORY_LEN = 720    # 每个交易对保留最近 720 轮（约 3 小时）
FUNDING_INTERVAL_SEC = 120   # 资金费率每 2 分钟拉一轮（费率按小时/4h/8h 才变，不需要更快）
FUNDING_HISTORY_LEN = 720    # 每个币保留最近 720 个采样点（约 24 小时）
# 多时间窗平均年化：按每 2 分钟一点换算成点数。偶尔取数失败会漏点，所以是"约"；重启（每天 04:00）后从零累积，不足一个窗口的按已有点数算并标 n
FUND_WINDOWS = {"h1": 30, "h4": 120, "h24": 720}

FUND_LOCK = threading.Lock()
FUND = {
    "board": [],          # 最新一轮的汇总榜
    "per_ex": {},         # 各所这一轮是否成功、耗时、条数
    "rounds": 0,
    "last_at": None,
    "history": {},        # base -> deque[{t, <ex>: apr}]
    "params": {"hold_days": fd.HOLD_DAYS, "cost_pct": round(fd.round_trip_cost() * 100, 3),
               "exchanges": fd.DISPLAY_EXCHANGES,
               "fees": {k: {"spot_pct": (round(v["spot"]*100, 4) if v.get("spot") is not None else None), "perp_pct": round(v["perp"]*100, 4),
                            "spot_maker_pct": (round(v["spot_maker"]*100, 4) if v.get("spot_maker") is not None else None),
                            "perp_maker_pct": (round(v["perp_maker"]*100, 4) if v.get("perp_maker") is not None else None),
                            "verified": v["verified"]} for k, v in fd.EXCHANGE_FEES.items()},
               "fill_modes": {k: v["label"] for k, v in fd.FILL_MODES.items()},
               "default_fill_mode": fd.DEFAULT_FILL_MODE},
}

LP_INTERVAL_SEC = 600         # LP 数据每 10 分钟一轮：GeckoTerminal 免费版限流，宁可慢
LP_PAGES = 2                  # 每条链取前 2 页（约 40 个池）
LP_SIGMA_TOP = 40             # 每条链最多对 N 个池取日线算波动率；且只取 TVL≥LP_SIGMA_MIN_TVL 的池
LP_SIGMA_MIN_TVL = 500_000
LP_LOCK = threading.Lock()
LP = {"rows": [], "rounds": 0, "last_at": None, "pulse": deque(maxlen=30),
      "per_net": {}, "funding_bases": 0}

LOCK = threading.Lock()
STOP = threading.Event()
STATE = {
    "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "rounds": 0,
    "last_round_at": None,
    "round_seconds": None,
    "fail_count": 0,
    "exchanges": {},
    "latest": [],
    "history": {s: deque(maxlen=HISTORY_LEN) for s in sc.SYMBOLS},
    "stats": {s: {"n": 0, "pos": 0, "max_gross": None} for s in sc.SYMBOLS},
    "log_path": "",
}


def scan_loop():
    exs = sc.init_exchanges()
    with LOCK:
        STATE["exchanges"] = {e: ("ok" if e in exs else "failed") for e in sc.EXCHANGES}
    if len(exs) < 2:
        print("可用交易所不足两家，扫描未启动。")
        return

    # 2026-12-19：按东哥要求停写 dashboard_*.csv（第一周的现货跨所扫描早已验证不可行，也不在导航里；
    # 这里只保留内存里的最新一轮给 /api/spreads，不再落盘 CSV）。
    STATE["log_path"] = ""

    while not STOP.is_set():
        t0 = time.time()
        now = datetime.now().strftime("%H:%M:%S")
        rows, fails = [], 0
        for symbol in sc.SYMBOLS:
            quotes = sc.fetch_quotes(exs, symbol)
            listed = [e for e, ex in exs.items() if symbol in ex.markets]
            fails += len(set(listed) - set(quotes))
            if len(quotes) < 2:
                continue
            best = sc.evaluate(exs, symbol, quotes)[0]
            rows.append(best)

        with LOCK:
            for r in rows:
                s = r["symbol"]
                STATE["history"][s].append(
                    {"t": now, "gross": r["gross"], "net": r["net"], "buy": r["buy"], "sell": r["sell"]})
                st = STATE["stats"][s]
                st["n"] += 1
                st["pos"] += 1 if r["gross"] > 0 else 0
                st["max_gross"] = r["gross"] if st["max_gross"] is None else max(st["max_gross"], r["gross"])
            STATE["latest"] = rows
            STATE["rounds"] += 1
            STATE["fail_count"] += fails
            STATE["last_round_at"] = now
            STATE["round_seconds"] = round(time.time() - t0, 1)

        STOP.wait(sc.INTERVAL_SEC)




FUNDING_DB_SNAP_EVERY_SEC = 600   # 原始费率快照每 10 分钟写一次 SQLite；约 26MB/天（不再写 CSV；2 分钟一轮全量会约 130MB/天）
_db_snap_saved_at = [0.0]


def _save_funding_snapshot(rows, now, ts=None):
    """把这一轮每个币在每家的原始费率写入 data/crypto_arb.db（SQLite；CSV 已停写）。"""
    try:
        t = time.time()
        if t - _db_snap_saved_at[0] >= FUNDING_DB_SNAP_EVERY_SEC:
            store.record_funding_snapshot(int(ts) if ts is not None else int(t), rows)
            _db_snap_saved_at[0] = t
    except Exception as e:  # noqa: BLE001  SQLite 失败也不影响页面
        print(f"[存储] 费率快照写入 SQLite 失败：{type(e).__name__}: {e}")


HIST_FILE = DATA_DIR / "board_history.json"
HIST_KEEP_PTS = 120          # 落盘只存最近 120 点（够印证窗口用），省体积
HIST_MAX_AGE_S = 6 * 3600    # 启动读回时只认 6 小时内的点；再旧的是上次开机留下的，不能当"近 4 小时"
HIST_SAVE_EVERY_SEC = 600
_hist_saved_at = [0.0]


def _hist_save():
    """把榜单点历史（最近 120 点）写盘。写临时文件再替换，避免写一半被读到。点里的 t 是 'HH:MM:SS' 没有日期，所以另存绝对时间戳 ts。"""
    with FUND_LOCK:
        snap = {b: [dict(p) for p in list(dq)[-HIST_KEEP_PTS:]] for b, dq in FUND["history"].items()}
    out = {"saved_at": time.time(), "pts": snap}
    tmp = HIST_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, HIST_FILE)
    _hist_saved_at[0] = time.time()


def _hist_load():
    """启动时读回。整份文件的 saved_at 超过 6 小时就整体丢弃（点里没有绝对时间，只能按整份判断）。"""
    try:
        d = json.loads(HIST_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    age = time.time() - float(d.get("saved_at", 0))
    if age > HIST_MAX_AGE_S:
        print(f"[资金费率] 榜单点历史是 {age/3600:.1f} 小时前存的，太旧，不读")
        return 0
    n = 0
    for b, pts in (d.get("pts") or {}).items():
        dq = FUND["history"].setdefault(b, deque(maxlen=FUNDING_HISTORY_LEN))
        for p in pts:
            dq.append(p); n += 1
    print(f"[资金费率] 读回榜单点历史 {len(d.get('pts') or {})} 个币、{n} 点（{age/60:.0f} 分钟前存的）")
    _bn_trace(f"读回榜单点历史 {len(d.get('pts') or {})} 个币、{n} 点（{age/60:.0f} 分钟前存的）")
    return n


CONFIRM_WINDOW = 120        # 近 4 小时（每 2 分钟一点）
CONFIRM_MIN_PTS = 30        # 窗口里至少 30 个点（约 1 小时）才用窗口判断，不够就沿用瞬时结果
CONFIRM_SHARE = 0.7         # 第二家在窗口内至少 70% 的点"为正且不是默认值"才算印证


def _stable_confirm(dq, carry_ex):
    """做期现那家以外，有没有一家交易所"在近 4 小时里多数时间"给出真实的正费率。
    返回 (n_stable, detail)；detail = {交易所: 为正占比}，窗口点数不够的交易所不进 detail（调用方按瞬时判断）。
    不数 HL、币安 USDC（口径不同，和 funding.NO_CONFIRM_EXCHANGES 一致）；币安 USDT 与 USDC 互不算第二家。
    点里存各所年化，并用 "_d" 记下这一点上哪几家是默认基准费率（funding.is_default_rate 当时的判定，严格版）。
    没有 "_d" 的旧点（升级前存的）按"不是默认值"处理会多算印证，所以**遇到旧点就整个窗口不用**，退回瞬时判断。"""
    if not dq:
        return None, {}
    fam = fd.BN_FAMILY if carry_ex in fd.BN_FAMILY else (carry_ex,)
    detail = {}
    for ex in fd.DISPLAY_EXCHANGES:
        if ex in fam or ex in fd.NO_CONFIRM_EXCHANGES:
            continue
        win = [p for p in list(dq)[-CONFIRM_WINDOW:] if p.get(ex) is not None]
        if len(win) < CONFIRM_MIN_PTS:
            continue
        if any("_d" not in p for p in win):          # 窗口里混有旧格式的点：不冒险，交给瞬时判断
            continue
        good = sum(1 for p in win if p[ex] > 0 and ex not in p["_d"])
        detail[ex] = good / len(win)
    if not detail:
        return None, {}
    return sum(1 for r in detail.values() if r >= CONFIRM_SHARE), detail


def _funding_windows(dq, ex_id, now_apr):
    """该币在参考交易所上，最近 1h / 4h / 24h 的平均年化，以及当前值相对 24h 均值的偏离。
    dq：该币的历史点 deque（最新的在最后，含当前这一轮）。点数不足时按已有点数算，并回报 n（实际用了几点）。
    返回 {h1,h4,h24: {avg, n}, dev24: 当前-24h均值（年化小数）, spike: 是否像尖峰}；没历史返回 None。"""
    if not dq or not ex_id:
        return None
    pts = [p.get(ex_id) for p in dq if p.get(ex_id) is not None]
    if not pts:
        return None
    out = {}
    for k, n in FUND_WINDOWS.items():
        w = pts[-n:]
        out[k] = {"avg": sum(w) / len(w), "n": len(w), "full": len(pts) >= n}
    cur = now_apr if now_apr is not None else pts[-1]
    base = out["h24"]["avg"]
    out["dev24"] = cur - base
    # 尖峰：当前值明显高于近期均值，且均值本身远低于当前（只在 24h 窗口至少有 60 点≈2 小时时才判断，避免刚重启就乱标）
    out["spike"] = bool(out["h24"]["n"] >= 60 and abs(cur) > 0.2 and abs(cur) > 3 * max(abs(base), 0.05))
    return out


# —— 币安：独立后台线程取数（日本节点上单个全市场请求最慢约 57 秒，不能让它拖住 okx / HL 的刷新）——
BN = {"rows": None, "ts": 0.0, "note": "尚未取到", "tries": 0, "ok_count": 0, "secs": None, "spot": set()}
BN_LOCK = threading.Lock()
BN_HIST = {}                              # base -> bn.stability(...) 的结果（做期现那家是币安的币）
BN_HIST_LOCK = threading.Lock()
BN_HIST_EVERY_SEC = 600


def binance_hist_loop():
    """对榜单里"有机会"的币（可做/小心/先等，且做期现那家是币安 USDT）取币安历史资金费率，算稳定性。
    币数约 60 个，每个一次请求；六小时缓存，所以只有第一轮多花几十秒。独立线程，不拖主循环。"""
    STOP.wait(60)                                # 等主循环和币安第一轮先跑完
    while not STOP.is_set():
        with FUND_LOCK:
            board = list(FUND["board"])
        todo = []
        _dbg = {"board": len(board), "carry": 0, "carry_bn": 0, "net_pos": 0, "be_ok": 0}
        for b in board:
            if b.get("carry_ex"): _dbg["carry"] += 1
            if b.get("carry_ex") == fd.BN_USDT: _dbg["carry_bn"] += 1
            if b.get("carry_ex") != fd.BN_USDT or b.get("carry_abnormal"):
                continue
            net, be = b.get("net_apr"), b.get("breakeven_days")
            if net is None or net <= 0 or be is None or be > fd.VERDICT_BE_MAX:
                continue
            _dbg["be_ok"] += 1
            v = b["venues"].get(fd.BN_USDT) or {}
            todo.append((b["base"], v.get("symbol") or (b["base"] + "USDT"), v.get("interval_h"), v.get("apr")))
        done = fail = 0
        for base, sym, ih, now_apr in todo:
            if STOP.is_set():
                return
            rows, note = bn.fetch_funding_history(sym)
            if rows is None and sym.endswith("USDT") and not sym.startswith("1000"):
                rows, note = bn.fetch_funding_history("1000" + sym)   # 币安的千倍币 base 被规范化去了 1000，这里补试一次
            if rows is None:
                fail += 1; _bn_trace(f"历史 {base}: {note}")
                continue
            st = bn.stability(rows, ih, now_apr)
            if st:
                with BN_HIST_LOCK:
                    BN_HIST[base] = st
                done += 1
            if "缓存" not in note and bn.SOURCE != "vps":
                STOP.wait(0.4)                   # 联网取的才限速；远端读本地文件不用等
        _bn_trace(f"历史一轮：候选 {len(todo)}，成功 {done}，失败 {fail} | 筛选 {_dbg}")
        STOP.wait(BN_HIST_EVERY_SEC if todo else 30)     # 榜单还没带上币安（刚启动）时，30 秒后再看，不要空等 10 分钟


BN_INTERVAL_SEC = 300                     # 费率 5 分钟一次（币安结算最快 1 小时，不必更频繁）


def _bn_trace(msg):
    """币安线程的步骤日志写到文件（控制台日志 AI 读不到）。"""
    try:
        with open(DATA_DIR / "bn_trace.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%H:%M:%S')} {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def binance_loop():
    _bn_trace("线程启动")
    while not STOP.is_set():
        _bn_trace("开始 fetch_snapshot")
        t0 = time.perf_counter()
        try:
            rows, note = bn.fetch_snapshot()
        except Exception as e:  # noqa: BLE001
            rows, note = None, f"{type(e).__name__}: {str(e)[:80]}"
        secs = round(time.perf_counter() - t0, 1)
        _bn_trace(f"fetch_snapshot 返回 {secs}s rows={len(rows) if rows else 0} note={note[:200]}")
        with BN_LOCK:
            BN["tries"] += 1
            BN["secs"] = secs
            BN["note"] = note
            if rows:
                BN["rows"] = rows
                BN["ts"] = time.time()
                BN["ok_count"] += 1
                BN["spot"] = bn.spot_bases()
        print(f"[币安] {'ok' if rows else '失败'} {secs}s — {note} | 现货币种 {len(bn.spot_bases())} 个")
        try:
            (DATA_DIR / "bn_status.json").write_text(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "ok": bool(rows), "secs": secs,
                "note": note, "spot_n": len(bn.spot_bases()), "spot_err": bn._SPOT.get("err")}, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            _bn_trace(f"写 bn_status.json 失败：{type(e).__name__}: {e}")
        # 失败就 60 秒后重试，成功才等满 5 分钟
        STOP.wait(BN_INTERVAL_SEC if rows else 60)


def funding_loop():
    """独立线程里跑自己的 asyncio 事件循环：并发拉各所资金费率，汇总成榜。"""
    async def run():
        try:
            _hist_load()
        except Exception as e:  # noqa: BLE001
            print(f"[资金费率] 读回榜单点历史失败：{type(e).__name__}: {e}")
        exs, pending = await fd.init_funding_exchanges()
        with FUND_LOCK:
            FUND["per_ex"] = {e: ({"ok": True, "n": 0, "secs": None} if e in exs
                                  else {"ok": False, "error": "初始化中", "initializing": True, "n": 0, "tries": 0})
                              for e in fd.FUNDING_EXCHANGES}
            FUND["per_ex"][hl.EXCHANGE_ID] = {"ok": False, "error": "取数中", "initializing": True, "n": 0, "tries": 0}
            for _e in (fd.BN_USDT, fd.BN_USDC):
                FUND["per_ex"][_e] = {"ok": False, "error": "取数中", "initializing": True, "n": 0, "tries": 0}
        if pending:
            print(f"[资金费率] {', '.join(pending)} 初始化失败，先用其余交易所跑，"
                  f"每 {fd.REJOIN_EVERY} 轮会尝试把它们加回来。")
        if not exs and not pending:
            print("[资金费率] 没有可用的交易所，资金费率页面将为空。")
            return
        cache = {}   # 每家上一次成功的数据，失败时顶上（并标注多久前）
        hl_cache = {"rows": None, "ts": 0.0}     # Hyperliquid 上一次成功的快照（走 hl.fetch_snapshot，不在 ccxt 里）
        try:
            tick = 0
            while not STOP.is_set():
                tick += 1
                # 有交易所当初初始化失败：每隔 REJOIN_EVERY 轮再试一次，成功就并入下一轮取数
                if pending and tick > 1 and (tick - 1) % fd.REJOIN_EVERY == 0:
                    print(f"[资金费率] 尝试重新初始化: {', '.join(pending)}")
                    got, pending = await fd.init_funding_exchanges(pending)
                    for ex_id, triple in got.items():
                        exs[ex_id] = triple
                        print(f"[资金费率] {ex_id} 已加入，下一轮起参与")
                if not exs:
                    with FUND_LOCK:
                        FUND["last_at"] = datetime.now().strftime("%H:%M:%S")
                    await asyncio.sleep(FUNDING_INTERVAL_SEC)
                    continue
                rows, per_ex, spot_by_ex = await fd.fetch_all(exs, cache)
                # —— Hyperliquid：一个请求取全市场，放到线程里跑（requests 是同步的，别阻塞事件循环）——
                other_bases = {r["base"] for r in rows}
                t_hl = time.perf_counter()
                hl_rows, hl_note = await asyncio.get_running_loop().run_in_executor(None, hl.fetch_snapshot, other_bases)
                if hl_rows:
                    hl_cache = {"rows": hl_rows, "ts": time.time()}
                    rows = rows + hl_rows
                    per_ex[hl.EXCHANGE_ID] = {"ok": True, "secs": round(time.perf_counter() - t_hl, 2), "tries": 1,
                                              "n": len(hl_rows), "stale_sec": 0}
                else:
                    age = time.time() - hl_cache["ts"] if hl_cache["rows"] else None
                    info = {"ok": False, "error": hl_note[:60], "secs": round(time.perf_counter() - t_hl, 2), "tries": 1, "n": 0}
                    if hl_cache["rows"] and age is not None and age <= fd.STALE_MAX_SEC:
                        for r0 in hl_cache["rows"]:
                            rr = dict(r0); rr["age_sec"] = int(age); rows.append(rr)
                        info["stale_sec"] = int(age); info["n"] = len(hl_cache["rows"])
                    per_ex[hl.EXCHANGE_ID] = info
                # —— 币安：只读后台线程的缓存（不在这里发请求）——
                with BN_LOCK:
                    bn_rows, bn_ts, bn_note, bn_secs, bn_spot = BN["rows"], BN["ts"], BN["note"], BN["secs"], set(BN["spot"])
                if bn_rows:
                    age = int(time.time() - bn_ts)
                    if age <= fd.STALE_MAX_SEC:
                        for r0 in bn_rows:
                            rr = dict(r0); rr["age_sec"] = age if age > 2 * BN_INTERVAL_SEC else 0
                            rows.append(rr)
                    for ex_id in (fd.BN_USDT, fd.BN_USDC):
                        n_ex = sum(1 for r0 in bn_rows if r0["exchange"] == ex_id)
                        per_ex[ex_id] = {"ok": age <= fd.STALE_MAX_SEC, "secs": bn_secs, "tries": 1, "n": n_ex if age <= fd.STALE_MAX_SEC else 0,
                                         "stale_sec": age if age > 2 * BN_INTERVAL_SEC else 0, "note": bn_note[:120]}
                    spot_by_ex[fd.BN_USDT] = bn_spot            # 空集合 = 现货信息未知（funding.build_board 会按"未知"处理）
                else:
                    for ex_id in (fd.BN_USDT, fd.BN_USDC):
                        per_ex[ex_id] = {"ok": False, "error": bn_note[:80], "initializing": BN["tries"] == 0, "n": 0, "tries": BN["tries"]}
                # 仍在 pending 的交易所，在页面上显示"初始化中"，而不是消失
                for ex_id in pending:
                    per_ex[ex_id] = {"ok": False, "error": "初始化中", "initializing": True, "n": 0, "tries": 0}
                board = fd.build_board(rows, spot_by_ex)
                now = datetime.now().strftime("%H:%M:%S")
                round_ts = int(time.time())   # 同一轮三个落盘点（费率/结论/跨所价差）共用同一个时间戳，方便 SQL 对齐
                # 快照只记录这一轮新取到的数据，不记录缓存的旧数据（否则会污染事后统计）
                _save_funding_snapshot([r for r in rows if r.get("age_sec", 0) == 0], now, ts=round_ts)
                with FUND_LOCK:
                    FUND["board"] = board
                    FUND["per_ex"] = per_ex
                    FUND["rounds"] += 1
                    FUND["last_at"] = now
                    for b in board:
                        dq = FUND["history"].setdefault(b["base"], deque(maxlen=FUNDING_HISTORY_LEN))
                        point = {"t": now}
                        dflt = []
                        for ex_id, v in b["venues"].items():
                            point[ex_id] = v["apr"]
                            if v.get("is_default"):
                                dflt.append(ex_id)            # 这一点上哪几家是"交易所默认基准费率"（严格版印证用）
                        point["_d"] = dflt                    # 列表键，以 _ 开头：不是交易所，走势图和窗口均值都按交易所名取，不会读到它
                        dq.append(point)
                    # 多时间窗平均年化：看"这个费率持续了多久"。参考所 = 做期现的那一家，没有就用最高费率所
                    for b in board:
                        ref_ex = b.get("carry_ex") or b.get("best_ex")
                        dq = FUND["history"].get(b["base"])
                        b["win"] = _funding_windows(dq, ref_ex, b["venues"].get(ref_ex, {}).get("apr") if ref_ex else None)
                        b["win_ex"] = ref_ex
                        # 印证改看一段时间（近 4 小时多数点），不看瞬时：瞬时的 n_confirm 保留为 n_confirm_now 以便对照
                        b["n_confirm_now"] = b.get("n_confirm")
                        if b.get("carry_ex"):
                            n_st, det = _stable_confirm(dq, b["carry_ex"])
                            b["confirm_detail"] = det
                            if n_st is not None:
                                b["n_confirm"] = n_st
                                b["single_source"] = n_st < 1
                    with BN_HIST_LOCK:
                        for b in board:
                            h0 = BN_HIST.get(b["base"]) if b.get("carry_ex") == fd.BN_USDT else None
                            b["hist"] = h0
                if time.time() - _hist_saved_at[0] > HIST_SAVE_EVERY_SEC:
                    try:
                        _hist_save()
                    except Exception as e:  # noqa: BLE001
                        print(f"[资金费率] 榜单点历史存盘失败：{type(e).__name__}: {e}")
                # 一次性自检：币安数据到齐后，把期现候选的统计落盘，供核对（不改任何行为）
                # 进场结论分布落盘（用默认参数：持有30天、先挂永续再吃现货），每轮覆盖，方便核对规则落点是否合理
                try:
                    _verdict_dump(board, ts=round_ts)
                except Exception as e:  # noqa: BLE001
                    _bn_trace(f"结论落盘失败：{type(e).__name__}: {e}")
                try:
                    _xspread_dump(rows, ts=round_ts)
                except Exception as e:  # noqa: BLE001
                    _bn_trace(f"跨所价差落盘失败：{type(e).__name__}: {e}")
                if bn_rows and bn_spot and not FUND.get("bn_check_done"):    # 要等币安行和现货集合都到了才做
                    FUND["bn_check_done"] = True
                    try:
                        _bn_carry_check(board, bn_spot)
                    except Exception as e:  # noqa: BLE001
                        print(f"[币安自检] 失败：{type(e).__name__}: {e}")
                await asyncio.sleep(FUNDING_INTERVAL_SEC)
        finally:
            for ex, _perps, _spot in exs.values():
                await ex.close()
    try:
        asyncio.run(run())
    except Exception as e:  # noqa: BLE001
        print(f"[资金费率] 线程异常退出：{type(e).__name__}: {e}")



def _verdict_dump(board, ts=None):
    """用后端自己的 funding.verdict_of 对每个币算结论，写 data/verdict_dump.json。
    净年化/回本用 board 里已有的 net_apr/breakeven_days（默认参数），与前端"我的参数"为默认值时一致。"""
    import collections
    items, cnt = [], collections.Counter()
    for b in board:
        net = b.get("net_apr"); be = b.get("breakeven_days")
        v = (b["venues"].get(b.get("carry_ex")) or {}) if b.get("carry_ex") else {}
        k, why = fd.verdict_of(b, net, be, v.get("vlm_usd"), spike=bool((b.get("win") or {}).get("spike")), hist=b.get("hist"))
        cnt[k] += 1
        if k != "no":
            items.append({"base": b["base"], "k": k, "ex": b["carry_ex"], "net": round((net or 0) * 100, 2), "be": round(be, 1) if be else None,
                          "vlm_m": round((v.get("vlm_usd") or 0) / 1e6, 1) if v.get("vlm_usd") is not None else None, "why": why})
    order = {"do": 0, "careful": 1, "wait": 2}
    items.sort(key=lambda x: (order[x["k"]], -x["net"]))
    out = {"at": datetime.now().isoformat(timespec="seconds"), "count": dict(cnt), "rows": len(board), "items": items[:60]}
    (DATA_DIR / "verdict_dump.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    store.record_verdict(int(ts) if ts is not None else int(time.time()), out)



def _xspread_dump(rows, ts=None):
    """跨所价差榜：币安 USDC 永续 × Hyperliquid。用 rows（build_board 之前的原始行）算，写 data/xspread.json。
    成交额：币安 USDC 取 ticker24h 的 quoteVolume；HL 取 hl 快照的 vlm。都只取 USDC 本位那一侧。"""
    # 币安 USDC 成交额：从 binance 模块的 _TICKER（symbol -> quoteVolume）里取以 USDC 结尾的，并规范化成基础币名
    vol_bn = {}
    for sym, v in bn._TICKER["map"].items():
        if sym.endswith("USDC") and "_" not in sym:
            b = sym[:-4]
            if b.startswith("1000") and len(b) > 4:
                b = b[4:]
            vol_bn[b] = v
    # HL 成交额：hl 的 snapshot 行里带 vlm_usd；这里从 rows 里的 HL 行取
    vol_hl = {r["base"]: r.get("vlm_usd") for r in rows if r["exchange"] == fd.HL_EXCHANGE}
    out, st = fd.build_xspread(rows_as_board(rows), vol_bn, vol_hl)
    payload = {"at": datetime.now().isoformat(timespec="seconds"), "stats": st, "rows": out}
    (DATA_DIR / "xspread.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    store.record_xspread(int(ts) if ts is not None else int(time.time()), payload)


def rows_as_board(rows):
    """build_xspread 需要的是带 is_default 的原始行（rows 本身就是）。只过滤出需要的两家，避免把整个 rows 传进去。"""
    return [r for r in rows if r["exchange"] in (fd.BN_USDC, fd.HL_EXCHANGE)]

def _bn_carry_check(board, bn_spot):
    """核对币安并入后的期现候选：现货币种数、各所被选为'做期现那一家'的个数、可信度分布、币安相关的典型例子。"""
    import collections
    carry = [b for b in board if b.get("carry_ex")]
    by_ex = collections.Counter(b["carry_ex"] for b in carry)
    ok_cred = [b for b in carry if not b.get("single_source") and not b.get("carry_abnormal")]
    bn_carry = [b for b in carry if b["carry_ex"] == fd.BN_USDT]
    def row(b):
        return {"base": b["base"], "carry_ex": b["carry_ex"], "carry_apr": round(b["carry_apr"] * 100, 2), "net_apr": round((b["net_apr"] or 0) * 100, 2),
                "breakeven_days": b["breakeven_days"], "n_confirm": b.get("n_confirm"), "single_source": b.get("single_source"),
                "abnormal": b.get("carry_abnormal"), "vlm_bn_usd": (b["venues"].get(fd.BN_USDT) or {}).get("vlm_usd")}
    no_carry_reason = collections.Counter((b.get("reason") or b.get("carry_reason") or "?")[:40] for b in board if not b.get("carry_ex"))
    out = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "bn_spot_bases": len(bn_spot), "board_rows": len(board), "carry_rows": len(carry),
        "carry_by_exchange": dict(by_ex), "carry_credible": len(ok_cred), "carry_single_source": sum(1 for b in carry if b.get("single_source")),
        "carry_abnormal": sum(1 for b in carry if b.get("carry_abnormal")),
        "bn_usdt_rows_in_board": sum(1 for b in board if fd.BN_USDT in b["venues"]),
        "bn_rows_without_spot": [b["base"] for b in board if fd.BN_USDT in b["venues"] and b["base"] not in bn_spot][:60],
        "top_credible_by_net_apr": [row(b) for b in sorted(ok_cred, key=lambda x: -(x["net_apr"] or -9))[:15]],
        "bn_carry_top": [row(b) for b in sorted(bn_carry, key=lambda x: -(x["net_apr"] or -9))[:10]],
        "no_carry_reasons": dict(no_carry_reason.most_common(8)),
        "board_keys": sorted(board[0].keys()) if board else [],
    }
    (DATA_DIR / "bn_carry_check.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[币安自检] 期现候选 {len(carry)} 个（可信 {len(ok_cred)}），见 data/bn_carry_check.json")


def _funding_apr_by_base():
    """从资金费率榜取"每个币做空永续的年化"。多家取中位数（比取最高保守），并忽略默认基准费率。"""
    with FUND_LOCK:
        board = list(FUND["board"])
    out = {}
    for b in board:
        vals = sorted(v["apr"] for v in b["venues"].values() if not v["is_default"])
        if vals:
            m = len(vals) // 2
            out[b["base"]] = vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2
    return out


def _save_lp_snapshot(rows, per_net, secs, err=""):
    """每轮 LP 采集后落盘一份，方便事后核对和排错（不进 git）。"""
    try:
        import json
        from config import DATA_DIR
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = DATA_DIR / f"lp_{datetime.now().strftime('%Y%m%d')}.json"
        keep = ["network", "name", "dex", "fee_pct", "tvl", "age_days", "vol_h24", "apr_h1", "apr_h6", "apr_h24",
                "sigma", "il_apr", "hedge_apr", "hedge_note", "net_unhedged", "net_hedged",
                "net_range_cap", "flags", "reliable"]
        rec = {"t": datetime.now().strftime("%H:%M:%S"), "secs": round(secs, 1), "per_net": per_net, "error": err,
               "n": len(rows), "rows": [{k: r.get(k) for k in keep} for r in rows[:80]]}
        old = []
        if path.exists():
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                old = []
        old.append(rec)
        path.write_text(json.dumps(old[-12:], ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"[LP] 快照写入失败：{type(e).__name__}: {e}")


def _lp_case_selftest():
    """启动后第一轮 LP 采完，挑 TVL 最大的 3 个池，各做一次"取日线 → 回放"，结果写 data/lp_case_selftest.json。
    目的：让验证不依赖任何人手动调接口——后端自己跑、自己落盘，事后读文件就能判断日线价格方向、回放曲线是否合理。"""
    import json
    from config import DATA_DIR
    with LP_LOCK:
        rows = [r for r in LP["rows"] if (r.get("tvl") or 0) >= 1e6 and "tokenized_stock" not in (r.get("flags") or [])]
    rows.sort(key=lambda r: -(r.get("tvl") or 0))
    out = []
    for r in rows[:3]:
        item = {"name": r["name"], "network": r["network"], "tvl": r.get("tvl"), "fee_pct": r.get("fee_pct")}
        days, note = lp.fetch_daily_for_sim(r["network"], r["address"])
        item["fetch_note"] = note
        if days:
            cl = [d["close"] for d in days]; vol = [d["volume"] for d in days]
            item["n_days"] = len(days)
            item["close_min"], item["close_max"] = min(cl), max(cl)
            item["vol_median"] = sorted(vol)[len(vol) // 2]
            item["first"], item["last"] = days[0], days[-1]
            if len(days) >= 7:
                for hedge in (False, True):
                    res = lp_sim.replay(days, notional=10000.0, half_width=0.5, fee_pct=r.get("fee_pct") or 0.3,
                                        tvl_usd=r.get("tvl"), funding_daily=0.05 / 365.0, hedge=hedge)
                    rr = res["rows"]; last = rr[-1]
                    item["hedged" if hedge else "unhedged"] = {
                        "pnl": last["pnl"], "vs_hold": last["vs_hold"], "fees": last["fees"], "funding": last["funding"],
                        "perp_pnl": last["perp_pnl"], "hedge_cost": last["hedge_cost"],
                        "days_in_range": sum(1 for x in rr if x["in_range"]),
                        "net_curve": [round(x["net"], 2) for x in rr], "price_curve": [round(x["price"], 4) for x in rr],
                    }
        out.append(item)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "lp_case_selftest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[LP] 回放自检完成：{len(out)} 个池子，结果见 data/lp_case_selftest.json")


def _lp_dual_probe():
    """一次性探测：对"两边都是波动币"的池子（如 ETH/WBTC），日线 token=base / token=quote 各返回什么量级？
    目的：判断 GeckoTerminal 返回的是"该币的美元价"还是"池子价格（一个币以另一个币计价）"。结果写 data/lp_dual_probe.json。"""
    import json
    from config import DATA_DIR
    with LP_LOCK:
        rows = [r for r in LP["rows"] if len(r.get("vol_assets") or []) == 2 and len(set(r["vol_assets"])) == 2
                and (r.get("tvl") or 0) >= 5e6 and "dynamic_fee" not in (r.get("flags") or [])]
    rows.sort(key=lambda r: -(r.get("tvl") or 0))
    out = []
    for r in rows[:2]:
        item = {"name": r["name"], "network": r["network"], "address": r["address"], "vol_assets": r["vol_assets"]}
        for token in ("base", "quote"):
            j, note = lp._get_json(f"{lp.GT_BASE}/networks/{r['network']}/pools/{r['address']}/ohlcv/day",
                                   params={"limit": 30, "token": token})
            if not j:
                item[token] = {"error": note}; continue
            lst = j["data"]["attributes"]["ohlcv_list"]
            cl = [x[4] for x in reversed(lst)]
            item[token] = {"n": len(cl), "first": cl[0], "last": cl[-1], "min": min(cl), "max": max(cl)}
        out.append(item)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "lp_dual_probe.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[LP] 双波动币日线探测完成：{len(out)} 个池，见 data/lp_dual_probe.json")


def _lp_dual_selftest():
    """一次性自检：对 TVL 最大的双波动币池调用 _lp_mechanism_dual，把返回写 data/lp_dual_selftest.json。"""
    import json
    from config import DATA_DIR
    with LP_LOCK:
        rows = [r for r in LP["rows"] if len(r.get("vol_assets") or []) == 2 and len(set(r["vol_assets"])) == 2
                and (r.get("tvl") or 0) >= 5e6 and "dynamic_fee" not in (r.get("flags") or [])]
    rows.sort(key=lambda r: -(r.get("tvl") or 0))
    out = []
    for r in rows[:2]:
        res = _lp_mechanism_dual(r, 10000.0, 0.5, 0.05, 1.0)
        out.append({"pool": r["name"], "network": r["network"], "result": res})
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "lp_dual_selftest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[LP] 双币回放自检完成：{len(out)} 个池，见 data/lp_dual_selftest.json")


LP_SIGMA_FILE = None
LP_SIGMA_TTL = 24 * 3600        # 波动率一天内有效


def _sigma_cache_path():
    from config import DATA_DIR
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR / "lp_sigma_cache.json"


def _sigma_cache_load():
    import json
    try:
        d = json.loads(_sigma_cache_path().read_text(encoding="utf-8"))
        now = time.time()
        return {k: v for k, v in d.items() if now - v.get("at", 0) < LP_SIGMA_TTL}
    except Exception:  # noqa: BLE001
        return {}


def _sigma_cache_save(cache):
    import json
    try:
        _sigma_cache_path().write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"[LP] 波动率缓存写入失败：{type(e).__name__}: {e}")


def _lp_progress(msg):
    """把 LP 线程当前在做什么写到 data\\lp_progress.txt，方便不靠接口、直接读文件判断是否卡住。"""
    try:
        from config import DATA_DIR
        with open(DATA_DIR / "lp_progress.txt", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%H:%M:%S')} {msg}\n")
    except Exception:  # noqa: BLE001
        pass


FUND_HIST = {}          # {(ex, base): {"at": 时间戳, "rows": [...], "note": str}}


def _funding_history_job():
    """后台线程：取 okx / gate / bitget 的 ETH、BTC 过去 30 天资金费率历史，落盘 data/funding_history.json。
    每 6 小时刷新一次。失败只记原因，不影响别的。供 LP 加对冲页的回放使用。"""
    import json
    from config import DATA_DIR
    time.sleep(40)
    while not STOP.is_set():
        out = {}
        for ex_id in ("okx", "bitget", "gate"):
            for base in ("ETH", "BTC"):
                rows, note = fd.fetch_funding_history_sync(ex_id, base, days=30)
                FUND_HIST[(ex_id, base)] = {"at": time.time(), "rows": rows, "note": note}
                if rows:
                    daily = fd.daily_funding_apr(rows)
                    out[f"{ex_id}|{base}"] = {"n": len(rows), "interval_h": rows[0]["interval_h"],
                                              "first": rows[0]["t"], "last": rows[-1]["t"], "daily_apr": daily,
                                              "mean_apr": (sum(daily.values()) / len(daily)) if daily else None,
                                              "pos_days": sum(1 for v in daily.values() if v > 0), "days": len(daily)}
                else:
                    out[f"{ex_id}|{base}"] = {"error": note}
                print(f"[资金费率历史] {ex_id} {base}: {note if not rows else str(len(rows)) + ' 条'}")
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            (DATA_DIR / "funding_history.json").write_text(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "data": out}, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            print(f"[资金费率历史] 落盘失败：{type(e).__name__}: {e}")
        if not FUND_HIST.get("_selftest_basis"):
            FUND_HIST["_selftest_basis"] = True
            time.sleep(5)
            try:
                _basis_selftest()
            except Exception as e:  # noqa: BLE001
                print(f"[期现] 自检异常：{type(e).__name__}: {e}")
        STOP.wait(6 * 3600)


def _prefetch_job():
    """后台预取：把页面会用到的日线提前取好放进缓存。这是公网请求"只读缓存"的另一半。
    · 期现：okx/bitget/gate × BTC/ETH（6 组），每 6 小时刷新
    · LP：TVL 最大的若干个池（单币池取 1 份日线，双币池取 2 份），每 6 小时刷新
    取数之间留间隔（GeckoTerminal 有限流）；失败就保留旧缓存，下一轮再试。"""
    time.sleep(60)
    while not STOP.is_set():
        t0 = time.time(); n_ok = n_fail = 0
        for ex_id in ("okx", "bitget", "gate"):
            for base in ("BTC", "ETH"):
                try:
                    c = _basis_load(ex_id, base, fetch=True)
                    if c and c.get("spot") and c.get("perp"): n_ok += 1
                    else: n_fail += 1
                except Exception as e:  # noqa: BLE001
                    n_fail += 1; print(f"[预取] 期现 {ex_id} {base} 异常：{type(e).__name__}: {e}")
        with LP_LOCK:
            rows = [r for r in LP["rows"] if (r.get("tvl") or 0) >= 3e6 and "tokenized_stock" not in (r.get("flags") or [])
                    and "suspicious" not in (r.get("flags") or []) and "dynamic_fee" not in (r.get("flags") or [])
                    and len(r.get("vol_assets") or []) >= 1]
        rows.sort(key=lambda r: -(r.get("tvl") or 0))
        for r in rows[:14]:
            if STOP.is_set(): break
            key = (r["network"], r["address"]); now = time.time()
            va = r.get("vol_assets") or []
            try:
                if len(va) == 2 and va[0] != va[1]:
                    c = LP_DUAL_CACHE.get(key)
                    if c and c.get("a") and now - c["at"] < LP_CASE_TTL: continue
                    a, b, note = lp.fetch_daily_dual(r["network"], r["address"])
                    # 只缓存成功结果：限流(429)等临时失败不写入，保留旧的有效缓存，下一轮再重试
                    if a:
                        LP_DUAL_CACHE[key] = {"at": now, "a": a, "b": b, "note": note}
                    else:
                        print(f"[预取] LP 双币 {r['name']} 取数失败：{note}")
                    n_ok += 1 if a else 0; n_fail += 0 if a else 1
                elif len(va) == 1:
                    c = LP_CASE_CACHE.get(key)
                    if c and c.get("days") and now - c["at"] < LP_CASE_TTL: continue
                    days, note = lp.fetch_daily_for_sim(r["network"], r["address"])
                    if days:
                        LP_CASE_CACHE[key] = {"at": now, "days": days, "note": note}
                    else:
                        print(f"[预取] LP {r['name']} 取数失败：{note}")
                    n_ok += 1 if days else 0; n_fail += 0 if days else 1
            except Exception as e:  # noqa: BLE001
                n_fail += 1; print(f"[预取] LP {r['name']} 异常：{type(e).__name__}: {e}")
        _lp_cache_save()
        _lp_progress(f"预取完成：成功 {n_ok} 失败 {n_fail}，耗时 {time.time() - t0:.0f}s；期现缓存 {len(BASIS_CACHE)} 组，LP 单币 {len(LP_CASE_CACHE)}、双币 {len(LP_DUAL_CACHE)}")
        if not LP.get("deploy_selftest_done"):
            LP["deploy_selftest_done"] = True
            try:
                _deploy_selftest()
            except Exception as e:  # noqa: BLE001
                print(f"[部署自检] 异常：{type(e).__name__}: {e}")
        if not LP.get("readonly_selftest_done"):
            LP["readonly_selftest_done"] = True
            try:
                _readonly_selftest()
            except Exception as e:  # noqa: BLE001
                print(f"[自检] 只读缓存自检异常：{type(e).__name__}: {e}")
        STOP.wait(30 * 60)          # 每 30 分钟检查一次，未过期的会跳过


def _readonly_selftest():
    """预取完成后自检：并发 50 个请求打"期现"与"LP 机制"接口，证明公网请求只读缓存、不联网、不卡。
    做法：给 requests.get 与 ccxt 的取数函数计数（猴子补丁，只在自检期间），请求前后对比。结果写 data/readonly_selftest.json。"""
    import json, concurrent.futures as cf
    from config import DATA_DIR
    import requests as _rq
    calls = {"requests": 0, "ccxt_daily": 0}
    orig_get, orig_ohlcv, orig_hist = _rq.get, fd.fetch_daily_ohlcv_sync, fd.fetch_funding_history_sync
    def cnt_get(*a, **k): calls["requests"] += 1; return orig_get(*a, **k)
    def cnt_ohlcv(*a, **k): calls["ccxt_daily"] += 1; return orig_ohlcv(*a, **k)
    _rq.get = cnt_get; fd.fetch_daily_ohlcv_sync = cnt_ohlcv
    out = {"tests": []}
    try:
        with LP_LOCK:
            rows = list(LP["rows"])
        pool = next((r for r in sorted(rows, key=lambda r: -(r.get("tvl") or 0)) if (r.get("vol_assets") or []) and (r["network"], r["address"]) in (set(LP_CASE_CACHE) | set(LP_DUAL_CACHE))), None)
        cold = next((r for r in rows if 1e6 <= (r.get("tvl") or 0) < 3e6 and len(r.get("vol_assets") or []) == 1
                     and (r["network"], r["address"]) not in LP_CASE_CACHE and "tokenized_stock" not in (r.get("flags") or [])), None)
        jobs = [("basis okx BTC", lambda: api_basis("okx", "BTC")), ("basis gate ETH", lambda: api_basis("gate", "ETH"))]
        if pool: jobs.append((f"mechanism 热池 {pool['name']}", lambda: api_lp_mechanism(pool["network"], pool["address"])))
        if cold: jobs.append((f"mechanism 冷池 {cold['name']}（没预取）", lambda: api_lp_mechanism(cold["network"], cold["address"])))
        for name, fn_ in jobs:
            t0 = time.time(); before = dict(calls)
            with cf.ThreadPoolExecutor(max_workers=50) as ex:
                res = list(ex.map(lambda _: fn_(), range(50)))
            dt = time.time() - t0
            oks = sum(1 for r in res if r.get("ok")); prep = sum(1 for r in res if r.get("preparing"))
            out["tests"].append({"name": name, "requests": 50, "secs": round(dt, 2), "ok": oks, "preparing": prep,
                                 "other": 50 - oks - prep, "new_network_calls": {k: calls[k] - before[k] for k in calls}})
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        _rq.get = orig_get; fd.fetch_daily_ohlcv_sync = orig_ohlcv
    out["total_network_calls_during_test"] = calls
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "readonly_selftest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("[自检] 只读缓存并发自检完成，见 data/readonly_selftest.json")


def _deploy_selftest():
    """部署自检：在本进程里临时起一个 uvicorn 线程（仅 127.0.0.1:18106，跑完即关），挂上 dist，用标准库 http.client 发请求。
    不依赖 httpx/TestClient，不占用正式端口。检查：index 脚本路径带 /crypto/、静态文件可取、API 可用、全部 no-store、
    目录穿越与源码/.env/data 不泄露。结果写 data/deploy_selftest.json。"""
    import json, socket, http.client
    from config import DATA_DIR
    out = {"checks": []}
    def add(name, ok, detail=""):
        out["checks"].append({"name": name, "ok": bool(ok), "detail": str(detail)[:200]})
    port = 18106
    server = None
    try:
        if not DIST_DIR.exists():
            add("dist 存在", False, f"{DIST_DIR} 不存在"); raise RuntimeError("no dist")
        from fastapi import FastAPI as _F
        tmp = _F()
        tmp.router.routes.extend([r for r in app.router.routes if getattr(r, "path", "") != "/" or True])
        @tmp.middleware("http")
        async def _ns(request: Request, call_next):
            resp = await call_next(request); resp.headers["Cache-Control"] = "no-store"; return resp
        tmp.mount("/", StaticFiles(directory=str(DIST_DIR), html=True), name="dist_tmp")
        cfg = uvicorn.Config(tmp, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(cfg)
        th = threading.Thread(target=server.run, daemon=True); th.start()
        for _ in range(50):
            time.sleep(0.2)
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close(); break
            except OSError:
                pass
        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            c.request("GET", path); r = c.getresponse(); body = r.read()
            hdr = {k.lower(): v for k, v in r.getheaders()}; c.close()
            return r.status, hdr, body
        st, hd, body = get("/"); txt = body.decode("utf-8", "ignore")
        add("GET / 返回 200 且是 index.html", st == 200 and 'id="app"' in txt, f"{st} {len(body)}B")
        add("index.html 脚本路径带 /crypto/", "/crypto/assets/" in txt, re.findall(r'src="([^"]+)"', txt))
        add("/ 响应头 no-store", hd.get("cache-control") == "no-store", hd.get("cache-control"))
        js = re.findall(r'src="/crypto(/assets/[^"]+)"', txt)
        if js:
            st2, hd2, b2 = get(js[0]); add("去前缀后 /assets/*.js 可取", st2 == 200 and len(b2) > 100000, f"{st2} {len(b2)}B")
            add("静态文件 no-store", hd2.get("cache-control") == "no-store", hd2.get("cache-control"))
        st3, hd3, b3 = get("/api/pulse"); add("/api/pulse 返回 JSON", st3 == 200 and b"funding" in b3, f"{st3} {len(b3)}B")
        add("API 响应 no-store", hd3.get("cache-control") == "no-store", hd3.get("cache-control"))
        for path in ("/../app.py", "/..%2fapp.py", "/assets/../../backend/app.py", "/.env", "/app.py", "/core/lp.py", "/data/funding_history.json", "/backend/app.py"):
            s, h, b = get(path); body_txt = b.decode("utf-8", "ignore")
            leaked = s == 200 and ("def " in body_txt or "HTTPS_PROXY" in body_txt or "daily_apr" in body_txt) and 'id="app"' not in body_txt
            add(f"不泄露 {path}", not leaked, f"{s} {len(b)}B")
        s4, h4, b4 = get("/api/basis?exchange=okx&base=SOL"); add("非开放币被拒", b'"ok":false' in b4.replace(b" ", b""), b4[:80])
        s5, h5, b5 = get("/api/basis?exchange=okx&base=BTC"); add("期现 okx BTC 可用", s5 == 200 and b'"ok":true' in b5.replace(b" ", b""), f"{s5} {len(b5)}B")
    except Exception as e:  # noqa: BLE001
        if str(e) != "no dist": out["error"] = f"{type(e).__name__}: {e}"
    finally:
        if server is not None:
            server.should_exit = True
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "deploy_selftest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[部署自检] 完成：{sum(1 for x in out['checks'] if x['ok'])}/{len(out['checks'])} 通过，见 data/deploy_selftest.json")


def lp_loop():
    """LP 采集（分阶段发布，进度可见）：
    ① 每取完一条链的池子列表，立刻发布，页面马上有表格（波动率先空着）；
    ② 再按成交额从高到低，逐个池子补波动率，补一个更新一个；
    ③ 任何一步失败都只影响那一个池子，并写进"数据脉搏"。"""
    time.sleep(20)     # 先让资金费率那条线跑出第一轮，LP 才有对冲数据可用

    def pulse(msg, n=None):
        now = datetime.now().strftime("%H:%M:%S")
        with LP_LOCK:
            LP["pulse"].appendleft({"t": now, "n": n if n is not None else len(LP["rows"]), "secs": round(time.time() - t0, 1), "note": msg})
        print(f"[LP] {msg}")

    def publish(rows_raw):
        fund = _funding_apr_by_base()
        out = [lp.truth_row(p, fund) for p in rows_raw if p.get("gross_apr") is not None]
        with LP_LOCK:
            if out:
                LP["rows"] = out
            LP["last_at"] = datetime.now().strftime("%H:%M:%S")
            LP["funding_bases"] = len(fund)
        return out

    while not STOP.is_set():
        t0 = time.time()
        raw, per_net = [], {}
        try:
            # ① 列表：一条链一条链取，取到就发布
            have = {(p["network"], p["address"]): p for p in LP.get("raw", [])}   # 上一轮已取到的池，沿用（含波动率）
            for net in lp.NETWORKS:
                only = LP.get("failed_pages", {}).get(net)                       # 上一轮失败的页，这轮只补它们
                pools, note = lp.fetch_pools(net, pages=LP_PAGES, only_pages=only)
                m = re.search(r"FAILED:([\d,]+)", note)
                LP.setdefault("failed_pages", {})[net] = [int(x) for x in m.group(1).split(",")] if m else None
                for p in pools:
                    old_p = have.get((p["network"], p["address"]))
                    if old_p and old_p.get("sigma") is not None:
                        p["sigma"] = old_p["sigma"]                              # 波动率变化慢，沿用旧值，省请求
                    have[(p["network"], p["address"])] = p
                per_net[net] = {"n": sum(1 for k in have if k[0] == net), "note": note}
                pulse(f"{net} 列表：本轮取到 {len(pools)} 个，累计 {per_net[net]['n']} 个（{note[:80]}）", None)
            raw = list(have.values())
            sc = _sigma_cache_load()
            for p in raw:
                if p.get("sigma") is None:
                    c = sc.get(p["network"] + "|" + p["address"])
                    if c and c.get("sigma") is not None:
                        p["sigma"] = c["sigma"]
            _lp_progress(f"列表完成 {len(raw)} 个池；缓存回填波动率 {sum(1 for p in raw if p.get('sigma') is not None)} 个")
            LP["raw"] = raw
            if raw:
                publish(raw)
            with LP_LOCK:
                LP["per_net"] = per_net
            # ② 波动率：按成交额从高到低逐个补
            todo = []
            for net in lp.NETWORKS:
                ps = sorted([p for p in raw if p["network"] == net], key=lambda p: p.get("vol_h24") or 0, reverse=True)
                todo += [p for p in ps if (p.get('tvl') or 0) >= LP_SIGMA_MIN_TVL][:LP_SIGMA_TOP]
            ok = 0
            for k, p in enumerate(todo, 1):
                if STOP.is_set():
                    break
                if p.get("sigma") is not None:
                    ok += 1
                    continue
                sg, note = lp.fetch_sigma(p["network"], p["address"])
                p["sigma"] = sg
                ok += sg is not None
                if sg is not None:
                    sc = _sigma_cache_load(); sc[p["network"] + "|" + p["address"]] = {"sigma": sg, "at": time.time()}
                    _sigma_cache_save(sc)
                if k % 4 == 0 or k == len(todo):          # 每 4 个池刷新一次页面与脉搏，别太碎
                    _lp_progress(f"波动率 {k}/{len(todo)}，成功 {ok}（{note}）")
                    publish(raw)
                    pulse(f"波动率 {k}/{len(todo)}，成功 {ok}（最近一次：{note}）")
            publish(raw)
            with LP_LOCK:
                LP["rounds"] += 1
            pulse(f"第 {LP['rounds']} 轮完成：{len(LP['rows'])} 个池，波动率 {ok}/{len(todo)}")
            _save_lp_snapshot(LP["rows"], per_net, time.time() - t0)
            if not LP.get("selftest_done"):
                LP["selftest_done"] = True
                try:
                    _lp_case_selftest()
                except Exception as e:  # noqa: BLE001
                    print(f"[LP] 回放自检异常：{type(e).__name__}: {e}")
                try:
                    _lp_dual_probe()
                except Exception as e:  # noqa: BLE001
                    print(f"[LP] 双波动币探测异常：{type(e).__name__}: {e}")
                try:
                    _lp_dual_selftest()
                except Exception as e:  # noqa: BLE001
                    print(f"[LP] 双币回放自检异常：{type(e).__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            pulse(f"异常 {type(e).__name__}: {str(e)[:80]}")
            _save_lp_snapshot(list(LP["rows"]), per_net, time.time() - t0, err=f"{type(e).__name__}: {str(e)[:200]}")
        STOP.wait(LP_INTERVAL_SEC)


def _restart_watchdog():
    """每 3 秒看一次 data\\restart.flag。出现就删掉它并退出进程，由外层 run_backend_loop.bat 重新拉起。
    用途：改完代码后不用人手去关窗口、双击 bat。只在被外层循环启动时才有效；单独运行 app.py 时退出就是真退出。"""
    from config import DATA_DIR
    flag = DATA_DIR / "restart.flag"
    while not STOP.is_set():
        try:
            if flag.exists():
                flag.unlink()
                print("[看门狗] 发现 restart.flag，后端退出，等待外层脚本重新启动 ...")
                os._exit(3)
        except Exception as e:  # noqa: BLE001
            print(f"[看门狗] 异常：{type(e).__name__}: {e}")
        STOP.wait(3)


@asynccontextmanager
async def lifespan(app):
    try:
        store.init_db()
        print(f"[存储] SQLite 就绪：{store.DB_PATH}")
    except Exception as e:  # noqa: BLE001
        print(f"[存储] SQLite 初始化失败（页面照常，持久化暂不可用）：{type(e).__name__}: {e}")
    try:
        _lp_cache_load()
    except Exception as e:  # noqa: BLE001
        print(f"[预取] 磁盘缓存读取失败：{type(e).__name__}: {e}")
    if ENABLE_SCAN:
        threading.Thread(target=scan_loop, daemon=True).start()
    threading.Thread(target=binance_loop, daemon=True).start()   # 币安独立线程（慢请求不拖主循环）
    threading.Thread(target=binance_hist_loop, daemon=True).start()   # 币安历史资金费率（稳不稳）
    threading.Thread(target=funding_loop, daemon=True).start()
    threading.Thread(target=lp_loop, daemon=True).start()
    threading.Thread(target=_funding_history_job, daemon=True).start()
    threading.Thread(target=_prefetch_job, daemon=True).start()
    threading.Thread(target=_exit_job, daemon=True).start()
    threading.Thread(target=_restart_watchdog, daemon=True).start()
    yield
    STOP.set()
    try:
        fd.close_sync_exchanges()      # 关掉复用的同步 ccxt 实例
    except Exception:  # noqa: BLE001
        pass


app = FastAPI(title="crypto-arb dashboard", lifespan=lifespan)


@app.middleware("http")
async def _no_store(request: Request, call_next):
    """所有响应一律 no-store。对齐 ARM 安全文档 §20.3：这套站点的防盗判据依赖"页面加载一定回源"，不能被缓存。"""
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _store_summary_safe():
    try:
        return store.summary()
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


@app.get("/api/status")
def status():
    with LOCK:
        return {
            "scan_enabled": ENABLE_SCAN,
            "started_at": STATE["started_at"],
            "rounds": STATE["rounds"],
            "last_round_at": STATE["last_round_at"],
            "round_seconds": STATE["round_seconds"],
            "fail_count": STATE["fail_count"],
            "exchanges": STATE["exchanges"],
            "log_path": STATE["log_path"],
            "params": {
                "exchanges": sc.EXCHANGES,
                "symbols": sc.SYMBOLS,
                "slippage": sc.SLIPPAGE_BUFFER,
                "threshold": sc.THRESHOLD,
                "interval_sec": sc.INTERVAL_SEC,
            },
            "store": _store_summary_safe(),
        }


@app.get("/api/spreads")
def spreads():
    with LOCK:
        out = []
        for r in STATE["latest"]:
            st = STATE["stats"][r["symbol"]]
            out.append({**r,
                        "max_gross": st["max_gross"],
                        "pos_ratio": st["pos"] / st["n"] if st["n"] else 0})
        return out


@app.get("/api/history")
def history(symbol: str = "BTC/USDT"):
    with LOCK:
        return list(STATE["history"].get(symbol, []))



@app.get("/api/funding")
def api_funding(min_venues: int = 1, only_positive: bool = False):
    """资金费率榜。每个币一行：各所年化、最高/最低、跨所差、期现净年化与回本天数。"""
    with FUND_LOCK:
        board = list(FUND["board"])
        out = {
            "rounds": FUND["rounds"], "last_at": FUND["last_at"],
            "per_ex": FUND["per_ex"], "params": FUND["params"],
        }
    board = [b for b in board if b["n_venues"] >= min_venues]
    if only_positive:
        board = [b for b in board if b["net_apr"] is not None and b["net_apr"] > 0]
    out["board"] = board
    return out


@app.get("/api/funding_history")
def api_funding_history(base: str = "BTC"):
    with FUND_LOCK:
        return list(FUND["history"].get(base, []))


@app.get("/api/xspread")
def api_xspread(hours: float = 0):
    """跨所价差榜（币安 USDC 永续 × Hyperliquid 永续）：最新一轮 + SQLite 历史持续性。
    hours=0 表示库内全部历史；只统计 xspread_runs/items（每轮资金费率循环落库）。"""
    try:
        payload = json.loads((DATA_DIR / "xspread.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        payload = {}
    summ = store.xspread_summary(hours=hours or None)
    bases = summ["bases"]
    rows = []
    for r in payload.get("rows") or []:
        d = dict(r)
        h = bases.get(r.get("base"))
        if h:
            d["hist"] = {k: h.get(k) for k in (
                "rounds", "appear_pct", "avg_net_taker", "avg_net_maker", "max_net_taker",
                "min_net_taker", "pos_share", "first_ts", "last_ts")}
        else:
            d["hist"] = None
        rows.append(d)
    current_bases = {r.get("base") for r in rows}
    hist_rows = []
    for base, h in bases.items():
        item = {k: v for k, v in h.items() if k != "last"}
        item["last"] = h.get("last")
        item["in_current"] = base in current_bases
        hist_rows.append(item)
    hist_rows.sort(key=lambda x: (-(x.get("rounds") or 0), -(x.get("avg_net_taker") or -9)))
    first_ts, last_ts = summ["first_ts"], summ["last_ts"]
    span_hours = round((last_ts - first_ts) / 3600.0, 2) if first_ts and last_ts else 0.0
    return {
        "ok": True,
        "at": payload.get("at"),
        "stats": payload.get("stats") or {},
        "params": {
            "min_vlm_usd": fd.XSPREAD_MIN_VLM_USD,
            "hold_days": fd.XSPREAD_HOLD_DAYS,
            "fees": {
                "binance_usdc": {"perp_pct": round(fd.EXCHANGE_FEES["binance_usdc"]["perp"] * 100, 4),
                                 "perp_maker_pct": round(fd.EXCHANGE_FEES["binance_usdc"]["perp_maker"] * 100, 4),
                                 "verified": fd.EXCHANGE_FEES["binance_usdc"]["verified"]},
                "hyperliquid": {"perp_pct": round(fd.EXCHANGE_FEES["hyperliquid"]["perp"] * 100, 4),
                                "perp_maker_pct": round(fd.EXCHANGE_FEES["hyperliquid"]["perp_maker"] * 100, 4),
                                "verified": fd.EXCHANGE_FEES["hyperliquid"]["verified"]},
            },
        },
        "rows": rows,
        "history": {
            "hours": hours or None,
            "rounds": summ["rounds"],
            "first_ts": first_ts,
            "last_ts": last_ts,
            "span_hours": span_hours,
            "bases": hist_rows,
        },
    }


@app.get("/api/xspread_history")
def api_xspread_history(base: str = "UNI", hours: float = 24):
    """某币跨所价差历史每一轮（按时间正序，没上榜的轮次为 None）；给页面走势图用。"""
    pts = store.xspread_series(base.upper(), hours=hours or None)
    return {"ok": True, "base": base.upper(), "hours": hours, "points": pts}


@app.get("/api/lp")
def api_lp(network: str = "", min_tvl: float = 0.0):
    """LP 收益真相：每个池子一行，毛年化 / 无常损失估算 / 对冲收支 / 净年化 / 区间放大与出界概率。"""
    with LP_LOCK:
        rows = list(LP["rows"])
        meta = {"rounds": LP["rounds"], "last_at": LP["last_at"], "pulse": list(LP["pulse"]),
                "per_net": LP["per_net"], "funding_bases": LP["funding_bases"],
                "interval_sec": LP_INTERVAL_SEC}
    if network:
        rows = [r for r in rows if r["network"] == network]
    rows = [r for r in rows if (r.get("tvl") or 0) >= min_tvl]
    for r in rows:
        r["ranges"] = lp.range_table(r.get("sigma"), days=7)
    rows.sort(key=lambda r: r.get("gross_apr") or 0, reverse=True)
    return {"meta": meta, "rows": rows}


@app.get("/api/pulse")
def api_pulse():
    """外壳用的轻量状态：各条数据线最近一次更新时间。不带任何明细，几十字节。"""
    with FUND_LOCK:
        f = {"last_at": FUND["last_at"], "rounds": FUND["rounds"]}
    with LP_LOCK:
        l = {"last_at": LP["last_at"], "rounds": LP["rounds"], "n": len(LP["rows"])}
    with LOCK:
        s = {"last_at": STATE["last_round_at"], "rounds": STATE["rounds"]}
    return {"funding": f, "lp": l, "spread": s}


LP_CASE_CACHE = {}      # (network, address) -> {"at": 时间戳, "days": [...], "note": ...}，日线 6 小时内不重取
LP_CASE_TTL = 6 * 3600


def _funding_series_for(base, day_ts_list):
    """为回放的每一天给出这个币的"做空日资金费率（小数/天）"：三家逐日年化取中位数 ÷ 365。
    day_ts_list：日线的时间戳（秒，UTC 当天 0 点）。取不到的日子给 None，回放会退回常数。
    返回 (序列, 说明, 逐日年化列表)。"""
    from datetime import datetime, timezone
    per_ex = []
    for ex_id in ("okx", "bitget", "gate"):
        h = FUND_HIST.get((ex_id, base))
        if h and h.get("rows"):
            per_ex.append(fd.daily_funding_apr(h["rows"]))
    if not per_ex:
        return None, f"没有 {base} 的历史资金费率（后台任务可能还没跑完）", None
    series, apr_list = [], []
    for ts in day_ts_list:
        d = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        vals = sorted(x[d] for x in per_ex if d in x)
        if vals:
            m = len(vals) // 2
            apr = vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2
            series.append(apr / 365.0); apr_list.append(apr)
        else:
            series.append(None); apr_list.append(None)
    have = sum(1 for v in series if v is not None)
    return series, f"{have}/{len(series)} 天有真实费率（{len(per_ex)} 家取中位数）", apr_list


LP_DUAL_CACHE = {}
LP_MECH_CACHE_FILE = DATA_DIR / "lp_mech_cache.json"


def _lp_cache_save():
    """把 LP 机制演示已取到的日线缓存写到磁盘，重启后立即能用（不用等限流窗口重新取）。"""
    try:
        obj = {
            "saved_at": int(time.time()),
            "case": {f"{k[0]}|{k[1]}": v for k, v in LP_CASE_CACHE.items() if v.get("days")},
            "dual": {f"{k[0]}|{k[1]}": v for k, v in LP_DUAL_CACHE.items() if v.get("a")},
        }
        tmp = LP_MECH_CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        tmp.replace(LP_MECH_CACHE_FILE)
    except Exception as e:  # noqa: BLE001
        print(f"[预取] 写磁盘缓存失败：{type(e).__name__}: {e}")


def _lp_cache_load():
    """启动时读回 LP 机制演示日线缓存；没有或损坏就忽略，由后台预取重新填。"""
    if not LP_MECH_CACHE_FILE.exists():
        return
    d = json.loads(LP_MECH_CACHE_FILE.read_text(encoding="utf-8"))
    for k, v in (d.get("case") or {}).items():
        net, addr = k.split("|", 1)
        if v.get("days"):
            LP_CASE_CACHE[(net, addr)] = v
    for k, v in (d.get("dual") or {}).items():
        net, addr = k.split("|", 1)
        if v.get("a") and v.get("b"):
            LP_DUAL_CACHE[(net, addr)] = v
    print(f"[预取] 读回磁盘缓存：LP 单币 {len(LP_CASE_CACHE)}、双币 {len(LP_DUAL_CACHE)}")


def _lp_mechanism_dual(row, notional, half_width, funding_apr, fee_mult):
    """两边都是波动币（ETH/BTC 类强相关币对）的机制演示。两个币各开一条空头。
    三种"行情"：A、B 各自按同样的方向设定平移（同涨/同跌），保留各自真实波动形状；横盘 = 两个都去掉方向。
    另加"A 涨 B 跌"（比价大幅变化，是强相关币对最危险的情形）。"""
    network, address = row["network"], row["address"]
    key = (network, address); now = time.time()
    c = LP_DUAL_CACHE.get(key)          # 公网请求只读缓存；后台预取线程负责填
    if c is None:
        return {"ok": False, "error": "数据准备中：后台正在取这个池子的日线，几分钟后再刷新", "preparing": True}
    if not c["a"]:
        return {"ok": False, "error": c["note"]}
    A, B = c["a"], c["b"]
    va = row["vol_assets"]
    fee = row.get("fee_pct") or 0.05
    fund = _funding_apr_by_base()
    fa, fb = fund.get(va[0]), fund.get(va[1])
    fa = funding_apr if fa is None else fa            # 回退常数：榜里没有这个币时
    fb = funding_apr if fb is None else fb
    sa, na_, la = _funding_series_for(va[0], [d["t"] for d in A])
    sb, nb_, lb = _funding_series_for(va[1], [d["t"] for d in A])
    def run(days_a, days_b, hedge):
        return lp_sim.replay_dual(days_a, days_b, notional=notional, half_width=half_width, fee_pct=fee,
                                  tvl_usd=row.get("tvl"), funding_daily_a=fa / 365.0, funding_daily_b=fb / 365.0,
                                  hedge=hedge, fee_mult=fee_mult, funding_series_a=sa, funding_series_b=sb)
    def decomp(rows):
        last = rows[-1]
        parts = [("LP 价值变化（含币价涨跌与无常损失）", last["lp_value"] - notional), ("LP 手续费收入（估算）", last["fees"]),
                 ("永续空头盈亏（两条合计）", last["perp_pnl"]), ("资金费收支（两条合计）", last["funding"]),
                 ("对冲手续费", -last["hedge_cost"])]
        return {"parts": [{"name": n, "value": v} for n, v in parts], "total": sum(v for _, v in parts), "pnl": last["pnl"]}
    def pack(da, db):
        u, h = run(da, db, False), run(da, db, True)
        return {"price": [round(x["price"], 6) for x in u["rows"]],
                "hold": [round(x["hold_value"], 2) for x in u["rows"]],
                "unhedged": [round(x["net"], 2) for x in u["rows"]], "hedged": [round(x["net"], 2) for x in h["rows"]],
                "price_change": da[-1]["close"] / da[0]["close"] - 1,
                "price_change_b": db[-1]["close"] / db[0]["close"] - 1,
                "decomp_unhedged": decomp(u["rows"]), "decomp_hedged": decomp(h["rows"]),
                "days_in_range": sum(1 for x in u["rows"] if x["in_range"])}
    # 同方向的三种行情：两条序列用同一个累计涨跌，各自保留真实波动形状
    import math as _m
    def with_drift(days, total):
        n = len(days); rets = [_m.log(days[i]["close"] / days[i - 1]["close"]) for i in range(1, n)]
        mean = sum(rets) / len(rets); step = _m.log(1.0 + total) / len(rets)
        px = days[0]["close"]; out = [dict(days[0])]
        for i, r in enumerate(rets, start=1):
            px *= _m.exp(r - mean + step); out.append({"t": days[i]["t"], "close": px, "volume": days[i]["volume"]})
        return out
    scen = {}
    for k, label, ta_, tb_ in (("down", "下跌行情（两个币同跌 40%）", -0.40, -0.40), ("up", "上涨行情（两个币同涨 40%）", 0.40, 0.40),
                              ("flat", "横盘震荡", 0.0, 0.0), ("split", f"分叉：{va[0]} 涨 40%、{va[1]} 跌 40%", 0.40, -0.40)):
        scen[k] = {"label": label, **pack(with_drift(A, ta_), with_drift(B, tb_))}
    out = {"ok": True, "dual": True, "assets": va,
           "pool": {"name": row["name"], "dex": row.get("dex"), "network": network, "tvl": row.get("tvl"), "fee_pct": fee},
           "params": {"notional": notional, "half_width": half_width, "funding_apr": funding_apr, "days": len(A), "fee_mult": fee_mult,
                      "funding_apr_a": fa, "funding_apr_b": fb},
           "funding": {"a": {"asset": va[0], "note": na_, "daily_apr": la}, "b": {"asset": va[1], "note": nb_, "daily_apr": lb}},
           "scenarios": scen, "real": {"label": "过去 30 天真实走势", **pack(A, B)}}
    vsum = sum(d["volume"] for d in A[1:])
    out["fee_apr_equiv"] = (vsum * fee_mult * (fee / 100.0) / row["tvl"] * 365.0 / max(1, len(A) - 1)) if row.get("tvl") else None
    out["fee_apr_note"] = "把这 30 天的成交额折成手续费年化（整池口径）。同类池子长期实测年化通常远低于大行情月份。"
    out["benchmarks"] = _LP_BENCHMARKS
    out["caveats"] = [
        "两个币各自保留真实波动形状；方向是人为设定的，只用来比较“同样的波动，方向不同，结果怎么变”",
        "手续费用池子 TVL 近似我们的流动性占比；默认 ±50% 宽区间；日线收盘价、一天只调一次对冲，不含 gas 和滑点",
        f"资金费率用过去 30 天三家交易所的真实逐日费率（取中位数）：{va[0]} {na_}；{va[1]} {nb_}",
        "“分叉”情形是强相关币对最危险的一种：比价大幅变化，LP 被动变成单一币种，对冲也要跟着变",
        "这是机制演示，不是收益预测",
    ]
    return out


_LP_BENCHMARKS = [
    {"who": "一份 Base 链实盘对照（6092 USDC，25 天）", "what": "宽区间被动 LP 约等于持币 50/50 加手续费；22 天实盘 +0.6%；720 天回测 21 个参数组合没有一个稳定跑赢持币"},
    {"who": "一份 ETH/USD 小时线模拟", "what": "±5% 窄区间自动再平衡，要 111.6% 的手续费年化才能打平；ETH/USDC 0.05% 池实测平均手续费年化约 14.9%"},
    {"who": "一份 WETH/cbBTC 0.3% + Hyperliquid 永续对冲回测（回测 + 小规模影子运行）",
     "what": "手续费只够覆盖 LVR（实测手续费/LVR 比值 0.7～1.2），净收益主要来自做空永续的资金费率（83～87% 的日子为正）。回测净年化约 +6.2%（夏普 1.91，最大回撤 −2.8%），作者说自己第一版标题数字高了 3 倍，是时间窗口膨胀造成的。目前 30 天比值 0.63 低于入场门槛，作者空仓"},
    {"who": "适用范围结论", "what": "只对强相关的币对（如 ETH/BTC）可行；单个波动币种（如 WETH/USDC 这类一边是稳定币的池子）和 LINK/ETH 这类相关性弱的对不行。所以本页展示的 WETH/USDC 只是为了讲清机制，不是推荐策略"},
]


BASIS_CACHE = {}            # (ex, base) -> {"at","spot","perp","note"}
BASIS_BASES = ("BTC", "ETH")


def _basis_load(ex_id, base, fetch=False):
    """读期现日线缓存。fetch=False（默认，公网请求用）：只读缓存，没有就返回 None，绝不联网。
    fetch=True 只给后台预取线程用。"""
    key = (ex_id, base); now = time.time(); c = BASIS_CACHE.get(key)
    if c and now - c["at"] < HIST_TTL_S:
        return c
    if not fetch:
        return c            # 过期的旧数据也先顶上；完全没有则为 None
    spot, n1 = fd.fetch_daily_ohlcv_sync(ex_id, f"{base}/USDT", 30)
    perp, n2 = fd.fetch_daily_ohlcv_sync(ex_id, f"{base}/USDT:USDT", 30)
    note = "ok" if (spot and perp) else f"现货:{n1}；永续:{n2}"
    if not (spot and perp) and c and c.get("spot") and c.get("perp"):
        return c            # 这次刷新失败：保留上一份好的，不要用失败结果覆盖
    BASIS_CACHE[key] = c = {"at": now, "spot": spot, "perp": perp, "note": note}
    return c


HIST_TTL_S = 6 * 3600


@app.get("/api/basis")
def api_basis(exchange: str = "okx", base: str = "BTC", notional: float = 10000.0, leverage: float = 1.0,
              fill: str = "taker"):
    """期现（现货多 + 永续空）日线回放：用该所真实的现货日线、永续日线，和过去 30 天真实逐日资金费率（三家中位数）。
    fill：成交方式（taker / perp_maker / spot_maker / maker），决定开平仓费率。"""
    if exchange not in ("okx", "gate", "bitget"):
        return {"ok": False, "error": "exchange 只能是 okx / gate / bitget"}
    if base not in ("BTC", "ETH"):
        return {"ok": False, "error": f"{base} 暂时没有历史资金费率（目前只取了 BTC、ETH 三家的），回放会用常数 0，结果偏悲观，所以先不提供"}
    c = _basis_load(exchange, base)
    if c is None:
        return {"ok": False, "error": "数据准备中：后台正在取这家交易所的日线，几分钟后再刷新", "preparing": True}
    if not c["spot"] or not c["perp"]:
        return {"ok": False, "error": c["note"]}
    sp = {d["t"]: d for d in c["spot"]}; pp = {d["t"]: d for d in c["perp"]}
    ts = sorted(set(sp) & set(pp))
    if len(ts) < 14:
        return {"ok": False, "error": f"现货与永续共同日期只有 {len(ts)} 天，不回放"}
    spot_days = [sp[x] for x in ts]; perp_days = [pp[x] for x in ts]
    fseries, fnote, fapr = _funding_series_for(base, ts)
    f_spot, f_perp, mode, fellback = fd.leg_fees(exchange, fill)
    res = basis_sim.replay_basis(spot_days, perp_days, notional=notional, funding_series=fseries,
                                 fee_spot=f_spot, fee_perp=f_perp, leverage=leverage)
    rows = res["rows"]; last = rows[-1]
    return {"ok": True, "exchange": exchange, "base": base, "days": len(rows),
            "params": {**res["params"], "fill": fill, "fill_fell_back": fellback, "fees_verified": fd.fees_of(exchange).get("verified")},
            "funding": {"note": fnote, "daily_apr": fapr,
                        "mean_apr": (sum(x for x in fapr if x is not None) / max(1, sum(1 for x in fapr if x is not None))) if fapr else None},
            "series": {"net": [round(r["net"], 2) for r in rows], "spot": [round(r["spot"], 4) for r in rows],
                       "basis": [round(r["basis"] * 100, 4) for r in rows], "funding": [round(r["funding"], 2) for r in rows]},
            "decomp": basis_sim.decompose_basis(rows, notional),
            "summary": {"pnl": last["pnl"], "pnl_pct": last["pnl"] / notional, "ret_on_capital": last["ret_on_capital"],
                        "breakeven_day": basis_sim.breakeven_day(rows, notional),
                        "apr_on_capital": last["ret_on_capital"] * 365.0 / max(1, len(rows) - 1)},
            "caveats": [
                "日线收盘价、一天只结算一次，不含滑点；平仓费按最后一天价格估算",
                f"资金费率用过去 30 天三家交易所的真实逐日费率取中位数（{fnote}），不是你选的这一家自己的",
                "占用资金 = 现货本金 + 永续保证金（按杠杆）；“占用资金回报率”除以的是这个，不是本金",
                ("该所挂单费率没有核对，选了挂单方式也按吃单算" if fellback else f"费率取自 {exchange} 的{'已核对' if fd.fees_of(exchange).get('verified') else '未核对（通用档）'}费率"),
                "过去 30 天的结果不代表未来；费率可能转负",
            ]}


EXIT_CACHE = {"at": 0.0, "hl": {}, "other": {}, "notes": {}, "status": "empty"}   # 原始小时/8h 费率，只由后台线程写
EXIT_LOCK = threading.Lock()
EXIT_RESULT = {}            # (本金, 三个费率) -> (数据时间戳, 结果)；数据一刷新旧结果自动作废
EXIT_TTL_S = 3 * 3600
EXIT_COINS = ("BTC", "ETH")


def _exit_refresh():
    """后台取数：Hyperliquid 近 30 天每小时费率 + okx/gate/bitget 的 8h 费率。任一失败就保留旧缓存。"""
    hl_rows, other, notes = {}, {}, {}
    for coin in EXIT_COINS:
        rows, note = hl.fetch_funding_history(coin, days=30)
        notes[f"hl|{coin}"] = note
        if rows: hl_rows[coin] = rows
    for ex_id in ("okx", "gate", "bitget"):
        for coin in EXIT_COINS:
            rows, note = fd.fetch_funding_history_sync(ex_id, coin, days=30)
            notes[f"{ex_id}|{coin}"] = note
            if rows: other[f"{ex_id}|{coin}"] = rows
    with EXIT_LOCK:
        if hl_rows and other:
            EXIT_CACHE.update({"at": time.time(), "hl": hl_rows, "other": other, "notes": notes, "status": "ok"})
        else:
            EXIT_CACHE["notes"] = notes
            if EXIT_CACHE["status"] == "empty":
                EXIT_CACHE["status"] = "failed"
    return notes


def _exit_job():
    """后台线程：启动约 90 秒后取一次，之后每 3 小时刷新。公网请求只读 EXIT_CACHE，绝不联网。"""
    time.sleep(90)
    while not STOP.is_set():
        try:
            notes = _exit_refresh()
            print(f"[进场门槛] 取数完成：{ {k: v[:30] for k, v in notes.items()} }")
        except Exception as e:  # noqa: BLE001
            print(f"[进场门槛] 异常：{type(e).__name__}: {e}")
        STOP.wait(EXIT_TTL_S)


@app.get("/api/exit_sweep")
def api_exit_sweep(notional: float = 10000.0, fee_hl: float = 0.045, fee_other: float = 0.05, slip: float = 0.02):
    """进场门槛扫描。费率参数单位是 %（0.045 即 0.045%）。只读缓存，现场回放（六组×八个门槛，毫秒级）。"""
    notional = round(max(1000.0, min(notional, 1_000_000.0)), 0)
    fee_hl, fee_other, slip = (round(max(0.0, min(x, 1.0)), 4) for x in (fee_hl, fee_other, slip))   # 单位 %，夹紧到 0~1%，回显也用夹紧后的值
    fh, fo, sl = fee_hl / 100.0, fee_other / 100.0, slip / 100.0
    ck = (notional, fee_hl, fee_other, slip)
    with EXIT_LOCK:
        hit = EXIT_RESULT.get(ck)
        if hit and hit[0] == EXIT_CACHE["at"]:
            return hit[1]            # 同一份数据 + 同一组参数：直接返回，不重复回放
    with EXIT_LOCK:
        c = {"at": EXIT_CACHE["at"], "hl": EXIT_CACHE["hl"], "other": EXIT_CACHE["other"], "status": EXIT_CACHE["status"]}
    if c["status"] != "ok":
        return {"ok": False, "preparing": c["status"] == "empty",
                "error": "数据准备中：后台正在取 Hyperliquid 与三家交易所的费率历史，几分钟后刷新" if c["status"] == "empty"
                else "取数失败，稍后会自动重试"}
    groups = []
    for coin in EXIT_COINS:
        for ex_id in ("okx", "gate", "bitget"):
            o = c["other"].get(f"{ex_id}|{coin}")
            if coin not in c["hl"] or not o:
                continue
            hr = exit_sim.build_hourly(c["hl"][coin], o)
            if len(hr) < 48:
                continue
            groups.append({"coin": coin, "ex": ex_id, "hours": len(hr),
                           "stats": exit_sim.spread_stats(hr),
                           "sweep": exit_sim.sweep_thresholds(hr, notional=notional, fee_hl=fh, fee_other=fo, slip=sl),
                           "hold": exit_sim.hold_forever(hr, notional=notional, fee_hl=fh, fee_other=fo, slip=sl)})
    if not groups:
        return {"ok": False, "error": "没有可回放的组合"}
    tot = []
    for i, th in enumerate(exit_sim.SWEEP_THRESHOLDS):
        tot.append({"th": th, "n_trades": sum(g["sweep"][i]["n_trades"] for g in groups),
                    "net": round(sum(g["sweep"][i]["net"] for g in groups), 2)})
    res = {"ok": True, "updated": datetime.fromtimestamp(c["at"]).strftime("%Y-%m-%d %H:%M"),
            "params": {"notional": notional, "fee_hl_pct": fee_hl, "fee_other_pct": fee_other, "slip_pct": slip,
                       "thresholds": exit_sim.SWEEP_THRESHOLDS, "fees_verified": False},
            "payback": exit_sim.payback_table(notional, fh, fo, sl),
            "groups": groups, "total": tot,
            "hold_total": round(sum((g["hold"] or {}).get("net", 0) for g in groups), 2),
            "caveats": [
                "回放只覆盖 BTC、ETH 和过去 30 天；这个月两个币的费率都很平淡，不代表极端行情",
                "Hyperliquid 手续费用公开档位 0.045%，okx/gate/bitget 用 0.05%，滑点 0.02%/次，均未核对",
                "对手所按 8 小时结算，价差用'最近一次已发生的档位'计算，不偷看未来",
                "没有计入资金占用成本、两边保证金闲置、提现、强平风险",
                "'一直拿'是对照：开一次、拿到底，只付一次摩擦",
            ]}
    with EXIT_LOCK:
        if len(EXIT_RESULT) > 200:            # 参数组合防膨胀：满了就清空
            EXIT_RESULT.clear()
        EXIT_RESULT[ck] = (c["at"], res)
    return res


def _basis_selftest():
    import json
    from config import DATA_DIR
    out = []
    for ex_id in ("okx", "bitget", "gate"):
        for base in ("BTC", "ETH"):
            try:
                out.append({"ex": ex_id, "base": base, "result": api_basis(ex_id, base)})
            except Exception as e:  # noqa: BLE001
                out.append({"ex": ex_id, "base": base, "error": f"{type(e).__name__}: {e}"})
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "basis_selftest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[期现] 回放自检完成：{len(out)} 组，见 data/basis_selftest.json")


@app.get("/api/lp_mechanism")
def api_lp_mechanism(network: str, address: str, notional: float = 10000.0, half_width: float = 0.5,
                     funding_apr: float = 0.05, fee_mult: float = 1.0):
    """LP + 永续对冲的"机制"：同一个池子、同一段真实波动的形状，只改方向（下跌/上涨/横盘）各回放一次，
    分别给出"不对冲 / 对冲"两条净值曲线、持币对照、以及净值拆解。
    不是收益预测：方向是人为设定的，只用来比较"同样的波动，方向不同，结果怎么变"。"""
    with LP_LOCK:
        row = next((r for r in LP["rows"] if r["network"] == network and r["address"] == address), None)
    if row is None:
        return {"ok": False, "error": "这个池子不在当前列表里"}
    if (row.get("tvl") or 0) < 1e6:
        return {"ok": False, "error": "池子 TVL 不足 $1M：不展示（小池的成交额噪声太大）"}
    if "tokenized_stock" in (row.get("flags") or []):
        return {"ok": False, "error": "链上股票池：成交多为套利，不展示"}
    va = row.get("vol_assets") or []
    if len(va) == 2 and va[0] != va[1]:
        return _lp_mechanism_dual(row, notional, half_width, funding_apr, fee_mult)
    if len(va) != 1:
        return {"ok": False, "error": "这个池子没有可对冲的波动币，或两边是同一种资产的不同包装（价格几乎锁死，没有方向）"}
    key = (network, address)
    c = LP_CASE_CACHE.get(key)          # 公网请求只读缓存；后台预取线程负责填
    if c is None:
        return {"ok": False, "error": "数据准备中：后台正在取这个池子的日线，几分钟后再刷新", "preparing": True}
    base = c["days"]
    if not base:
        return {"ok": False, "error": c["note"]}
    if len(base) < 14:
        return {"ok": False, "error": f"只取到 {len(base)} 天日线，太少"}
    fseries, fnote, fapr_list = _funding_series_for(va[0], [d["t"] for d in base])
    out = {"ok": True, "pool": {"name": row["name"], "dex": row.get("dex"), "network": network,
                                "tvl": row.get("tvl"), "fee_pct": row.get("fee_pct")},
           "params": {"notional": notional, "half_width": half_width, "funding_apr": funding_apr, "days": len(base), "fee_mult": fee_mult},
           "funding": {"asset": va[0], "note": fnote, "daily_apr": fapr_list,
                       "mean_apr": (sum(x for x in fapr_list if x is not None) / max(1, sum(1 for x in fapr_list if x is not None))) if fapr_list else None},
           "scenarios": {}, "real": None}
    fee = row.get("fee_pct") or 0.3
    def run(days, hedge):
        return lp_sim.replay(days, notional=notional, half_width=half_width, fee_pct=fee,
                             tvl_usd=row.get("tvl"), funding_daily=funding_apr / 365.0, hedge=hedge, fee_mult=fee_mult,
                             funding_series=fseries)
    def pack(days):
        u, h = run(days, False), run(days, True)
        return {"price": [round(d["close"], 4) for d in days],
                "hold": [round(x["hold_value"], 2) for x in u["rows"]],
                "unhedged": [round(x["net"], 2) for x in u["rows"]],
                "hedged": [round(x["net"], 2) for x in h["rows"]],
                "price_change": days[-1]["close"] / days[0]["close"] - 1,
                "decomp_unhedged": lp_sim.decompose(u["rows"], notional),
                "decomp_hedged": lp_sim.decompose(h["rows"], notional),
                "days_in_range": sum(1 for x in u["rows"] if x["in_range"])}
    for k, meta in lp_sim.SCENARIOS.items():
        out["scenarios"][k] = {"label": meta["label"], **pack(lp_sim.make_path(base, k))}
    out["real"] = {"label": "过去 30 天真实走势", **pack(base)}
    vsum = sum(d["volume"] for d in base[1:])
    out["fee_apr_equiv"] = (vsum * fee_mult * (fee / 100.0) / row["tvl"] * 365.0 / max(1, len(base) - 1)) if row.get("tvl") else None
    out["fee_apr_note"] = "把这 30 天的成交额折成手续费年化（整池口径）。最近 30 天遇到大行情，成交量偏高；同类池子长期实测约 15%（clre 数据，ETH/USDC 0.05%），所以 1 倍是偏乐观的。"
    out["benchmarks"] = _LP_BENCHMARKS
    out["caveats"] = [
        "三种行情只改方向，波动的形状取自这个池子过去 30 天的真实日线",
        "手续费用池子 TVL 近似我们的流动性占比（没有区间内总流动性数据）；默认 ±50% 宽区间",
        "资金费率用过去 30 天三家交易所的真实逐日费率（取中位数）；情景行情只改价格方向，费率仍是真实日历日的；日线收盘价、一天只调一次对冲，不含 gas 和日内滑点",
        "这是机制演示，不是收益预测",
    ]
    return out


# ---- 前端静态文件（只在 ARM 上用）：DASH_SERVE_DIST=1 且 dist 存在时，由本后端提供；必须在所有 API 路由之后挂载 ----
if SERVE_DIST and DIST_DIR.exists():
    app.mount("/", StaticFiles(directory=str(DIST_DIR), html=True), name="dist")
    print(f"[静态] 已挂载前端 dist：{DIST_DIR}（外部访问前缀 {BASE_PATH or '/'}）")
elif SERVE_DIST:
    print(f"[静态] 设置了 DASH_SERVE_DIST=1 但 {DIST_DIR} 不存在：请先在本机 npm run build 并把 dist 一起部署")


if __name__ == "__main__":
    print(f"crypto-arb 后端启动：http://127.0.0.1:{PORT}  （关闭此窗口即停止）")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")

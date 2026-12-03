"""crypto-arb 仪表盘后端（FastAPI，端口见 .env 的 DASH_BACKEND_PORT，默认 8105）。

后台线程循环运行价差扫描（复用 core/day03_scanner 的逻辑），网页通过 /api/* 读取结果。
启动：双击程序根目录 start_dashboard.bat；或在程序根目录执行
    python src\\backend\\app.py
"""
import csv
import re
import os
import asyncio
import sys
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
from fastapi import FastAPI  # noqa: E402

import day03_scanner as sc  # noqa: E402
import funding as fd  # noqa: E402
import lp  # noqa: E402
from config import LOG_DIR  # noqa: E402

PORT = int(os.getenv("DASH_BACKEND_PORT", "8105"))   # 端口在 .env 配置，避开 ARB 下其他程序
HISTORY_LEN = 720    # 每个交易对保留最近 720 轮（约 3 小时）
FUNDING_INTERVAL_SEC = 120   # 资金费率每 2 分钟拉一轮（费率按小时/4h/8h 才变，不需要更快）
FUNDING_HISTORY_LEN = 720    # 每个币保留最近 720 个采样点（约 24 小时）

FUND_LOCK = threading.Lock()
FUND = {
    "board": [],          # 最新一轮的汇总榜
    "per_ex": {},         # 各所这一轮是否成功、耗时、条数
    "rounds": 0,
    "last_at": None,
    "history": {},        # base -> deque[{t, <ex>: apr}]
    "params": {"hold_days": fd.HOLD_DAYS, "cost_pct": round(fd.round_trip_cost() * 100, 3),
               "exchanges": fd.FUNDING_EXCHANGES,
               "fees": {k: {"spot_pct": round(v["spot"]*100, 4), "perp_pct": round(v["perp"]*100, 4),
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

    LOG_DIR.mkdir(exist_ok=True)
    log_path = LOG_DIR / f"dashboard_{datetime.now():%Y%m%d}.csv"
    new_file = not log_path.exists()
    f = open(log_path, "a", newline="", encoding="utf-8-sig")
    writer = csv.writer(f)
    if new_file:
        writer.writerow(["time", "symbol", "buy", "sell", "ask", "bid",
                         "gross%", "fee_buy%", "fee_sell%", "slippage%", "cost%", "net%"])
    STATE["log_path"] = str(log_path)

    try:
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
                writer.writerow([now, symbol, best["buy"], best["sell"], best["ask"], best["bid"]]
                                + [round(best[k] * 100, 5) for k in
                                   ("gross", "fee_buy", "fee_sell", "slippage", "cost", "net")])
            f.flush()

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
    finally:
        f.close()




def _save_funding_snapshot(rows, now):
    """把这一轮每个币在每家的原始费率追加到 data/funding_日期.csv，方便事后分析和回测。"""
    try:
        from config import DATA_DIR
        DATA_DIR.mkdir(exist_ok=True)
        path = DATA_DIR / f"funding_{datetime.now():%Y%m%d}.csv"
        new_file = not path.exists()
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["time", "exchange", "base", "rate", "interval_h", "interval_known", "apr"])
            for r in rows:
                w.writerow([now, r["exchange"], r["base"], r["rate"], r["interval_h"],
                            int(r["interval_known"]), round(r["apr"], 6)])
    except Exception as e:  # noqa: BLE001  落盘失败不能影响页面
        print(f"[资金费率] 快照写入失败：{type(e).__name__}: {e}")


def funding_loop():
    """独立线程里跑自己的 asyncio 事件循环：并发拉各所资金费率，汇总成榜。"""
    async def run():
        exs, pending = await fd.init_funding_exchanges()
        with FUND_LOCK:
            FUND["per_ex"] = {e: ({"ok": True, "n": 0, "secs": None} if e in exs
                                  else {"ok": False, "error": "初始化中", "initializing": True, "n": 0, "tries": 0})
                              for e in fd.FUNDING_EXCHANGES}
        if pending:
            print(f"[资金费率] {', '.join(pending)} 初始化失败，先用其余交易所跑，"
                  f"每 {fd.REJOIN_EVERY} 轮会尝试把它们加回来。")
        if not exs and not pending:
            print("[资金费率] 没有可用的交易所，资金费率页面将为空。")
            return
        cache = {}   # 每家上一次成功的数据，失败时顶上（并标注多久前）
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
                # 仍在 pending 的交易所，在页面上显示"初始化中"，而不是消失
                for ex_id in pending:
                    per_ex[ex_id] = {"ok": False, "error": "初始化中", "initializing": True, "n": 0, "tries": 0}
                board = fd.build_board(rows, spot_by_ex)
                now = datetime.now().strftime("%H:%M:%S")
                # 快照只记录这一轮新取到的数据，不记录缓存的旧数据（否则会污染事后统计）
                _save_funding_snapshot([r for r in rows if r.get("age_sec", 0) == 0], now)
                with FUND_LOCK:
                    FUND["board"] = board
                    FUND["per_ex"] = per_ex
                    FUND["rounds"] += 1
                    FUND["last_at"] = now
                    for b in board:
                        dq = FUND["history"].setdefault(b["base"], deque(maxlen=FUNDING_HISTORY_LEN))
                        point = {"t": now}
                        for ex_id, v in b["venues"].items():
                            point[ex_id] = v["apr"]
                        dq.append(point)
                await asyncio.sleep(FUNDING_INTERVAL_SEC)
        finally:
            for ex, _perps, _spot in exs.values():
                await ex.close()
    try:
        asyncio.run(run())
    except Exception as e:  # noqa: BLE001
        print(f"[资金费率] 线程异常退出：{type(e).__name__}: {e}")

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
                if k % 4 == 0 or k == len(todo):          # 每 4 个池刷新一次页面与脉搏，别太碎
                    publish(raw)
                    pulse(f"波动率 {k}/{len(todo)}，成功 {ok}（最近一次：{note}）")
            publish(raw)
            with LP_LOCK:
                LP["rounds"] += 1
            pulse(f"第 {LP['rounds']} 轮完成：{len(LP['rows'])} 个池，波动率 {ok}/{len(todo)}")
            _save_lp_snapshot(LP["rows"], per_net, time.time() - t0)
        except Exception as e:  # noqa: BLE001
            pulse(f"异常 {type(e).__name__}: {str(e)[:80]}")
            _save_lp_snapshot(list(LP["rows"]), per_net, time.time() - t0, err=f"{type(e).__name__}: {str(e)[:200]}")
        STOP.wait(LP_INTERVAL_SEC)


@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=scan_loop, daemon=True).start()
    threading.Thread(target=funding_loop, daemon=True).start()
    threading.Thread(target=lp_loop, daemon=True).start()
    yield
    STOP.set()


app = FastAPI(title="crypto-arb dashboard", lifespan=lifespan)


@app.get("/api/status")
def status():
    with LOCK:
        return {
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


if __name__ == "__main__":
    print(f"crypto-arb 后端启动：http://127.0.0.1:{PORT}  （关闭此窗口即停止）")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")

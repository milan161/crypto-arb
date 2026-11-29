"""crypto-arb 仪表盘后端（FastAPI，端口见 .env 的 DASH_BACKEND_PORT，默认 8105）。

后台线程循环运行价差扫描（复用 core/day03_scanner 的逻辑），网页通过 /api/* 读取结果。
启动：双击程序根目录 start_dashboard.bat；或在程序根目录执行
    python src\\backend\\app.py
"""
import csv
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

@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=scan_loop, daemon=True).start()
    threading.Thread(target=funding_loop, daemon=True).start()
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


if __name__ == "__main__":
    print(f"crypto-arb 后端启动：http://127.0.0.1:{PORT}  （关闭此窗口即停止）")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")

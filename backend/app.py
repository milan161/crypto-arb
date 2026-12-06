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
import lp_sim  # noqa: E402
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
    threading.Thread(target=scan_loop, daemon=True).start()
    threading.Thread(target=funding_loop, daemon=True).start()
    threading.Thread(target=lp_loop, daemon=True).start()
    threading.Thread(target=_restart_watchdog, daemon=True).start()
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


LP_CASE_CACHE = {}      # (network, address) -> {"at": 时间戳, "days": [...], "note": ...}，日线 6 小时内不重取
LP_CASE_TTL = 6 * 3600


@app.get("/api/lp_case")
def api_lp_case(network: str, address: str, notional: float = 10000.0, half_width: float = 0.5,
                hedge: bool = True, funding_apr: float = 0.0):
    """LP（可选永续对冲）纸面交易：用过去 30 天日线回放。
    funding_apr：做空永续的年化收益（小数，正=收钱），回放没有历史费率，用这个常数；页面必须写明。"""
    with LP_LOCK:
        row = next((r for r in LP["rows"] if r["network"] == network and r["address"] == address), None)
    if row is None:
        return {"ok": False, "error": "这个池子不在当前列表里（可能还没采到，或已被淘汰）"}
    if (row.get("tvl") or 0) < 1e6:
        return {"ok": False, "error": "池子 TVL 不足 $1M：不做回放（小池的日线成交额噪声太大，结果没有意义）"}
    key = (network, address)
    now = time.time()
    c = LP_CASE_CACHE.get(key)
    if not c or now - c["at"] > LP_CASE_TTL:
        days, note = lp.fetch_daily_for_sim(network, address)
        LP_CASE_CACHE[key] = c = {"at": now, "days": days, "note": note}
    days = c["days"]
    if not days:
        return {"ok": False, "error": c["note"]}
    if len(days) < 7:
        return {"ok": False, "error": f"只取到 {len(days)} 天日线，太少，不回放（新池子？）"}
    try:
        res = lp_sim.replay(days, notional=notional, half_width=half_width, fee_pct=row.get("fee_pct") or 0.3,
                            tvl_usd=row.get("tvl"), funding_daily=funding_apr / 365.0, hedge=hedge)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"回放出错：{type(e).__name__}: {e}"}
    rows = res["rows"]
    last = rows[-1]
    return {
        "ok": True, "pool": {"name": row["name"], "dex": row.get("dex"), "network": network, "tvl": row.get("tvl"),
                             "fee_pct": row.get("fee_pct")},
        "params": res["params"], "days": len(rows),
        "rows": rows,
        "summary": {"pnl": last["pnl"], "pnl_pct": last["pnl"] / notional, "vs_hold": last["vs_hold"],
                    "fees": last["fees"], "funding": last["funding"], "perp_pnl": last["perp_pnl"],
                    "hedge_cost": last["hedge_cost"], "days_in_range": sum(1 for r in rows if r["in_range"]),
                    "apr_pnl": last["pnl"] / notional * 365.0 / max(1, len(rows) - 1)},
        "caveats": [
            "手续费用 池子 TVL 近似我们的流动性占比，没有区间内总流动性数据，窄区间会高估；这里默认 ±50% 宽区间",
            "日线收盘价、一天只调一次对冲，没有日内波动、滑点和 gas",
            f"资金费率用常数 {funding_apr*100:.1f}% 年化（回放没有历史费率）",
            "过去 30 天的结果不代表未来",
        ],
    }


LP_DUAL_CACHE = {}


def _lp_mechanism_dual(row, notional, half_width, funding_apr, fee_mult):
    """两边都是波动币（ETH/BTC 类强相关币对）的机制演示。两个币各开一条空头。
    三种"行情"：A、B 各自按同样的方向设定平移（同涨/同跌），保留各自真实波动形状；横盘 = 两个都去掉方向。
    另加"A 涨 B 跌"（比价大幅变化，是强相关币对最危险的情形）。"""
    network, address = row["network"], row["address"]
    key = (network, address); now = time.time()
    c = LP_DUAL_CACHE.get(key)
    if not c or now - c["at"] > LP_CASE_TTL:
        a, b, note = lp.fetch_daily_dual(network, address)
        LP_DUAL_CACHE[key] = c = {"at": now, "a": a, "b": b, "note": note}
    if not c["a"]:
        return {"ok": False, "error": c["note"]}
    A, B = c["a"], c["b"]
    va = row["vol_assets"]
    fee = row.get("fee_pct") or 0.05
    fund = _funding_apr_by_base()
    fa, fb = fund.get(va[0]), fund.get(va[1])
    # 资金费率：优先用资金费率榜里这两个币的真实中位数，缺失才退回页面传入的常数
    fa = funding_apr if fa is None else fa
    fb = funding_apr if fb is None else fb
    def run(days_a, days_b, hedge):
        return lp_sim.replay_dual(days_a, days_b, notional=notional, half_width=half_width, fee_pct=fee,
                                  tvl_usd=row.get("tvl"), funding_daily_a=fa / 365.0, funding_daily_b=fb / 365.0,
                                  hedge=hedge, fee_mult=fee_mult)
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
           "scenarios": scen, "real": {"label": "过去 30 天真实走势", **pack(A, B)}}
    vsum = sum(d["volume"] for d in A[1:])
    out["fee_apr_equiv"] = (vsum * fee_mult * (fee / 100.0) / row["tvl"] * 365.0 / max(1, len(A) - 1)) if row.get("tvl") else None
    out["fee_apr_note"] = "把这 30 天的成交额折成手续费年化（整池口径）。同类池子长期实测年化通常远低于大行情月份。"
    out["benchmarks"] = _LP_BENCHMARKS
    out["caveats"] = [
        "两个币各自保留真实波动形状；方向是人为设定的，只用来比较“同样的波动，方向不同，结果怎么变”",
        "手续费用池子 TVL 近似我们的流动性占比；默认 ±50% 宽区间；日线收盘价、一天只调一次对冲，不含 gas 和滑点",
        f"资金费率用资金费率榜里这两个币的当前中位数（{va[0]} {fa*100:.1f}%、{va[1]} {fb*100:.1f}% 年化），常数；真实费率会变，甚至转负",
        "“分叉”情形是强相关币对最危险的一种：比价大幅变化，LP 被动变成单一币种，对冲也要跟着变",
        "这是机制演示，不是收益预测",
    ]
    return out


_LP_BENCHMARKS = [
    {"who": "homos（Base 链，真金白银 6092 USDC，25 天）", "what": "宽区间被动 LP 约等于持币 50/50 加手续费；22 天实盘 +0.6%；720 天回测 21 个参数组合没有一个稳定跑赢持币"},
    {"who": "clre-rebalancing-study（ETH/USD 小时线模拟）", "what": "±5% 窄区间自动再平衡，要 111.6% 的手续费年化才能打平；ETH/USDC 0.05% 池实测平均手续费年化约 14.9%"},
    {"who": "hedged-clmm（WETH/cbBTC 0.3% + Hyperliquid 永续对冲，作者回测 + 小规模影子运行）",
     "what": "手续费只够覆盖 LVR（实测手续费/LVR 比值 0.7～1.2），净收益主要来自做空永续的资金费率（83～87% 的日子为正）。回测净年化约 +6.2%（夏普 1.91，最大回撤 −2.8%），作者说自己第一版标题数字高了 3 倍，是时间窗口膨胀造成的。目前 30 天比值 0.63 低于入场门槛，作者空仓"},
    {"who": "同一项目的适用范围结论", "what": "只对强相关的币对（如 ETH/BTC）可行；单个波动币种（如 WETH/USDC 这类一边是稳定币的池子）和 LINK/ETH 这类相关性弱的对不行。所以本页展示的 WETH/USDC 只是为了讲清机制，不是推荐策略"},
]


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
    now = time.time()
    c = LP_CASE_CACHE.get(key)
    if not c or now - c["at"] > LP_CASE_TTL:
        days, note = lp.fetch_daily_for_sim(network, address)
        LP_CASE_CACHE[key] = c = {"at": now, "days": days, "note": note}
    base = c["days"]
    if not base:
        return {"ok": False, "error": c["note"]}
    if len(base) < 14:
        return {"ok": False, "error": f"只取到 {len(base)} 天日线，太少"}
    out = {"ok": True, "pool": {"name": row["name"], "dex": row.get("dex"), "network": network,
                                "tvl": row.get("tvl"), "fee_pct": row.get("fee_pct")},
           "params": {"notional": notional, "half_width": half_width, "funding_apr": funding_apr, "days": len(base), "fee_mult": fee_mult},
           "scenarios": {}, "real": None}
    fee = row.get("fee_pct") or 0.3
    def run(days, hedge):
        return lp_sim.replay(days, notional=notional, half_width=half_width, fee_pct=fee,
                             tvl_usd=row.get("tvl"), funding_daily=funding_apr / 365.0, hedge=hedge, fee_mult=fee_mult)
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
        f"资金费率用常数 {funding_apr*100:.1f}% 年化（没有历史费率）；日线收盘价、一天只调一次对冲，不含 gas 和日内滑点",
        "这是机制演示，不是收益预测",
    ]
    return out


if __name__ == "__main__":
    print(f"crypto-arb 后端启动：http://127.0.0.1:{PORT}  （关闭此窗口即停止）")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")

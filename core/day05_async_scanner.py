"""阶段2 第2步：asyncio 并发扫描器（只看不下单）。

和 day03_scanner.py 算的是同一个净价差，区别在取价方式：
    同步版：3 家 × 5 个币 = 15 次请求，一个接一个，每轮约 5.5 秒
    并发版：15 次请求同时发出，每轮只等最慢的那一个

用法（程序根目录执行）:
    python src\\core\\day05_async_scanner.py --once
    python src\\core\\day05_async_scanner.py --minutes 30

三件事（对应计划书阶段 2 的"请求治理"）:
    1. 限频：ccxt 异步版的 enableRateLimit 会排队，不会触发交易所限频
    2. 超时：每个请求最多等 TIMEOUT_SEC 秒，超时只算这一个请求失败
    3. 隔离：asyncio.gather(return_exceptions=True)，一个失败不会拖垮其他
"""
import argparse
import asyncio
import csv
import time
from datetime import datetime

import ccxt
import ccxt.async_support as ccxta

from config import LOG_DIR, get
from day03_scanner import EXCHANGES, SYMBOLS, THRESHOLD, evaluate

# ===== 可调参数 =====
INTERVAL_SEC = 5       # 每轮之间的间隔（并发版很快，可以缩短）
TIMEOUT_SEC = 15       # 单个请求最多等多久
RETRIES = 2            # 单个请求失败后最多再试几次
INIT_TIMEOUT_SEC = 40  # 初始化（load_markets）单次最多等多久，要下载整个市场列表所以更长
INIT_TRIES = 3         # 初始化最多试几次
REJOIN_EVERY = 6       # 有交易所初始化失败时，每隔几轮再尝试把它加回来
# ====================


def make_async_exchange(exchange_id):
    params = {"enableRateLimit": True, "timeout": TIMEOUT_SEC * 1000}
    proxy = get("HTTPS_PROXY")
    if proxy:
        params["httpsProxy"] = proxy
    # 只加载现货市场：gate 默认会把合约、期权的市场列表也下载一遍，
    # 体积大又容易超时，而本扫描器只做现货。
    # 注意：这个选项是否对每家交易所都生效，以 [初始化] 的结果为准。
    if exchange_id == "gate":
        params["options"] = {"defaultType": "spot"}
    return getattr(ccxta, exchange_id)(params)


async def with_retry_async(coro_fn, *args, tries=RETRIES + 1, wait=1.0, label=""):
    """网络类错误自动重试；403 这类地区限制重试没用，直接抛出。"""
    for i in range(1, tries + 1):
        try:
            return await coro_fn(*args)
        except ccxt.NetworkError as e:
            if "403" in str(e) or i == tries:
                raise
            await asyncio.sleep(wait)
            wait *= 2


async def init_one(ex_id):
    """初始化一家：load_markets 比普通请求慢（要下载整个市场列表），所以超时更长、重试更多。

    成功返回 ex；失败返回 None（并关闭连接）。"""
    ex = make_async_exchange(ex_id)
    ex.timeout = INIT_TIMEOUT_SEC * 1000
    try:
        await asyncio.wait_for(
            with_retry_async(ex.load_markets, tries=INIT_TRIES, wait=2.0, label=ex_id),
            timeout=INIT_TIMEOUT_SEC * INIT_TRIES + 20,
        )
    except Exception as e:  # noqa: BLE001  一家初始化失败不能影响别家
        print(f"[初始化] {ex_id:6} 失败：{type(e).__name__}: {str(e)[:80]}")
        await ex.close()
        return None
    ex.timeout = TIMEOUT_SEC * 1000   # 初始化完成后，恢复成普通请求的超时
    print(f"[初始化] {ex_id:6} OK，市场数 {len(ex.markets)}")
    return ex


async def init_exchanges():
    """并发初始化所有交易所。返回 (成功的 {id: ex}, 失败的 id 列表)。"""
    ids = list(EXCHANGES)
    results = await asyncio.gather(*[init_one(i) for i in ids])
    ok = {i: ex for i, ex in zip(ids, results) if ex is not None}
    pending = [i for i, ex in zip(ids, results) if ex is None]
    return ok, pending


async def fetch_one(ex_id, ex, symbol):
    """取一个交易所的一个币的 ticker，返回 (ex_id, symbol, ticker或异常, 耗时秒)。"""
    t0 = time.perf_counter()
    try:
        t = await asyncio.wait_for(
            with_retry_async(ex.fetch_ticker, symbol, label=f"{ex_id} {symbol}"),
            timeout=TIMEOUT_SEC * (RETRIES + 1),
        )
        return ex_id, symbol, t, time.perf_counter() - t0
    except Exception as e:  # noqa: BLE001  单个请求失败不能影响别的请求
        return ex_id, symbol, e, time.perf_counter() - t0


async def scan_round(exs):
    """一轮：全部请求同时发出。

    返回 (quotes_by_symbol, 失败列表, 总耗时, 各交易所耗时)。
    各交易所耗时 = {交易所: (这家请求里最慢的耗时, 这家请求数)}，用来看并发的样子：
    串行时总耗时 ≈ 各家耗时相加；并发时 ≈ 其中最大的一个。
    """
    t0 = time.perf_counter()
    jobs = [fetch_one(ex_id, ex, s) for s in SYMBOLS for ex_id, ex in exs.items() if s in ex.markets]
    results = await asyncio.gather(*jobs)
    quotes = {s: {} for s in SYMBOLS}
    fails = []
    per_ex = {}
    for ex_id, symbol, res, secs in results:
        slowest, n = per_ex.get(ex_id, (0.0, 0))
        per_ex[ex_id] = (max(slowest, secs), n + 1)
        if isinstance(res, Exception):
            fails.append((ex_id, symbol, type(res).__name__))
        elif res.get("bid") and res.get("ask"):
            quotes[symbol][ex_id] = res
    return quotes, fails, time.perf_counter() - t0, per_ex


class _SyncView:
    """evaluate() 只读 ex.markets[symbol]['taker']，给它一个只带 markets 的外壳即可。"""

    def __init__(self, ex):
        self.markets = ex.markets


async def main_async(args):
    exs, pending = await init_exchanges()
    if len(exs) < 2:
        for ex in exs.values():
            await ex.close()
        raise SystemExit("可用交易所不足两家，无法比价。")
    views = {k: _SyncView(v) for k, v in exs.items()}
    if pending:
        print(f"[提示] {', '.join(pending)} 初始化失败，先用其余交易所跑，"
              f"每 {REJOIN_EVERY} 轮会尝试把它们加回来。")

    LOG_DIR.mkdir(exist_ok=True)
    log_path = LOG_DIR / f"async_scanner_{datetime.now():%Y%m%d}.csv"
    new_file = not log_path.exists()
    f = open(log_path, "a", newline="", encoding="utf-8-sig")
    writer = csv.writer(f)
    if new_file:
        writer.writerow(["time", "round_sec", "symbol", "buy", "sell", "ask", "bid",
                         "gross%", "cost%", "net%"])

    end = time.time() + args.minutes * 60 if args.minutes else None
    rounds, total_fail, elapsed_list = 0, 0, []
    try:
        while True:
            rounds += 1
            now = datetime.now().strftime("%H:%M:%S")
            # 有交易所初始化失败：每隔 REJOIN_EVERY 轮尝试把它加回来（成功就并入下一轮比价）
            if pending and rounds > 1 and (rounds - 1) % REJOIN_EVERY == 0:
                print(f"[重试加入] 尝试重新初始化: {', '.join(pending)}")
                retried = await asyncio.gather(*[init_one(i) for i in pending])
                still = []
                for i, ex in zip(pending, retried):
                    if ex is None:
                        still.append(i)
                    else:
                        exs[i] = ex
                        views[i] = _SyncView(ex)
                        print(f"[重试加入] {i} 已加入，下一轮起参与比价")
                pending = still
            quotes, fails, took, per_ex = await scan_round(exs)
            elapsed_list.append(took)
            total_fail += len(fails)

            print(f"\n=== 第 {rounds} 轮 {now}  耗时 {took:.2f} 秒  失败 {len(fails)} ===")
            # 并发日志：各家交易所这一轮里最慢的那个请求花了多久
            slow_name = max(per_ex, key=lambda k: per_ex[k][0])
            parts = "  ".join(f"{k} {v[0]:.2f}s({v[1]}个)" for k, v in per_ex.items())
            serial_sum = sum(v[0] for v in per_ex.values())
            print(f"  各所最慢请求: {parts}  | 最慢的是 {slow_name}；"
                  f"若串行约需 ≥{serial_sum:.2f}s，并发实际 {took:.2f}s")
            print(f"{'交易对':10}{'买入所':7}{'卖出所':7}{'毛价差':>10}{'成本':>9}{'净价差':>10}")
            for symbol in SYMBOLS:
                if len(quotes[symbol]) < 2:
                    print(f"{symbol:10}可用报价不足两家，跳过")
                    continue
                best = evaluate(views, symbol, quotes[symbol])[0]
                flag = "  ★机会" if best["net"] > THRESHOLD else ""
                print(f"{symbol:10}{best['buy']:7}{best['sell']:7}"
                      f"{best['gross']*100:>9.4f}%{best['cost']*100:>8.3f}%"
                      f"{best['net']*100:>9.4f}%{flag}")
                writer.writerow([now, round(took, 2), symbol, best["buy"], best["sell"],
                                 best["ask"], best["bid"]]
                                + [round(best[k] * 100, 5) for k in ("gross", "cost", "net")])
            for ex_id, symbol, name in fails:
                print(f"  [失败] {ex_id} {symbol}: {name}")
            f.flush()

            if args.once or (end and time.time() >= end):
                break
            await asyncio.sleep(INTERVAL_SEC)
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n手动停止。")
    finally:
        f.close()
        for ex in exs.values():
            await ex.close()   # 异步版必须关闭，否则会有 "Unclosed client session" 警告
        if elapsed_list:
            avg = sum(elapsed_list) / len(elapsed_list)
            print(f"\n共 {rounds} 轮，每轮平均 {avg:.2f} 秒（最慢 {max(elapsed_list):.2f}），"
                  f"累计失败 {total_fail} 次\n明细已写入 {log_path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--minutes", type=float, default=0, help="运行时长，0 表示一直运行")
    args = ap.parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

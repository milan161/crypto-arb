"""资金费率核心逻辑（纯函数 + 取数）。

口径（依据 2026-11-29 对 okx / gate / bitget 的真实返回）:
    年化 APR   = 单次费率 × (24 ÷ 结算周期小时数) × 365
    周期        = 逐币取自返回的 interval 字段（同一家交易所里 4h 和 8h 的币混在一起）
    bitget      = interval 为空，不猜：按 8 小时估算，并标记 interval_known=False
    只保留 USDT 本位的加密币永续，股票类永续（费率恒为 0）不进榜

净年化（同所现货多 + 永续空 / 持有 HOLD_DAYS 天）:
    净年化 = 费率年化 − 开平仓手续费 ÷ 持有天数 × 365
    开平仓手续费 = 现货买卖各一次 + 永续开平各一次，共 4 次 taker 费（默认值，见 FEE_*）
    费率为负时做空会付钱，这类行同样显示，方向由 side 字段标明。
"""
import asyncio
import time

import ccxt
import ccxt.async_support as ccxta

from config import get

# ===== 可调参数 =====
FUNDING_EXCHANGES = ["okx", "gate", "bitget"]   # bybit / binance 在当前网络下 403 / 451
HOLD_DAYS = 30                 # 假设持有多少天，用来摊销开平仓成本
FEE_SPOT_TAKER = 0.0010        # 现货 taker 默认 0.10%（ccxt 默认档位，未计 VIP / 折扣）
FEE_PERP_TAKER = 0.0005        # 永续 taker 默认 0.05%
DEFAULT_INTERVAL_H = 8         # interval 缺失时的估算周期
# 各所"默认基准费率"（每小时费率）。依据 2026-11-29 对三家全量费率的实测：
#   okx / gate：约 44% / 59% 的非零费率币，每小时费率恰好 = 0.00125%（即每 8h 0.01%，年化 10.95%），几轮采样一动不动
#   bitget   ：约 51% 的币是 0.000625%/h（每 8h 0.005%，年化约 5.48%），另有约 9% 是 0.00125%/h
# 这些是交易所的固定基准利率，不是市场上真实的多空供需，不应当作"机会"。
DEFAULT_HOURLY = {
    "okx": [1.25e-5, 2.5e-5],
    "gate": [1.25e-5, 2.5e-5],
    "bitget": [6.25e-6, 1.25e-5],
}
DEFAULT_TOL = 0.002            # 相对容差 0.2%
INIT_TIMEOUT_SEC = 40          # 初始化（load_markets）单次最多等多久，要下载整个市场列表所以更长
INIT_TRIES = 3                 # 初始化最多试几次
REJOIN_EVERY = 3               # 有交易所初始化失败时，每隔几轮再尝试把它加回来
FETCH_TRIES = 3                # 整批取数失败时最多试几次（gate 一次要返回 1000+ 个币，最容易超时）
FETCH_RETRY_WAIT = 3.0         # 第一次重试前等几秒，之后翻倍
STALE_MAX_SEC = 30 * 60        # 缓存的旧数据超过 30 分钟就不再使用（费率已经过时太多）
MIN_QUOTE_VOLUME_USD = 1_000_000   # 永续 24h 成交额门槛：低于它的合约不进"期现"榜（太冷，进不去也出不来）
MIN_SPOT_VOLUME_USD = 300_000     # 现货 24h 成交额门槛
TIMEOUT_SEC = 30
# ====================


def parse_interval_hours(interval):
    """'8h' -> 8.0 ；'4h' -> 4.0 ；'1h' -> 1.0 ；None / 无法解析 -> None"""
    if not interval or not isinstance(interval, str):
        return None
    s = interval.strip().lower()
    try:
        if s.endswith("h"):
            return float(s[:-1])
        if s.endswith("m"):
            return float(s[:-1]) / 60
        if s.endswith("d"):
            return float(s[:-1]) * 24
    except ValueError:
        return None
    return None


def to_apr(rate, interval_hours):
    """单次费率 -> 年化（小数，0.05 = 5%）。"""
    return rate * (24.0 / interval_hours) * 365.0


# 各交易所的实际费率（小数，吃单 taker）。verified=True 表示来自用户账户截图，False 表示沿用通用档、尚未核对。
# okx：普通用户，现货 吃0.10%/挂0.08%，合约 吃0.05%/挂0.02%（用户截图 2026-11-29）
EXCHANGE_FEES = {
    "okx":    {"spot": 0.0010, "perp": 0.0005, "spot_maker": 0.0008, "perp_maker": 0.0002, "verified": True},
    "gate":   {"spot": FEE_SPOT_TAKER, "perp": FEE_PERP_TAKER, "verified": False},
    "bitget": {"spot": FEE_SPOT_TAKER, "perp": FEE_PERP_TAKER, "verified": False},
}


def fees_of(ex_id):
    return EXCHANGE_FEES.get(ex_id) or {"spot": FEE_SPOT_TAKER, "perp": FEE_PERP_TAKER, "verified": False}


# 成交方式：开仓/平仓时，现货腿、永续腿各自用挂单(maker)还是吃单(taker)。
# 现实里常见做法是"先挂一条腿，成交后另一条立刻吃单"（保证两腿很快都成交，又省一部分费）。
FILL_MODES = {
    "taker":        {"label": "全吃单",              "spot": "taker", "perp": "taker"},
    "perp_maker":   {"label": "先挂永续，再吃现货",   "spot": "taker", "perp": "maker"},
    "spot_maker":   {"label": "先挂现货，再吃永续",   "spot": "maker", "perp": "taker"},
    "maker":        {"label": "全挂单",              "spot": "maker", "perp": "maker"},
}
DEFAULT_FILL_MODE = "perp_maker"


def leg_fees(ex_id, mode=None):
    """返回 (现货单边费率, 永续单边费率, 实际用的方式, 是否因缺挂单费率而退回吃单)。
    交易所没有核对过挂单费率（没有 spot_maker / perp_maker）时，挂单的那条腿退回吃单。"""
    f = fees_of(ex_id) if ex_id else {"spot": FEE_SPOT_TAKER, "perp": FEE_PERP_TAKER}
    m = FILL_MODES.get(mode or DEFAULT_FILL_MODE) or FILL_MODES[DEFAULT_FILL_MODE]
    fallback = False
    spot = f["spot"]
    perp = f["perp"]
    if m["spot"] == "maker":
        if f.get("spot_maker") is not None:
            spot = f["spot_maker"]
        else:
            fallback = True
    if m["perp"] == "maker":
        if f.get("perp_maker") is not None:
            perp = f["perp_maker"]
        else:
            fallback = True
    return spot, perp, (mode or DEFAULT_FILL_MODE), fallback


def round_trip_cost(ex_id=None, mode=None):
    """现货 + 永续 各开平一次，共 4 次成交的费率合计（小数）。mode 不给用默认成交方式。
    ex_id 不给时（没有具体交易所）用通用吃单档，保持旧调用兼容。"""
    if not ex_id:
        return 2 * FEE_SPOT_TAKER + 2 * FEE_PERP_TAKER
    spot, perp, _, _ = leg_fees(ex_id, mode)
    return 2 * spot + 2 * perp


def net_apr(apr, hold_days=HOLD_DAYS, ex_id=None, mode=None):
    """扣掉开平仓成本摊销后的年化。费率为负时，反向（现货空/永续多）不可行，仍按 abs 展示方向。"""
    gross = abs(apr)
    return gross - round_trip_cost(ex_id, mode) / hold_days * 365.0


def breakeven_days(apr, ex_id=None, mode=None):
    """费率年化要持有多少天才能覆盖开平仓成本（apr 为 0 或太小返回 None）。"""
    daily = abs(apr) / 365.0
    if daily <= 1e-9:
        return None
    return round_trip_cost(ex_id, mode) / daily


def is_crypto_usdt_perp(m):
    """USDT 本位线性永续，且不是股票 / 指数类（用基础币种符号 + 活跃标记粗筛，真正的过滤靠费率恒为 0）。"""
    return bool(m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active", True))


def is_default_rate(ex_id, rate, interval_hours):
    """这条费率是不是该交易所的"默认基准费率"（只看数值，几轮不变的验证见 docs）。"""
    if abs(rate) < 1e-12 or not interval_hours:
        return False
    hourly = abs(rate) / interval_hours
    for t in DEFAULT_HOURLY.get(ex_id, []):
        if abs(hourly - t) / t < DEFAULT_TOL:
            return True
    return False


def normalize_one(ex_id, symbol, r):
    """把 ccxt 返回的单条费率整理成统一结构；缺费率返回 None。"""
    rate = r.get("fundingRate")
    if rate is None:
        return None
    hours = parse_interval_hours(r.get("interval"))
    known = hours is not None
    if not known:
        hours = DEFAULT_INTERVAL_H
    apr = to_apr(rate, hours)
    return {
        "exchange": ex_id,
        "symbol": symbol,
        "base": symbol.split("/")[0],
        "rate": rate,
        "interval_h": hours,
        "interval_known": known,
        "apr": apr,
        "is_default": is_default_rate(ex_id, rate, hours),
        "next_ts": r.get("nextFundingTimestamp") or r.get("fundingTimestamp"),
        "mark": r.get("markPrice"),
    }


def build_board(all_rows, spot_by_ex=None):
    """按币种汇总，并给每个币标出"能不能做期现"以及原因。

    spot_by_ex: {交易所: 该所有 USDT 现货的币种集合}。None 或某所集合为空 = 该所现货信息未知。

    期现要求同一家交易所里既有永续又有现货：
        spot_ok = 该币的最高/最低费率所之一，在同一所有现货
    只有 spot_ok 为 True 的币才有"期现净年化"；否则 net_apr 为 None 并写明 reason。
    """
    spot_by_ex = spot_by_ex or {}
    by_base = {}
    for row in all_rows:
        by_base.setdefault(row["base"], []).append(row)

    board = []
    for base, rows in by_base.items():
        # 费率恒为 0 的（股票类等）整币过滤
        if all(abs(x["rate"]) < 1e-12 for x in rows):
            continue
        rows_sorted = sorted(rows, key=lambda x: x["apr"], reverse=True)
        best, worst = rows_sorted[0], rows_sorted[-1]
        spread_apr = best["apr"] - worst["apr"] if len(rows) >= 2 else None

        # ---- 期现候选：只在"费率为正、且同一所有现货"的行里选年化最高的 ----
        carry = None
        reason = None
        positives_all = [x for x in rows if x["apr"] > 0]
        positives = [x for x in positives_all if not x["is_default"]]
        if not positives_all:
            reason = "各所费率均不为正：做空永续要付钱"
        elif not positives:
            reason = "正费率全是交易所默认基准费率（几乎不变），不是真实的多空供需"
        else:
            with_spot, spot_unknown = [], []
            for x in sorted(positives, key=lambda r: r["apr"], reverse=True):
                spot_set = spot_by_ex.get(x["exchange"])
                if not spot_set:
                    spot_unknown.append(x)
                elif base in spot_set:
                    with_spot.append(x)
            if with_spot:
                carry = with_spot[0]
            elif spot_unknown and not any(base in (spot_by_ex.get(x["exchange"]) or set()) for x in rows):
                reason = "现货信息未知（该所没有返回现货市场），不做判断"
            else:
                reason = "这个币在该所没有 USDT 现货：买不到现货，做不了期现"

        # 费率只出现在一家、其余所里没有这个合约：可信度低，标出来
        single_venue = len(rows) == 1
        # 一家很高、其余恒为 0：多半是该所自己的特殊合约，标出来
        zero_others = (len(rows) >= 2 and sum(1 for x in rows if abs(x["rate"]) < 1e-12) >= len(rows) - 1
                       and abs(best["apr"]) > 0.5)

        board.append({
            "base": base,
            "venues": {x["exchange"]: {
                "apr": x["apr"], "rate": x["rate"], "interval_h": x["interval_h"],
                "interval_known": x["interval_known"], "is_default": x["is_default"],
                "age_sec": x.get("age_sec", 0), "next_ts": x["next_ts"]} for x in rows},
            "n_venues": len(rows),
            "best_ex": best["exchange"], "best_apr": best["apr"],
            "worst_ex": worst["exchange"], "worst_apr": worst["apr"],
            "spread_apr": spread_apr,
            "carry_ex": carry["exchange"] if carry else None,
            "carry_apr": carry["apr"] if carry else None,
            "carry_age_sec": carry.get("age_sec", 0) if carry else None,
            "net_apr": net_apr(carry["apr"], ex_id=carry["exchange"]) if carry else None,
            "breakeven_days": breakeven_days(carry["apr"], ex_id=carry["exchange"]) if carry else None,
            "carry_reason": reason,
            "default_only": bool(positives_all) and not positives,
            "single_venue": single_venue,
            "zero_others": zero_others,
            "any_unknown_interval": any(not x["interval_known"] for x in rows),
        })
    return board


# ---------------- 取数（ccxt 异步，整批请求）----------------

def _make_async(ex_id):
    params = {"enableRateLimit": True, "timeout": TIMEOUT_SEC * 1000,
              "options": {"defaultType": "swap"}}
    proxy = get("HTTPS_PROXY")
    if proxy:
        params["httpsProxy"] = proxy
    return getattr(ccxta, ex_id)(params)


async def _fetch_rates_once(ex_id, ex, symbols):
    """向交易所发一次整批请求，返回原始 rates 字典。"""
    # OKX 的 fetch_funding_rates 需要传 symbols 列表，且每次有上限，所以分批
    if ex_id == "okx":
        rates = {}
        for i in range(0, len(symbols), 100):
            part = await ex.fetch_funding_rates(symbols[i:i + 100])
            rates.update(part)
        return rates
    rates = await ex.fetch_funding_rates()
    if ex_id == "bitget":
        # bitget 的批量接口默认不带结算周期（4h / 8h 混在一起）。ccxt 的 fetch_funding_intervals
        # 走另一个底层接口（CurrentFundRate），返回里有 fundingRateInterval，这里补进去。
        # 取不到就保持原样（按 8h 估算并标 ⚠），不影响整体。
        try:
            ivs = await ex.fetch_funding_intervals()
            for sym, iv in ivs.items():
                h = iv.get("interval")
                if h and sym in rates and not rates[sym].get("interval"):
                    rates[sym]["interval"] = h
        except Exception as e:  # noqa: BLE001
            print(f"[资金费率] bitget 批量取结算周期失败，沿用 8h 估算：{type(e).__name__}: {str(e)[:60]}")
    return rates


async def _fetch_exchange(ex_id, ex, symbols):
    """一家交易所：整批取全部费率，失败自动重试；仍失败只影响这一家。
    返回 (ex_id, rows或异常, 耗时秒, 实际尝试次数)。"""
    t0 = time.perf_counter()
    wait = FETCH_RETRY_WAIT
    last_err = None
    for attempt in range(1, FETCH_TRIES + 1):
        try:
            rates = await _fetch_rates_once(ex_id, ex, symbols)
            rows = []
            for sym, r in rates.items():
                n = normalize_one(ex_id, sym, r)
                if n and is_crypto_perp_symbol(sym):
                    rows.append(n)
            if not rows:
                raise RuntimeError("返回了 0 条费率")
            return ex_id, rows, time.perf_counter() - t0, attempt
        except Exception as e:  # noqa: BLE001
            last_err = e
            msg = str(e)
            # 地区封锁（403 / 451）重试没用，直接放弃
            if "403" in msg or "451" in msg:
                break
            if attempt < FETCH_TRIES:
                await asyncio.sleep(wait)
                wait *= 2
    return ex_id, last_err, time.perf_counter() - t0, FETCH_TRIES


def is_crypto_perp_symbol(sym):
    return sym.endswith("/USDT:USDT")


async def init_one_exchange(ex_id):
    """初始化一家：load_markets 要下载整个市场列表，比普通请求慢得多，所以超时更长、会重试。

    成功返回 (ex, perp_symbols, spot_bases)；最终失败返回 None（并关闭连接）。

    spot_bases = 这家交易所里有 USDT 现货交易对的币种集合（用来判断"能不能买到现货做期现"）。
    如果 load_markets 里没有任何现货（spot_bases 为空），说明这家交易所当前拿不到现货信息，
    它的行会被标成"现货未知"，而不是当作"有现货"。
    """
    wait = 2.0
    last = None
    for attempt in range(1, INIT_TRIES + 1):
        ex = _make_async(ex_id)
        try:
            await asyncio.wait_for(ex.load_markets(), timeout=INIT_TIMEOUT_SEC)
            perps = [s for s, m in ex.markets.items() if is_crypto_usdt_perp(m)]
            spot_bases = {m["base"] for m in ex.markets.values()
                          if m.get("spot") and m.get("quote") == "USDT" and m.get("active", True)}
            print(f"[资金费率] {ex_id}: 永续 {len(perps)} 个，现货币种 {len(spot_bases)} 个"
                  + (f"（第 {attempt} 次尝试成功）" if attempt > 1 else "")
                  + ("  ⚠ 没有现货信息，期现判断会标为未知" if not spot_bases else ""))
            return ex, perps, spot_bases
        except Exception as e:  # noqa: BLE001
            last = e
            await ex.close()
            msg = str(e)
            print(f"[资金费率] {ex_id} 初始化第 {attempt}/{INIT_TRIES} 次失败：{type(e).__name__}: {msg[:70]}")
            if "403" in msg or "451" in msg:
                break                     # 地区封锁，重试没用
            if attempt < INIT_TRIES:
                await asyncio.sleep(wait)
                wait *= 2
    return None


async def init_funding_exchanges(ex_ids=None):
    """并发初始化。返回 (成功的 {ex_id: (ex, perps, spot)}, 失败的 ex_id 列表)。"""
    ids = list(ex_ids) if ex_ids is not None else list(FUNDING_EXCHANGES)
    res = await asyncio.gather(*[init_one_exchange(i) for i in ids])
    ok = {i: r for i, r in zip(ids, res) if r is not None}
    pending = [i for i, r in zip(ids, res) if r is None]
    return ok, pending


async def fetch_all(exs, cache=None):
    """各所并发取一轮。

    cache: 调用方持有的 {ex_id: {"rows": [...], "ts": 时间戳}}，每轮会被原地更新。
           某家这一轮取数失败时，若缓存里有不超过 STALE_MAX_SEC 的旧数据，就沿用，
           并把 per_ex[ex]["stale_sec"] 记为这份数据有多旧；每行的 "age_sec" 也同步带上。
    返回 (rows, per_ex, spot_by_ex)。
    """
    if cache is None:
        cache = {}
    now = time.time()
    results = await asyncio.gather(*[_fetch_exchange(i, ex, perps) for i, (ex, perps, _) in exs.items()])
    rows, per_ex = [], {}
    for ex_id, res, secs, tries in results:
        if isinstance(res, Exception):
            old = cache.get(ex_id)
            age = (now - old["ts"]) if old else None
            info = {"ok": False, "error": type(res).__name__, "secs": round(secs, 2), "tries": tries, "n": 0}
            if old and age is not None and age <= STALE_MAX_SEC:
                for r in old["rows"]:
                    rr = dict(r)
                    rr["age_sec"] = int(age)
                    rows.append(rr)
                info["stale_sec"] = int(age)
                info["n"] = len(old["rows"])
            per_ex[ex_id] = info
        else:
            for r in res:
                r["age_sec"] = 0
            cache[ex_id] = {"rows": [dict(r) for r in res], "ts": now}
            rows.extend(res)
            per_ex[ex_id] = {"ok": True, "secs": round(secs, 2), "tries": tries, "n": len(res), "stale_sec": 0}
    spot_by_ex = {i: spot for i, (_, _, spot) in exs.items()}
    return rows, per_ex, spot_by_ex

# ---------------- 历史资金费率（给 LP 加对冲页的回放用）----------------
HIST_CACHE_TTL = 6 * 3600


def fetch_funding_history_sync(ex_id, base, days=30):
    """同步取某交易所某币过去 days 天的资金费率历史，返回 [{'t': 毫秒时间戳, 'rate': 单次费率, 'interval_h': 周期小时}]。
    每家的周期不同（okx/gate/bitget 的 BTC、ETH 多为 8h，部分币 4h），按相邻两条的时间差推算，推不出来用 8h。
    失败返回 (None, 说明)。注意：这里用同步 ccxt，调用方放在线程里，不要放进事件循环。"""
    import time as _t
    import ccxt
    params = {"enableRateLimit": True, "timeout": 25000, "options": {"defaultType": "swap"}}
    proxy = get("HTTPS_PROXY")
    if proxy:
        params["httpsProxy"] = proxy
    ex = getattr(ccxt, ex_id)(params)
    sym = f"{base}/USDT:USDT"
    try:
        ex.load_markets()
        if sym not in ex.markets:
            return None, f"{ex_id} 没有 {sym}"
        since = int((_t.time() - days * 86400) * 1000)
        out, cursor = [], since
        for _ in range(8):                                     # 最多翻 8 页，防止死循环
            page = ex.fetch_funding_rate_history(sym, since=cursor, limit=100)
            if not page:
                break
            out.extend(page)
            last = page[-1]["timestamp"]
            if last is None or last <= cursor or len(page) < 5:
                break
            cursor = last + 1
        if not out:
            return None, f"{ex_id} {base} 返回空"
        seen, rows = set(), []
        for r in sorted(out, key=lambda x: x["timestamp"]):
            if r["timestamp"] in seen or r.get("fundingRate") is None:
                continue
            seen.add(r["timestamp"]); rows.append({"t": r["timestamp"], "rate": float(r["fundingRate"])})
        if len(rows) < 2:
            return None, f"{ex_id} {base} 只有 {len(rows)} 条"
        gaps = sorted((rows[i]["t"] - rows[i - 1]["t"]) / 3600000.0 for i in range(1, len(rows)))
        h = gaps[len(gaps) // 2]
        h = min((1, 2, 4, 8), key=lambda c: abs(c - h))        # 吸附到常见周期
        for r in rows:
            r["interval_h"] = h
        return rows, "ok"
    except Exception as e:  # noqa: BLE001
        return None, f"{ex_id} {base}: {type(e).__name__}: {str(e)[:120]}"
    finally:
        try:
            ex.close()
        except Exception:  # noqa: BLE001
            pass


def daily_funding_apr(rows, tz_offset_h=0):
    """把一串结算记录折成"按天"的做空年化收益：{ 'YYYY-MM-DD': 年化小数 }。
    当天收到的资金费 = 各次费率之和（正=空头收钱）；年化 = 当天合计 × 365。
    只有当天结算次数 ≥ 该币周期应有次数的一半才算数，避免半天数据被放大。"""
    from datetime import datetime, timezone, timedelta
    by = {}
    for r in rows:
        d = (datetime.fromtimestamp(r["t"] / 1000, tz=timezone.utc) + timedelta(hours=tz_offset_h)).strftime("%Y-%m-%d")
        by.setdefault(d, []).append(r)
    out = {}
    for d, rs in by.items():
        expected = 24.0 / rs[0]["interval_h"]
        if len(rs) >= max(1, expected / 2):
            out[d] = sum(x["rate"] for x in rs) * (expected / len(rs)) * 365.0
    return out

def fetch_daily_ohlcv_sync(ex_id, symbol, days=30):
    """同步取某交易所某交易对（现货如 'BTC/USDT'，永续如 'BTC/USDT:USDT'）的日线收盘价。
    返回 (days_list, 说明)，days_list = [{'t': 秒级时间戳（当天 UTC 0 点）, 'close': 收盘价, 'volume': 成交额}]，时间正序。"""
    import time as _t
    import ccxt
    params = {"enableRateLimit": True, "timeout": 25000}
    proxy = get("HTTPS_PROXY")
    if proxy:
        params["httpsProxy"] = proxy
    ex = getattr(ccxt, ex_id)(params)
    try:
        ex.load_markets()
        if symbol not in ex.markets:
            return None, f"{ex_id} 没有 {symbol}"
        since = int((_t.time() - (days + 2) * 86400) * 1000)
        raw = ex.fetch_ohlcv(symbol, "1d", since=since, limit=days + 5)
        if not raw:
            return None, f"{ex_id} {symbol} 日线返回空"
        out = [{"t": int(r[0] // 1000), "close": float(r[4]), "volume": float(r[5] or 0.0)} for r in raw if r[4]]
        # 最后一根是"今天"，还没收盘，丢掉，只用已收盘的日线
        if out and out[-1]["t"] >= int(_t.time()) // 86400 * 86400:
            out = out[:-1]
        return out[-days:], "ok"
    except Exception as e:  # noqa: BLE001
        return None, f"{ex_id} {symbol}: {type(e).__name__}: {str(e)[:120]}"
    finally:
        try:
            ex.close()
        except Exception:  # noqa: BLE001
            pass

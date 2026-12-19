"""币安 U 本位/USDC 本位永续的公开行情（只读，不需要 Key / 钱包）。

实测要点（2026-12-15，东哥本机 + v2rayN 日本节点，见 tmp/probe_binance.py、data/binance_full.json）：
  · 币安对美国 IP 返回 451（ARM 取不到）；日本节点能通，但线路慢（单次 ping 6~11 秒，不代表币安本身的延迟）。
  · premiumIndex（全市场，一个请求）：971 条，含 lastFundingRate、nextFundingTime（930 条有）、markPrice；**不含结算周期**。
  · fundingInfo（一个请求）：840 条，含 fundingIntervalHours（4 小时 464、8 小时 370、1 小时 6）。**约 131 个合约没有周期信息**
    （交割合约、其他计价币、个别币如 IP）——这些**不进榜**，标"周期未知"，**不能默认 8 小时**（一半多的合约是 4 小时）。
  · ticker/24hr（全市场，一个请求）：824 条，含 quoteVolume（24h 成交额，计价币）。
  · 同一个币可能同时有 USDT 和 USDC 两种合约（41 个币），**两者结算周期不保证相同**（HBAR、ADA、ZEC 是 8h 对 4h）。
  · 币安也有"默认基准费率"：每 8 小时 0.01% 或每 4 小时 0.005%，折成每小时都是 1.25e-5（年化 10.95%）。
  · 千倍币叫 1000PEPE / 1000SHIB / 1000BONK / 1000LUNC / 1000FLOKI（NEIRO 不带 1000），与 okx 的 PEPE 等对应。

设计（与 hl.py 同一个思路，**不增加 ccxt 的 load_markets**）：
  · 把币安 USDT 本位和 USDC 本位当作**两个"交易所"**：`binance`（USDT）、`binance_usdc`（USDC），这样 funding.build_board 不用改结构；
  · `binance_usdc` 设 no_spot=True（和 HL 一样不参与期现；币安现货主要是 USDT 交易对）；
  · 只取以 USDT / USDC 结尾、不含 "_" 的合约（交割合约 BTCUSDT_261225 丢掉）；
  · **没有 fundingInfo 周期的合约不进榜**。
"""
import json
import os
import time
import threading
import requests

from config import get, DATA_DIR

BASE = "https://fapi.binance.com"          # 合约（U 本位 / USDC 本位）
SPOT_BASE = "https://api.binance.com"       # 现货：**不是同一个域名**，合约域名下没有 /api/v3
EX_USDT = "binance"
EX_USDC = "binance_usdc"
BN_DEFAULT_HOURLY = 1.25e-5            # 每小时默认基准费率（8h 0.01% / 4h 0.005% 折算后相同）
BN_DEFAULT_TOL = 0.002
SNAP_TIMEOUT = 60                       # 日本节点上全市场请求最慢实测约 57 秒，所以放宽
INFO_TTL_S = 24 * 3600                  # fundingInfo（结算周期）一天取一次就够
TICKER_TTL_S = 10 * 60                  # 成交额 10 分钟一次

_LOCK = threading.Lock()                # 串行取，不要并发打公开接口
_INFO = {"at": 0.0, "map": {}}          # symbol -> intervalHours
_SPOT = {"at": 0.0, "bases": set()}     # 币安现货里有 USDT 交易对的基础币名（一天取一次）
_TICKER = {"at": 0.0, "map": {}}        # symbol -> quoteVolume(计价币，约等于美元)


# 离线模式（调试用）：BN_OFFLINE=1 时**不联网**，只读 data/binance_raw_*.json（上一次联网取到的原始响应）。
# 每次联网成功都会把原始响应落盘，所以：联网跑一次，之后调试、改代码、重启都不必再碰币安，也不必开日本节点。
OFFLINE = os.getenv("BN_OFFLINE", "0") == "1"


def _raw_path(name):
    return DATA_DIR / f"binance_raw_{name}.json"


# ---- 远端模式：读东京 VPS 采集器拉回本机的文件（默认关闭，BN_SOURCE=vps 时启用）----
# 直连（默认）：本机直接请求币安，需要日本节点。
# vps：本机只读 data/vps_binance/ 下的文件（由拉取程序从东京 VPS 同步过来），不需要日本节点。
# 注意：VPS 的文件是压缩格式（premium 字段 s/r/n/m，vol 为 symbol->成交额），这里转换回直连时的原始结构，
# 让下游 parse_snapshot / fetch_snapshot 不用改。转换逻辑只在 VPS 文件存在时才会执行。
SOURCE = os.getenv("BN_SOURCE", "direct").strip().lower()
VPS_DIR = DATA_DIR / "vps_binance"


def _vps_premium_to_raw(vps_obj):
    """VPS premium.json -> 与 /fapi/v1/premiumIndex 同结构的列表（只保留下游用到的字段）。"""
    out = []
    for x in (vps_obj or {}).get("premium") or []:
        out.append({"symbol": x.get("s"), "lastFundingRate": x.get("r"),
                    "nextFundingTime": x.get("n"), "markPrice": x.get("m")})
    return out


def _vps_daily_to_info(vps_obj):
    """VPS daily.json -> 与 /fapi/v1/fundingInfo 同结构的列表。"""
    fi = (vps_obj or {}).get("fundingInfo") or {}
    return [{"symbol": k, "fundingIntervalHours": v} for k, v in fi.items()]


VPS_MAX_AGE_S = 30 * 60            # premium 每 5 分钟写一次；超过 30 分钟视为过期，宁可报错也不把旧数据当实时用
VPS_DAILY_MAX_AGE_S = 26 * 3600    # daily（结算周期）每天 04:10 才写一次，不能按 30 分钟判过期；超过约一天视为过期
VPS_HIST_MAX_AGE_S = 30 * 3600     # hist（30 天历史费率）每天 04:40 写一次；超过 30 小时视为采集停了
_VPS_HIST_CACHE = {"key": None, "obj": None}   # (mtime,size) -> hist.json 解析结果（4~6MB，按文件变化重载一次）


def _vps_read(name, max_age_s=VPS_MAX_AGE_S):
    """读 VPS 同步过来的文件。检查采集器写入的 at（Unix 秒）：超过 max_age_s 直接报错。"""
    import json as _json
    import time as _time
    p = VPS_DIR / f"{name}.json"
    if not p.exists():
        raise RuntimeError(f"远端模式但没有 {p.name}：请先从东京 VPS 同步")
    obj = _json.loads(p.read_text(encoding="utf-8"))
    at = obj.get("at")
    if not isinstance(at, (int, float)):
        raise RuntimeError(f"{p.name} 缺少时间戳 at，无法判断新鲜度，拒绝使用")
    age = _time.time() - float(at)
    if age > max_age_s:
        raise RuntimeError(f"{p.name} 已过期 {age/60:.0f} 分钟（上限 {max_age_s//60} 分钟），VPS 采集可能停了")
    return obj


def _vps_hist_obj():
    """读 VPS hist.json（30 天历史费率）。文件只在更新后重载（按 mtime/size），并检查 at 新鲜度。"""
    p = VPS_DIR / "hist.json"
    if not p.exists():
        raise RuntimeError(f"远端模式但没有 {p.name}：请先从东京 VPS 同步")
    st = p.stat()
    key = (st.st_mtime_ns, st.st_size)
    if _VPS_HIST_CACHE.get("key") != key:
        obj = json.loads(p.read_text(encoding="utf-8"))
        at = obj.get("at")
        if not isinstance(at, (int, float)):
            raise RuntimeError(f"{p.name} 缺少时间戳 at，无法判断新鲜度，拒绝使用")
        _VPS_HIST_CACHE.update({"key": key, "obj": obj})
    obj = _VPS_HIST_CACHE["obj"]
    age = time.time() - float(obj.get("at"))
    if age > VPS_HIST_MAX_AGE_S:
        raise RuntimeError(f"{p.name} 已过期 {age/3600:.1f} 小时（上限 {VPS_HIST_MAX_AGE_S//3600} 小时），VPS 历史采集可能停了")
    return obj


def _get_cached(path, name, timeout=SNAP_TIMEOUT, base=None):
    """联网取（成功就落盘原始响应）；离线模式读落盘文件，没有就报错。远端模式读 VPS 同步的文件。"""
    if SOURCE == "vps":
        if name == "premiumIndex":
            return _vps_premium_to_raw(_vps_read("premium"))
        if name == "fundingInfo":
            return _vps_daily_to_info(_vps_read("daily", max_age_s=VPS_DAILY_MAX_AGE_S))
        if name == "ticker24h":
            # ticker 的成交额在 VPS premium.json 的 vol 字段里（symbol -> quoteVolume）
            vol = (_vps_read("premium") or {}).get("vol") or {}
            return [{"symbol": k, "quoteVolume": v} for k, v in vol.items()]
        if name.startswith("hist_"):
            sym = name[len("hist_"):]
            rows = (_vps_hist_obj().get("rows") or {}).get(sym)
            if rows is None:
                raise RuntimeError(f"远端 hist.json 里没有 {sym} 的历史费率")
            # 转成直连 fundingRate 响应的结构，复用下面的解析
            return [{"fundingTime": r[0], "fundingRate": r[1]} for r in rows
                    if isinstance(r, (list, tuple)) and len(r) >= 2]
        # 现货列表走 daily.json 的 spot_bases（_refresh_spot 里读）；其余一律明确报错不偷偷回退直连
        raise RuntimeError(f"远端模式不提供 {name}，不会偷偷回退到直连")
    if OFFLINE:
        p = _raw_path(name)
        if not p.exists():
            raise RuntimeError(f"离线模式但没有 {p.name}：先联网跑一次")
        return json.loads(p.read_text(encoding="utf-8"))
    d = _get(path, timeout=timeout, base=base)
    try:
        _raw_path(name).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return d


def _get(path, timeout=SNAP_TIMEOUT, base=None):
    proxy = get("HTTPS_PROXY")
    proxies = {"https": proxy, "http": proxy} if proxy else None
    r = requests.get((base or BASE) + path, proxies=proxies, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return r.json()


def is_default(rate):
    return abs(rate - BN_DEFAULT_HOURLY * 1.0) <= BN_DEFAULT_HOURLY * BN_DEFAULT_TOL


def split_symbol(sym):
    """'BTCUSDT' -> ('BTC','USDT')；'BTCUSDC' -> ('BTC','USDC')；交割合约（含 '_'）、其他计价币返回 (None, None)。"""
    if "_" in sym:
        return None, None
    for q in ("USDT", "USDC"):
        if sym.endswith(q) and len(sym) > len(q):
            return sym[:-len(q)], q
    return None, None


def to_base(bn_base, same_ex_bases=None):
    """币安币名 → 榜单里的统一币名：**去掉 1000 前缀**（1000PEPE→PEPE，与 okx 的 PEPE、HL 的 kPEPE 对上）。
    不依赖别的交易所叫什么（gate、bitget 已下线，对照集会随数据源变动）。
    防错：如果**币安自己**已经有一个叫 X 的合约，而 1000X 是另一个独立的币（币安里 1000SATS 与 SATS 并存的情形），
    则 1000X 保留原名，避免把两个不同的币并成一个。same_ex_bases = 币安全部基础币名集合，调用方传入。"""
    if bn_base.startswith("1000") and len(bn_base) > 4:
        stripped = bn_base[4:]
        if same_ex_bases and stripped in same_ex_bases:
            return bn_base                           # 币安自己已有 X，1000X 是另一个币，保留
        return stripped
    return bn_base


def parse_snapshot(premium, info_map, vol_map, other_bases=None, now_ms=None):   # other_bases 保留参数以兼容调用，不再使用
    """纯函数：把 premiumIndex 的原始列表 + 周期表 + 成交额表整理成与 funding.normalize_one 同构的行。
    返回 (rows, stats)；stats 记录丢掉了多少、为什么，方便页面/日志解释。"""
    now_ms = now_ms or int(time.time() * 1000)
    own_bases = {split_symbol(x.get("symbol", ""))[0] for x in premium}      # 币安自己有哪些基础币名
    own_bases.discard(None)
    rows = []
    stats = {"total": len(premium), "skipped_other_quote": 0, "skipped_no_interval": 0, "skipped_bad_rate": 0, "kept": 0,
             "kept_usdt": 0, "kept_usdc": 0, "no_nextfunding": 0}
    seen = {}
    for x in premium:
        sym = x.get("symbol", "")
        base, quote = split_symbol(sym)
        if not base:
            stats["skipped_other_quote"] += 1
            continue
        try:
            rate = float(x["lastFundingRate"])
        except (KeyError, TypeError, ValueError):
            stats["skipped_bad_rate"] += 1
            continue
        h = info_map.get(sym)
        if not h:                                   # 没有结算周期：不进榜（不能默认 8 小时）
            stats["skipped_no_interval"] += 1
            continue
        h = float(h)
        ex = EX_USDT if quote == "USDT" else EX_USDC
        b = to_base(base, own_bases)
        nxt = x.get("nextFundingTime")
        if not nxt:
            stats["no_nextfunding"] += 1
        try:
            mark = float(x.get("markPrice") or 0.0)
        except ValueError:
            mark = 0.0
        row = {
            "exchange": ex, "symbol": f"{b}/{quote}:{quote}", "base": b, "bn_symbol": sym,
            "rate": rate, "interval_h": h, "interval_known": True,
            "apr": rate * (24.0 / h) * 365.0,
            "is_default": abs(rate / h - BN_DEFAULT_HOURLY) <= BN_DEFAULT_HOURLY * BN_DEFAULT_TOL,
            "next_ts": int(nxt) if nxt else None, "mark": mark,
            "vlm_usd": vol_map.get(sym), "oi_usd": None,
            "no_spot": (ex == EX_USDC), "age_sec": 0,
        }
        key = (ex, b)
        prev = seen.get(key)
        # 同一交易所映射到同名币（如 PEPE 与 1000PEPE 同时存在）：留成交额大的
        if prev is None or (row["vlm_usd"] or 0) > (prev["vlm_usd"] or 0):
            seen[key] = row
    rows = list(seen.values())
    stats["kept"] = len(rows)
    stats["kept_usdt"] = sum(1 for r in rows if r["exchange"] == EX_USDT)
    stats["kept_usdc"] = sum(1 for r in rows if r["exchange"] == EX_USDC)
    return rows, stats


def _refresh_info():
    d = _get_cached("/fapi/v1/fundingInfo", "fundingInfo")
    m = {}
    for x in d:
        try:
            m[x["symbol"]] = float(x["fundingIntervalHours"])
        except (KeyError, TypeError, ValueError):
            pass
    if not m:
        raise RuntimeError("fundingInfo 返回 0 条")
    _INFO.update({"at": time.time(), "map": m})


def parse_spot_bases(exchange_info):
    """纯函数：从现货 exchangeInfo 里挑出"有 USDT 交易对且正在交易"的基础币名，规范化（去 1000 前缀）后返回集合。
    现货里的千倍币也叫 1000SATS 之类，与合约同一规则；**不推断**：现货里没有的币就是没有。"""
    out = set()
    syms = (exchange_info or {}).get("symbols") or []
    own = {s.get("baseAsset") for s in syms if s.get("quoteAsset") == "USDT"}
    for s in syms:
        if s.get("quoteAsset") != "USDT" or s.get("status") != "TRADING":
            continue
        b = s.get("baseAsset")
        if b:
            out.add(to_base(b, own))
    return out


def _refresh_spot():
    if SOURCE == "vps":
        daily = _vps_read("daily", max_age_s=VPS_DAILY_MAX_AGE_S)
        bases = daily.get("spot_bases")
        if not isinstance(bases, list) or not bases:
            raise RuntimeError("远端模式但 VPS daily.json 没有 spot_bases（采集器需升级到含现货列表的版本）")
        _SPOT.update({"at": time.time(), "bases": set(bases), "err": None})
        return
    d = _get_cached("/api/v3/exchangeInfo", "spot_exchangeInfo", timeout=90, base=SPOT_BASE)
    bases = parse_spot_bases(d)
    if not bases:
        raise RuntimeError("现货 exchangeInfo 解析后 0 个币")
    _SPOT.update({"at": time.time(), "bases": bases, "err": None})


def spot_bases():
    """币安现货（USDT 交易对）的基础币名集合；取不到返回空集合（调用方应把空集合当"现货信息未知"，不要当"没有现货"）。"""
    return set(_SPOT["bases"])


def _refresh_ticker():
    d = _get_cached("/fapi/v1/ticker/24hr", "ticker24h")
    m = {}
    for x in d:
        try:
            m[x["symbol"]] = float(x["quoteVolume"])
        except (KeyError, TypeError, ValueError):
            pass
    if not m:
        raise RuntimeError("ticker/24hr 返回 0 条")
    _TICKER.update({"at": time.time(), "map": m})


def fetch_snapshot(other_bases=None):
    """取币安全市场的当前费率快照。返回 (rows, 说明)；失败 (None, 说明)。
    周期（fundingInfo）一天取一次、成交额 10 分钟一次，**取不到时沿用旧值**（周期很少变，旧值比没有好；成交额旧值会标在说明里）。
    费率（premiumIndex）每次都取，取不到就整体失败。**没有周期的合约不进榜。**"""
    with _LOCK:
        notes = []
        now = time.time()
        if now - _INFO["at"] > INFO_TTL_S or not _INFO["map"]:
            try:
                _refresh_info()
            except Exception as e:  # noqa: BLE001
                if not _INFO["map"]:
                    return None, f"币安 fundingInfo 取不到且没有旧值：{type(e).__name__}: {str(e)[:100]}"
                notes.append(f"fundingInfo 刷新失败，沿用 {int((now - _INFO['at']) / 3600)} 小时前的周期")
        if now - _SPOT["at"] > INFO_TTL_S or not _SPOT["bases"]:
            try:
                _refresh_spot()
            except Exception as e:  # noqa: BLE001
                _SPOT["err"] = f"{type(e).__name__}: {str(e)[:200]}"
                notes.append(f"币安现货列表取不到（{_SPOT['err'][:90]}），期现按'现货信息未知'处理" if not _SPOT["bases"]
                             else "现货列表刷新失败，沿用旧值")
        if now - _TICKER["at"] > TICKER_TTL_S or not _TICKER["map"]:
            try:
                _refresh_ticker()
            except Exception as e:  # noqa: BLE001
                notes.append(f"成交额刷新失败（{type(e).__name__}），" + ("沿用旧值" if _TICKER["map"] else "本轮无成交额"))
        try:
            premium = _get_cached("/fapi/v1/premiumIndex", "premiumIndex")
        except Exception as e:  # noqa: BLE001
            return None, f"币安 premiumIndex: {type(e).__name__}: {str(e)[:100]}"
    rows, st = parse_snapshot(premium, _INFO["map"], _TICKER["map"], other_bases)
    if not rows:
        return None, "币安快照解析后 0 条"
    msg = (f"ok（{st['kept']} 个合约：USDT {st['kept_usdt']}、USDC {st['kept_usdc']}；"
           f"丢弃 其他计价/交割 {st['skipped_other_quote']}、无周期 {st['skipped_no_interval']}）")
    if notes:
        msg += "；" + "；".join(notes)
    return rows, msg


# ---------------- 历史资金费率（"这个费率稳不稳"）----------------
# GET /fapi/v1/fundingRate?symbol=BTCUSDT&startTime=&limit=1000 ：公开、不要 Key；每条有 fundingTime(毫秒)、fundingRate（单次费率）。
# 一个币 30 天最多约 90~180 条（8h/4h 周期），一页够。只对榜单里"可做/小心"的少数币取，不是全市场。
HIST_TTL_S = 6 * 3600                   # 历史六小时一取：已结算的费率不会改，没必要频繁打
_HIST = {}                              # symbol -> {"at": ts, "rows": [{"t":ms,"rate":x}]}


def fetch_funding_history(symbol, days=30, now_ms=None):
    """返回 ([{'t': 毫秒, 'rate': 单次费率}], 说明)；失败 (None, 说明)。symbol 是币安合约名，如 'BTCUSDT'。
    有 6 小时内的缓存就直接用；离线模式读 binance_raw_hist_<symbol>.json。"""
    now = time.time()
    c = _HIST.get(symbol)
    if c and now - c["at"] < HIST_TTL_S:
        return c["rows"], f"缓存（{int((now - c['at']) / 60)} 分钟前）"
    now_ms = now_ms or int(now * 1000)
    start = now_ms - int(days * 86400 * 1000)
    try:
        d = _get_cached(f"/fapi/v1/fundingRate?symbol={symbol}&startTime={start}&limit=1000", f"hist_{symbol}", timeout=30)
    except Exception as e:  # noqa: BLE001
        if c:
            return c["rows"], f"取失败（{type(e).__name__}），沿用 {int((now - c['at']) / 3600)} 小时前的"
        return None, f"币安 {symbol} 历史: {type(e).__name__}: {str(e)[:100]}"
    rows = []
    for x in d:
        try:
            rows.append({"t": int(x["fundingTime"]), "rate": float(x["fundingRate"])})
        except (KeyError, TypeError, ValueError):
            pass
    rows.sort(key=lambda r: r["t"])
    if SOURCE == "vps":
        cutoff = now_ms - int(days * 86400 * 1000)     # VPS 文件是采集时刻往前 30 天，读的时候按当前时间再裁一次，与直连口径一致
        rows = [r for r in rows if r["t"] >= cutoff]
    if len(rows) < 6:
        return None, f"币安 {symbol} 只有 {len(rows)} 条历史"
    _HIST[symbol] = {"at": now, "rows": rows}
    return rows, f"ok（{len(rows)} 条，覆盖 {(rows[-1]['t'] - rows[0]['t']) / 86400000:.1f} 天）"


def stability(rows, interval_h, now_apr):
    """纯函数：把历史费率整理成"稳不稳"的几个数。
    rows: fetch_funding_history 的返回；interval_h: 这个合约当前的结算周期；now_apr: 此刻年化（小数，0.07=7%）。
    年化口径与榜单一致：单次费率 × (24/周期) × 365。历史里周期可能变过（币安会调），所以这里用**相邻两次结算的实际间隔**折算，不假设不变。
    返回 {n, days, avg_apr, med_apr, pos_share, min_apr, max_apr, last3_avg_apr, vs_now}；数据不足返回 None。"""
    if not rows or len(rows) < 6:
        return None
    pts = []
    for i in range(1, len(rows)):
        gap_h = (rows[i]["t"] - rows[i - 1]["t"]) / 3.6e6
        if gap_h <= 0 or gap_h > 24:
            continue
        pts.append(rows[i]["rate"] * (24.0 / gap_h) * 365.0)
    if len(pts) < 5:
        return None
    s = sorted(pts)
    med = s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2
    avg = sum(pts) / len(pts)
    last3 = pts[-3:]
    days = (rows[-1]["t"] - rows[0]["t"]) / 86400000
    return {
        "n": len(pts), "days": round(days, 1),
        "avg_apr": avg, "med_apr": med,
        "pos_share": sum(1 for x in pts if x > 0) / len(pts),
        "min_apr": min(pts), "max_apr": max(pts),
        "last3_avg_apr": sum(last3) / len(last3),
        "vs_now": (now_apr - med) if now_apr is not None else None,
    }

"""LP（流动性池）收益真相：毛手续费年化 → 扣无常损失 → 扣永续对冲成本。

数据来源（探测于 2026-12-03，都是免费、免 Key）:
  GeckoTerminal  https://api.geckoterminal.com/api/v2     池子列表、费率档位、成交额、池子规模、池龄、日线 OHLCV
  DeFiLlama      https://yields.llama.fi/pools            （官方称已弃用，实测仍可用，仅作补充，随时可能失效）

核心口径 —— 每一步都是"估算"，页面必须写明:
  1) 毛手续费年化 = 窗口内成交额 × 费率 ÷ 池子规模 × (365天 ÷ 窗口天数)
     说明：用的是整个池子的 TVL（reserve_in_usd）。集中流动性（V3/V4）里，只有价格区间内的资金才赚钱，
     所以"选了区间"的真实年化会比这个数更高，也更不稳定。dfarm 的数字比这个高，很可能就是按区间算的，
     我们这里没有区间内资金的数据，先不假装有。
  2) 无常损失（全区间 V2 公式）  IL(r) = 2·√r/(1+r) − 1，r = 期末价格 / 期初价格（两种币的相对价格）
     年化估算：用日线对数收益的波动率 σ_day，按  E[IL] ≈ −σ²·T/8  近似（T 以年计、σ 为年化波动率）。
     这是"小波动近似"，对稳定币对≈0，对高波动币对低估尾部风险。V3 集中区间的无常损失比全区间更大，这里不做放大。
  3) 对冲成本：池里每一种非稳定币各用永续做空等价值对冲。
     做空永续的收益 = + 资金费率年化（正费率空头收钱，负费率空头付钱），所以
        对冲成本年化 = −(资金费率年化) × 非稳定币占池子价值的比例 (≈50%)
     费率为正时这一项是"收益"，页面把它算进净收益里，用正负号显示。
     开平仓手续费不在这里（按持有天数摊销的部分由页面参数控制）。
  4) 净年化 = 毛手续费年化 − 无常损失年化估算 + 对冲收支年化

只做"收益真相"的估算，不构成建议。
"""
import json
import math
import time
from datetime import datetime, timezone

import requests

from config import get

GT_BASE = "https://api.geckoterminal.com/api/v2"
LLAMA_POOLS = "https://yields.llama.fi/pools"

# GeckoTerminal 免费版共享限流（官方口径约每分钟几十次），请求之间留间隔，宁可慢
GT_MIN_GAP_SEC = 4.0
# 网络 -> GeckoTerminal 的 network id
NETWORKS = {"eth": "Ethereum", "base": "Base"}
STABLES = {"USDT", "USDC", "DAI", "USDE", "FDUSD", "USDS", "PYUSD", "TUSD", "USDD", "USD1", "LUSD", "FRAX", "GHO", "CRVUSD", "USDT0"}
# 链上包装币 -> 交易所永续对应的基础币（用于查资金费率）
WRAP = {"WETH": "ETH", "WBTC": "BTC", "CBBTC": "BTC", "WBNB": "BNB", "WSOL": "SOL", "STETH": "ETH", "WSTETH": "ETH", "CBETH": "ETH"}

_last_call = [0.0]


def _proxies():
    p = get("HTTPS_PROXY")
    return {"http": p, "https": p} if p else None


def _get_json(url, params=None, tries=2, timeout=15):
    """带限速、重试的 GET。429（限流）会等久一点再试；返回 (json 或 None, 说明)。"""
    wait = 2.0
    last = "未知错误"
    for i in range(1, tries + 1):
        gap = GT_MIN_GAP_SEC - (time.time() - _last_call[0])
        if gap > 0 and "geckoterminal" in url:
            time.sleep(gap)
        _last_call[0] = time.time()
        try:
            r = requests.get(url, params=params, proxies=_proxies(), timeout=timeout,
                             headers={"accept": "application/json", "user-agent": "crypto-arb-learning/0.1"})
            if r.status_code == 200:
                return r.json(), "ok"
            last = f"HTTP {r.status_code}"
            if r.status_code in (403, 404):      # 地区限制/不存在，重试没用
                return None, last
            if r.status_code == 429:
                wait = max(wait, 8.0 * i)
        except requests.RequestException as e:
            last = f"{type(e).__name__}: {str(e)[:80]}"
        if i < tries:
            time.sleep(wait)
            wait *= 2
    return None, last


def _f(x, default=None):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 纯计算（可单独验算）
WINDOW_DAYS = {"h1": 1 / 24, "h6": 6 / 24, "h24": 1.0}


def fee_apr(volume_usd, fee_pct, tvl_usd, window_days):
    """窗口内手续费折成年化（小数）。fee_pct 用百分数，如 0.3 表示 0.3%。"""
    if not tvl_usd or tvl_usd <= 0 or volume_usd is None or window_days <= 0:
        return None
    return volume_usd * (fee_pct / 100.0) / tvl_usd * (365.0 / window_days)


def daily_log_returns(closes):
    out = []
    for a, b in zip(closes[:-1], closes[1:]):
        if a and b and a > 0 and b > 0:
            out.append(math.log(b / a))
    return out


def annual_vol(closes):
    """日线收盘价 -> 年化波动率（小数）。样本不足 5 个点返回 None。"""
    r = daily_log_returns(closes)
    if len(r) < 5:
        return None
    m = sum(r) / len(r)
    var = sum((x - m) ** 2 for x in r) / (len(r) - 1)
    return math.sqrt(var) * math.sqrt(365.0)


def il_exact(price_ratio):
    """V2 全区间无常损失（小数，≤0）。price_ratio = 期末价/期初价。"""
    r = price_ratio
    return 2 * math.sqrt(r) / (1 + r) - 1


def il_apr_estimate(sigma_annual, both_volatile=False):
    """无常损失年化估算（小数，以"损失"为正数返回）。
    小波动近似：E[IL] ≈ σ²·T/8，T=1 年。对"一边稳定币"的池，σ 取波动币的年化波动；
    两边都是波动币时，用的应是"相对价格"的波动，这里调用方负责传入相对价格的 σ。"""
    if sigma_annual is None:
        return None
    return (sigma_annual ** 2) / 8.0


def hedge_apr(funding_apr, volatile_share=0.5):
    """永续做空对冲的年化收支（小数，正=收益）。funding_apr 为"做空永续的年化收益"，
    费率为正时空头收钱。volatile_share=池子里需要对冲的资产占比（单边稳定币池≈0.5）。"""
    if funding_apr is None:
        return None
    return funding_apr * volatile_share


def split_pair(pool_name):
    """'USDC / WETH 0.01%' -> ('USDC','WETH')。名字形式不规则时返回 (None,None)。"""
    try:
        head = pool_name.rsplit(" ", 1)[0] if pool_name.strip().endswith("%") else pool_name
        a, b = [x.strip().upper() for x in head.split("/")[:2]]
        return a, b
    except Exception:  # noqa: BLE001
        return None, None


def hedge_base(sym):
    """池里某个币 -> 交易所永续的基础币；稳定币返回 None（不需要对冲）。"""
    s = (sym or "").upper()
    if s in STABLES:
        return None
    return WRAP.get(s, s)


STANDARD_FEES = (0.01, 0.05, 0.3, 1.0)      # Uniswap V3 标准费率档（%）；V4 可以是任意动态值
FUNDING_ABS_MAX = 2.0                      # |资金费率年化| > 200% 视为异常：这种币的永续对冲不可行
GROSS_SUSPICIOUS = 3.0                     # 毛年化 > 300% 不可持续
RANGE_FOR_TABLE = 0.25                     # 表格里"窄区间口径"用 ±25%


def is_tokenized_stock(sym):
    """Base 上的代币化股票/ETF：xxxc（如 NVDAc）、xxxon（如 SPCXon）。成交多为与美股盘价的套利，不是自然手续费。"""
    s = (sym or "").strip()
    return (len(s) >= 4 and s.endswith("c") and s[:-1].isupper()) or (len(s) >= 5 and s.lower().endswith("on") and s[:-2].isupper())


def pair_syms_raw(pool_name):
    """保持原大小写拆出两个币符号（truth_row 用来识别 NVDAc / SPCXon 这类）。"""
    try:
        head = pool_name.rsplit(" ", 1)[0] if pool_name.strip().endswith("%") else pool_name
        a, b = [x.strip() for x in head.split("/")[:2]]
        return a, b
    except Exception:  # noqa: BLE001
        return None, None


def truth_row(p, funding_apr_by_base):
    """把一个池子的原始数据加工成一行'收益真相'。p 为 fetch 阶段产出的 dict。
    除了数字，还给出 flags（能不能信）：dynamic_fee / tokenized_stock / small_pool / funding_abnormal / suspicious。"""
    a, b = split_pair(p["name"])
    ra, rb = pair_syms_raw(p["name"])
    base_a, base_b = hedge_base(a), hedge_base(b)
    vol_assets = [x for x in (base_a, base_b) if x]
    gross = p.get("gross_apr")
    sigma = p.get("sigma")
    il = il_apr_estimate(sigma)

    flags = []
    fee = p.get("fee_pct")
    dex = (p.get("dex") or "")
    if fee is not None and ("v4" in dex or not any(abs(fee - x) < 1e-9 for x in STANDARD_FEES)) and not any(abs(fee - x) < 1e-9 for x in STANDARD_FEES):
        flags.append("dynamic_fee")
    if is_tokenized_stock(ra) or is_tokenized_stock(rb):
        flags.append("tokenized_stock")
    if (p.get("tvl") or 0) < 1e6:
        flags.append("small_pool")
    if gross is not None and gross > GROSS_SUSPICIOUS:
        flags.append("suspicious")

    # 对冲：池里每个"波动币"各占 50% 价值，分别用该币的永续对冲
    hedge, hedge_note, hedgeable = None, "", False
    if not vol_assets:
        hedge, hedge_note, hedgeable = 0.0, "稳定币对，无需对冲", True
    else:
        parts, missing, abnormal = [], [], []
        for x in vol_assets:
            fa = funding_apr_by_base.get(x)
            if fa is None:
                missing.append(x)
            elif abs(fa) > FUNDING_ABS_MAX:
                abnormal.append(f"{x}({fa*100:.0f}%)")
            else:
                parts.append(hedge_apr(fa, 0.5))
        if missing:
            hedge_note = "无永续数据: " + ",".join(missing)
        elif abnormal:
            hedge_note = "资金费率异常，不可对冲: " + ",".join(abnormal)
            flags.append("funding_abnormal")
        else:
            hedge, hedgeable = sum(parts), True
            hedge_note = "对冲 " + "+".join(vol_assets)

    # 信不过的毛年化，下游净年化一律不给
    # 动态费率只是提示（V4 池的费率本来就是动态的，毛年化量级通常仍可参考）；
    # 毛年化 >300%、代币化股票才视为不可信，净年化一律不给。
    reliable = gross is not None and "tokenized_stock" not in flags and "suspicious" not in flags
    net_unhedged = (gross - il) if (reliable and il is not None) else None
    net_hedged = (net_unhedged + hedge) if (net_unhedged is not None and hedge is not None) else None

    # 窄区间"理想上限"：假设价格全程不出区间、每天都按放大后的比例分成。
    # 这不是预期收益：真实价格迟早出界，出界后不再赚手续费。仅用于右侧面板，且必须和出界概率并列展示。
    amp = range_amplification(RANGE_FOR_TABLE)
    net_range_cap = (amp * (gross - il) + (hedge or 0.0)) if (reliable and il is not None and hedge is not None) else None

    out = dict(p)
    out.update(il_apr=il, hedge_apr=hedge, hedge_note=hedge_note, hedgeable=hedgeable,
               net_unhedged=net_unhedged, net_hedged=net_hedged, net_range_cap=net_range_cap,
               vol_assets=vol_assets, flags=flags, reliable=reliable,
               suspicious=("suspicious" in flags))
    return out


# ---------------------------------------------------------------- 取数
def fetch_pools(network, pages=2, only_pages=None):
    """GeckoTerminal 某条链的热门池子（按其默认排序，每页约 20 条）。返回 (list, 说明)。
    only_pages: 只取这些页（上一轮失败的页单独补取），None = 取 1..pages。
    说明里会带上失败的页码，格式 'FAILED:1,2'，供调用方下一轮只补这几页。"""
    rows, notes = [], []
    failed = []
    for page in (only_pages or range(1, pages + 1)):
        j, note = _get_json(f"{GT_BASE}/networks/{network}/pools", params={"page": page})
        if not j:
            notes.append(f"{network} 第{page}页: {note}")
            failed.append(page)
            continue
        for d in j.get("data", []):
            at = d.get("attributes", {})
            vol = at.get("volume_usd") or {}
            tvl = _f(at.get("reserve_in_usd"))
            fee_pct = _f(at.get("pool_fee_percentage"))
            name = at.get("name", "")
            if fee_pct is None:                     # 列表里没给费率档位：从名字里的 0.3% 取
                try:
                    fee_pct = float(name.rsplit(" ", 1)[1].rstrip("%"))
                except Exception:  # noqa: BLE001
                    fee_pct = None
            rel = d.get("relationships", {}) or {}
            dex = ((rel.get("dex") or {}).get("data") or {}).get("id", "")
            created = at.get("pool_created_at")
            age_days = None
            if created:
                try:
                    age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(created.replace("Z", "+00:00"))).days
                except ValueError:
                    pass
            v1, v6, v24 = (_f(vol.get(k)) for k in ("h1", "h6", "h24"))
            apr = {}
            for k, v in (("h1", v1), ("h6", v6), ("h24", v24)):
                apr[k] = fee_apr(v, fee_pct, tvl, WINDOW_DAYS[k]) if fee_pct is not None else None
            rows.append({
                "network": network, "chain": NETWORKS.get(network, network), "address": at.get("address"),
                "name": name, "dex": dex, "fee_pct": fee_pct, "tvl": tvl, "age_days": age_days,
                "vol_h1": v1, "vol_h6": v6, "vol_h24": v24,
                "apr_h1": apr["h1"], "apr_h6": apr["h6"], "apr_h24": apr["h24"],
                "gross_apr": apr["h24"],
                "price_chg_24h": _f((at.get("price_change_percentage") or {}).get("h24")),
            })
    msg = "; ".join(notes) or "ok"
    if failed:
        msg += "  FAILED:" + ",".join(str(x) for x in failed)
    return rows, msg


def fetch_sigma(network, address):
    """某个池子的日线收盘价 -> 年化波动率（小数）。注意：这是 base 币相对 quote 币的价格波动。"""
    j, note = _get_json(f"{GT_BASE}/networks/{network}/pools/{address}/ohlcv/day", params={"limit": 30})
    if not j:
        return None, note
    try:
        lst = j["data"]["attributes"]["ohlcv_list"]       # [ts, o, h, l, c, v]，时间倒序
        closes = [x[4] for x in reversed(lst)]
        return annual_vol(closes), "ok"
    except (KeyError, TypeError):
        return None, "OHLCV 格式不符"

# ---------------------------------------------------------------- 集中流动性（V3/V4）区间的放大与出界
def range_amplification(half_width):
    """对称区间 [P0/(1+w), P0·(1+w)] 相对全区间的放大倍数（手续费收入与无常损失按同一比例放大，
    即 V3 的资本效率 1/(1-(Pa/Pb)^(1/4))）。half_width 例: 0.10 表示 ±10%。
    已用区间头寸数学数值交叉验证：±10%≈21.5x，±25%≈9.5x，±50%≈5.4x。"""
    if half_width <= 0:
        return None
    pa, pb = 1.0 / (1.0 + half_width), 1.0 + half_width
    return 1.0 / (1.0 - (pa / pb) ** 0.25)


def exit_probability(half_width, sigma_annual, days):
    """持有 days 天内，价格触及区间任一边界的概率（几何布朗运动、零漂移近似，反射原理闭式）。
    P(触及) = 2·[Φ(-a/(σ√T)) + Φ(b/(σ√T))] 的对称近似，这里取 2·2·Φ(-a/(σ√T)) 的上界再截到 1。
    只是粗估：真实价格有跳跃和趋势，窄区间的真实出界概率通常更高。"""
    if sigma_annual is None or sigma_annual <= 0 or days <= 0:
        return None
    a = math.log(1.0 + half_width)                   # 到边界的对数距离
    sd = sigma_annual * math.sqrt(days / 365.0)
    z = a / sd
    phi = 0.5 * math.erfc(z / math.sqrt(2))          # Φ(-z)
    return min(1.0, 4.0 * phi)                       # 两条边，各用反射原理的 2Φ(-z)


RANGE_CHOICES = [("±10%", 0.10), ("±25%", 0.25), ("±50%", 0.50)]


def range_table(sigma_annual, days=7):
    """给右侧面板用：各区间宽度的放大倍数 + 持有 days 天的出界概率。"""
    return [{"label": lab, "half_width": w, "amp": range_amplification(w),
             "exit_prob": exit_probability(w, sigma_annual, days)} for lab, w in RANGE_CHOICES]

# ---------------------------------------------------------------- 日线回放用：取"波动币美元价"+每日成交额
def fetch_daily_for_sim(network, address, vol_symbol_hint=None, limit=30):
    """返回 (days, 说明)。days = [{'t','close','volume'}...] 时间正序，close 为"波动币的美元价"。
    GeckoTerminal 日线默认给 base 币的价格；如果 base 是稳定币（价格≈1），要改取 quote 币。
    自检：close 的中位数在 0.97～1.03 之间，视为拿到了稳定币价，换 token=quote 再取一次；仍不对就报错。"""
    def _get(token):
        j, note = _get_json(f"{GT_BASE}/networks/{network}/pools/{address}/ohlcv/day",
                            params={"limit": limit, "token": token})
        if not j:
            return None, note
        try:
            lst = j["data"]["attributes"]["ohlcv_list"]       # [ts, o, h, l, c, v]，时间倒序
        except (KeyError, TypeError):
            return None, "OHLCV 格式不符"
        days = [{"t": x[0], "close": float(x[4]), "volume": float(x[5])} for x in reversed(lst) if x[4]]
        return days, "ok"

    def _median(vals):
        v = sorted(vals); return v[len(v) // 2] if v else None

    days, note = _get("base")
    if not days:
        return None, f"取日线失败：{note}"
    med = _median([d["close"] for d in days])
    if med is not None and 0.97 <= med <= 1.03:                # 拿到的是稳定币价格
        days2, note2 = _get("quote")
        if not days2:
            return None, f"base 是稳定币价，改取 quote 失败：{note2}"
        med2 = _median([d["close"] for d in days2])
        if med2 is not None and 0.97 <= med2 <= 1.03:
            return None, "两个方向的价格都≈1：这是稳定币对，没有波动币可对冲"
        days = days2
    return days, "ok"

def fetch_daily_dual(network, address, limit=30):
    """双波动币池：返回 (days_a, days_b, 说明)。days_a = token=base（A 的美元价）、days_b = token=quote（B 的美元价）。
    已用 ETH/WBTC、cbBTC/WETH 实测确认：两个方向各自返回该币的美元价（不是池子比价）。
    自检：两条的日期必须一一对应；任一条的中位数在 0.97～1.03（≈稳定币）就报错——这不是双波动币池。"""
    def _one(token):
        j, note = _get_json(f"{GT_BASE}/networks/{network}/pools/{address}/ohlcv/day",
                            params={"limit": limit, "token": token})
        if not j:
            return None, note
        try:
            lst = j["data"]["attributes"]["ohlcv_list"]
        except (KeyError, TypeError):
            return None, "OHLCV 格式不符"
        return [{"t": x[0], "close": float(x[4]), "volume": float(x[5])} for x in reversed(lst) if x[4]], "ok"
    a, na = _one("base")
    if not a:
        return None, None, f"取 base 日线失败：{na}"
    b, nb = _one("quote")
    if not b:
        return None, None, f"取 quote 日线失败：{nb}"
    ta = {d["t"]: d for d in a}; tb = {d["t"]: d for d in b}
    common = sorted(set(ta) & set(tb))
    if len(common) < 14:
        return None, None, f"两个方向日期对不上（共同天数 {len(common)}）"
    a2 = [ta[t] for t in common]; b2 = [tb[t] for t in common]
    med = lambda v: sorted(v)[len(v) // 2]
    for nm, arr in (("base", a2), ("quote", b2)):
        m = med([d["close"] for d in arr])
        if 0.97 <= m <= 1.03:
            return None, None, f"{nm} 方向价格≈1：这个池子有稳定币，不是双波动币"
    return a2, b2, "ok"

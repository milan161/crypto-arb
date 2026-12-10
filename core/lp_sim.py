"""LP 头寸（Uniswap V3 集中流动性）+ 永续对冲 的纸面交易核心。纯函数，不联网、不下单。

思路来源（都是别人已经做出来并公开的）:
  - 对冲逻辑：Jorisss-a11/123strk 的 exposure_scanner / hedger
      净敞口 = 头寸里的币（折成币的数量）+ 永续已有仓位（空头为负）；只对冲净敞口，不是每轮全量重开；
      敞口价值小于 MIN_HEDGE_USD、或调整数量小于 MIN_HEDGE_QTY，不动手（避免为几美元偏差反复下单）。
  - 目标比例 + 容忍带 + 连续失败熔断：carter2099/delta_neutral
  - "别拿数字吓自己，要对比持币"：rcywinski/homos（实盘结论：宽区间被动 LP ≈ 持币 50/50 + 手续费）

⚠ 全部是估算：
  1) 手续费收入 = 池子当日手续费 × 我们的流动性占比，占比用 TVL 近似（拿不到"区间内总流动性"）。
     对窄区间会明显高估；所以默认只用 ±50% 宽区间。
  2) 价格用日线收盘价，一天只调一次对冲，不模拟日内波动与滑点。
  3) 资金费率用调用方传入的"每日费率"序列，回放时没有历史就用一个常数，页面必须写明。
"""
import math

MIN_HEDGE_USD = 10.0       # 净敞口价值小于此不调整（123strk: HEDGE_EXPOSURE_THRESHOLD_USD = 10）
MIN_HEDGE_QTY_FRAC = 0.001  # 调整量小于持仓币数量的 0.1% 不动（123strk 用 0.1 个币，这里按比例）
TOLERANCE = 0.10           # 对冲比例容忍带 ±10%（delta_neutral 的 tolerance）
MAX_FAILS = 3              # 连续失败 3 次熔断（delta_neutral 的 circuit breaker）
HEDGE_FEE = 0.0005         # 永续吃单费率（okx 普通用户 0.05%），每次调整都付
DEFAULT_RANGE = 0.50       # 默认 ±50% 宽区间


# ------------------------------------------------------------------ V3 头寸数学
def liquidity_from_value(value_usd, p0, pa, pb):
    """给定开仓价 p0、区间 [pa, pb]（单位：每 1 个波动币值多少 USD），本金 value_usd，返回流动性 L。
    头寸价值 V(p) = L·[ (1/√p − 1/√pb)·p + (√p − √pa) ]（p 在区间内）"""
    sa, sb, s0 = math.sqrt(pa), math.sqrt(pb), math.sqrt(p0)
    unit = (1 / s0 - 1 / sb) * p0 + (s0 - sa)         # L=1 时的头寸价值
    return value_usd / unit


def amounts_at(L, p, pa, pb):
    """价格为 p 时，头寸里 (波动币数量, 稳定币数量)。区间外会全部变成一边。"""
    sa, sb = math.sqrt(pa), math.sqrt(pb)
    s = math.sqrt(min(max(p, pa), pb))
    x = L * (1 / s - 1 / sb)       # 波动币
    y = L * (s - sa)               # 稳定币（美元）
    return x, y


def position_value(L, p, pa, pb):
    x, y = amounts_at(L, p, pa, pb)
    return x * p + y


# ------------------------------------------------------------------ 对冲再平衡（123strk 的"补差额"）
def rebalance_hedge(x_lp, short_qty, price, target_ratio=1.0, tolerance=TOLERANCE,
                    min_usd=MIN_HEDGE_USD, min_qty_frac=MIN_HEDGE_QTY_FRAC):
    """x_lp: LP 头寸里的波动币数量；short_qty: 永续已空的数量（正数）；
    目标：空头数量 = x_lp × target_ratio。返回 (新空头数量, 动作说明, 本次调整量)。
    只补差额；差额价值 < min_usd、或数量 < min_qty_frac × x_lp 时不动；
    对冲比例仍在容忍带内（|实际/目标 − 1| ≤ tolerance）也不动。"""
    target = x_lp * target_ratio
    diff = target - short_qty                      # >0 需要加空；<0 需要减空
    if x_lp <= 0:
        return 0.0, "头寸里已没有波动币，平掉空头" if short_qty > 0 else "无需对冲", -short_qty
    ratio = short_qty / target if target > 0 else 0.0
    if short_qty > 0 and abs(ratio - 1.0) <= tolerance:
        return short_qty, f"对冲比例 {ratio*100:.0f}% 在容忍带内，不动", 0.0
    if abs(diff) * price < min_usd:
        return short_qty, f"敞口 {abs(diff)*price:.2f} USD 小于 {min_usd:g} USD，不动", 0.0
    if abs(diff) < x_lp * min_qty_frac:
        return short_qty, "调整量太小，不动", 0.0
    new_short = short_qty + diff
    side = "加空" if diff > 0 else "减空"
    return new_short, f"{side} {abs(diff):.6g}（价值 {abs(diff)*price:.2f} USD）", diff


# ------------------------------------------------------------------ 回放
def replay(days, notional=10_000.0, half_width=DEFAULT_RANGE, fee_pct=0.3, tvl_usd=None,
           funding_daily=0.0, target_ratio=1.0, hedge=True, hedge_fee=HEDGE_FEE, fee_mult=1.0,
           funding_series=None):
    """用日线回放一个 LP（可选对冲）持仓。funding_series：按回放天数对齐的每日资金费率（小数/天），给了就覆盖 funding_daily。
    days: 按时间正序的 [{'t': 时间戳, 'close': 波动币美元价, 'volume': 当日池子成交额USD}, ...]
    tvl_usd: 池子规模，用来估算我们的流动性占比 = notional / tvl（近似，会高估窄区间）
    funding_daily: 每天空头收到的资金费率（小数，正=收钱）。回放没有历史费率，用常数并在页面标明。
    返回逐日净值与分项，便于画曲线。"""
    if len(days) < 2:
        raise ValueError("至少需要 2 天数据")
    p0 = days[0]["close"]
    pa, pb = p0 * (1 - half_width), p0 * (1 + half_width)
    L = liquidity_from_value(notional, p0, pa, pb)
    x0, y0 = amounts_at(L, p0, pa, pb)
    share = (notional / tvl_usd) if tvl_usd and tvl_usd > 0 else 0.0
    short = x0 if hedge else 0.0                      # 开仓时一次性对冲到目标
    entry = p0                                        # 永续平均开仓价（简化：每次调整按当时价加权）
    perp_pnl = 0.0
    fees_total = funding_total = hedge_cost = 0.0
    hedge_cost += short * p0 * hedge_fee if hedge else 0.0
    fee_total_lp = 0.0
    rows = []
    for i, d in enumerate(days):
        p = d["close"]
        if i > 0:
            # ① LP 手续费：只有收盘价在区间内才计（日线粗近似）
            in_range = pa <= p <= pb
            fee = d["volume"] * fee_mult * (fee_pct / 100.0) * share if in_range else 0.0
            fee_total_lp += fee
            # ② 永续：按"昨天的收盘价→今天收盘价"结算空头盈亏，并收一天资金费
            if short > 0:
                perp_pnl += short * (days[i - 1]["close"] - p)
                fd_i = funding_series[i] if funding_series and i < len(funding_series) and funding_series[i] is not None else funding_daily
                funding = short * p * fd_i
                funding_total += funding
            # ③ 对冲再平衡：按今天收盘价的 LP 币数量补差额
            if hedge:
                x_lp, _ = amounts_at(L, p, pa, pb)
                new_short, note, diff = rebalance_hedge(x_lp, short, p, target_ratio)
                if diff != 0:
                    hedge_cost += abs(diff) * p * hedge_fee
                short = new_short
        x, y = amounts_at(L, p, pa, pb)
        lp_val = x * p + y
        hold_val = x0 * p + y0                         # 对比基准：开仓时的币和钱一直拿着不动
        net = lp_val + fee_total_lp + perp_pnl + funding_total - hedge_cost
        rows.append({
            "t": d["t"], "price": p, "lp_value": lp_val, "hold_value": hold_val,
            "fees": fee_total_lp, "perp_pnl": perp_pnl, "funding": funding_total, "hedge_cost": hedge_cost,
            "short_qty": short, "lp_qty": x, "in_range": pa <= p <= pb, "net": net, "pnl": net - notional,
            "vs_hold": net - hold_val,
        })
    return {"rows": rows, "params": {"notional": notional, "half_width": half_width, "pa": pa, "pb": pb,
                                     "L": L, "x0": x0, "y0": y0, "share": share, "fee_pct": fee_pct,
                                     "funding_daily": funding_daily, "hedge": hedge}}

# ------------------------------------------------------------------ 情景价格路径（让同一套代码回放"下跌 / 上涨 / 横盘"）
SCENARIOS = {
    "down":  {"label": "下跌行情", "drift": -0.40},    # 30 天累计 -40%（接近最近这 30 天的真实走势）
    "up":    {"label": "上涨行情", "drift": +0.40},
    "flat":  {"label": "横盘震荡", "drift": 0.0},
}


def make_path(base_days, scenario, p0=None):
    """用真实历史里的"日内涨跌节奏"（每天相对前一天的对数收益）拼出一条情景价格路径：
      down / up：把整段的对数收益去均值后，叠加一个均匀的日漂移，使 30 天累计涨跌幅 = drift；
      flat：去均值，累计涨跌 ≈ 0。
    这样波动的"形状"来自真实数据，只有方向是人为设定的，所以只能用来比较"同一波动下，方向不同结果怎么变"。
    成交额沿用真实序列。返回和 base_days 同结构的 days。"""
    if scenario not in SCENARIOS:
        raise ValueError("scenario 只能是 down / up / flat")
    n = len(base_days)
    rets = [math.log(base_days[i]["close"] / base_days[i - 1]["close"]) for i in range(1, n)]
    mean = sum(rets) / len(rets)
    centered = [r - mean for r in rets]                            # 去掉原来的方向，只留波动
    drift_total = math.log(1.0 + SCENARIOS[scenario]["drift"])
    daily = drift_total / len(rets)
    price = p0 if p0 else base_days[0]["close"]
    out = [{"t": base_days[0]["t"], "close": price, "volume": base_days[0]["volume"]}]
    for i, r in enumerate(centered, start=1):
        price *= math.exp(r + daily)
        out.append({"t": base_days[i]["t"], "close": price, "volume": base_days[i]["volume"]})
    return out


def decompose(rows, notional):
    """把回放最后一天拆成"钱从哪来、亏在哪"的几块（单位 USD），加起来 = 盈亏。
    LP 价值变化 = lp_value − notional（含无常损失和币价涨跌）
    手续费 / 空头盈亏 / 资金费 / −对冲成本"""
    last = rows[-1]
    parts = [
        ("LP 价值变化（含币价涨跌与无常损失）", last["lp_value"] - notional),
        ("LP 手续费收入（估算）", last["fees"]),
        ("永续空头盈亏", last["perp_pnl"]),
        ("资金费收支", last["funding"]),
        ("对冲手续费", -last["hedge_cost"]),
    ]
    return {"parts": [{"name": n, "value": v} for n, v in parts], "total": sum(v for _, v in parts), "pnl": last["pnl"]}

# ------------------------------------------------------------------ 双波动币池（如 ETH/WBTC、cbBTC/WETH）
def replay_dual(days_a, days_b, notional=10_000.0, half_width=DEFAULT_RANGE, fee_pct=0.05, tvl_usd=None,
                funding_daily_a=0.0, funding_daily_b=0.0, target_ratio=1.0, hedge=True, hedge_fee=HEDGE_FEE,
                fee_mult=1.0, funding_series_a=None, funding_series_b=None):
    """池子两边都是波动币 A、B。days_a / days_b：各自的日线 [{'t','close'(该币美元价),'volume'}]，按时间正序、等长。
    池子价格 P = A美元价 / B美元价（1 个 A 值多少个 B）；V3 的区间与头寸数学都在比价空间里做。
    对冲：A、B 各开一条空头，数量各自 = 头寸里该币的数量，各自按 123strk 的"补差额"逻辑再平衡。
    手续费：成交额取 days_a 的 volume（两个方向的日成交额是同一个池子的，不重复计）。"""
    n = len(days_a)
    if n != len(days_b) or n < 2:
        raise ValueError("两个币的日线必须等长且至少 2 天")
    pa_usd0, pb_usd0 = days_a[0]["close"], days_b[0]["close"]
    ratio0 = pa_usd0 / pb_usd0                           # 池子价格（B 计价的 A）
    lo, hi = ratio0 * (1 - half_width), ratio0 * (1 + half_width)
    # 头寸价值以 B 计价 = x·P + y（x=A 数量，y=B 数量）；本金折成 B 的数量再用 L 公式
    value_b = notional / pb_usd0
    L = liquidity_from_value(value_b, ratio0, lo, hi)
    x0, y0 = amounts_at(L, ratio0, lo, hi)               # A 数量, B 数量
    share = (notional / tvl_usd) if tvl_usd and tvl_usd > 0 else 0.0
    short_a = x0 if hedge else 0.0
    short_b = y0 if hedge else 0.0
    perp_a = perp_b = funding_a = funding_b = 0.0
    hedge_cost = (short_a * pa_usd0 + short_b * pb_usd0) * hedge_fee if hedge else 0.0
    fees = 0.0
    rows = []
    for i in range(n):
        A, B = days_a[i]["close"], days_b[i]["close"]
        P = A / B
        if i > 0:
            in_range = lo <= P <= hi
            fee_usd = days_a[i]["volume"] * fee_mult * (fee_pct / 100.0) * share if in_range else 0.0
            fees += fee_usd
            if short_a > 0:
                perp_a += short_a * (days_a[i - 1]["close"] - A)
                fa_i = funding_series_a[i] if funding_series_a and i < len(funding_series_a) and funding_series_a[i] is not None else funding_daily_a
                funding_a += short_a * A * fa_i
            if short_b > 0:
                perp_b += short_b * (days_b[i - 1]["close"] - B)
                fb_i = funding_series_b[i] if funding_series_b and i < len(funding_series_b) and funding_series_b[i] is not None else funding_daily_b
                funding_b += short_b * B * fb_i
            if hedge:
                xa, yb = amounts_at(L, P, lo, hi)
                new_a, _, diff_a = rebalance_hedge(xa, short_a, A, target_ratio)
                new_b, _, diff_b = rebalance_hedge(yb, short_b, B, target_ratio)
                hedge_cost += (abs(diff_a) * A + abs(diff_b) * B) * hedge_fee
                short_a, short_b = new_a, new_b
        xa, yb = amounts_at(L, P, lo, hi)
        lp_val = xa * A + yb * B
        hold_val = x0 * A + y0 * B
        net = lp_val + fees + perp_a + perp_b + funding_a + funding_b - hedge_cost
        rows.append({
            "t": days_a[i]["t"], "price": P, "price_a": A, "price_b": B, "lp_value": lp_val, "hold_value": hold_val,
            "fees": fees, "perp_pnl": perp_a + perp_b, "funding": funding_a + funding_b, "hedge_cost": hedge_cost,
            "short_a": short_a, "short_b": short_b, "lp_qty_a": xa, "lp_qty_b": yb,
            "in_range": lo <= P <= hi, "net": net, "pnl": net - notional, "vs_hold": net - hold_val,
        })
    return {"rows": rows, "params": {"notional": notional, "half_width": half_width, "lo": lo, "hi": hi, "L": L,
                                     "x0": x0, "y0": y0, "share": share, "fee_pct": fee_pct, "hedge": hedge, "dual": True}}

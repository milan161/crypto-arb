"""期现（现货多头 + 等量永续空头）的日线回放。纯函数，不联网、不下单。

对应 Liminal xHYPE / xBTC / xETH 的结构：同一家交易所，现货买入 + 永续做空，赚资金费率。
和 lp_sim.py 同一套做法：一天一步、拆成"钱从哪来、亏在哪"，方便两页并列对比。

口径（先定死，页面只是把它画出来）:
  开仓：现货用 notional 买入 qty = notional / 现货价；永续开等量空单（名义 = qty × 永续价）。
  每天：
    现货盈亏   = qty × (今天现货价 − 昨天现货价)
    永续盈亏   = −qty × (今天永续价 − 昨天永续价)           # 空头
    资金费     = qty × 今天永续价 × 当天资金费率（小数/天，正 = 空头收钱）
  两条腿的价格各自来自自己的日线（现货日线、永续日线），所以"基差"的变化会真实地体现在盈亏里。
  费用：开仓、平仓各一次，按该交易所 EXCHANGE_FEES 的真实费率（吃单），由调用方传入 fee_spot / fee_perp。
  净值 = notional + 现货盈亏 + 永续盈亏 + 资金费 − 开仓费 − 平仓费（平仓费按最后一天价格估算，计入净值）
  占用资金 = 现货本金 + 永续保证金（leverage 倍杠杆）；回报率要除以占用资金，不是除以 notional。

⚠ 估算：日线收盘价、一天只结算一次；不含滑点；资金费率用传入序列（三家中位数），不是你实际那家的。
"""


def replay_basis(spot_days, perp_days, notional=10_000.0, funding_series=None, funding_daily=0.0,
                 fee_spot=0.0010, fee_perp=0.0005, leverage=1.0, hold_days=None):
    """spot_days / perp_days: 等长、按时间正序 [{'t','close'}]。funding_series: 与天数对齐的每日资金费率（小数/天）。
    返回 {'rows': [...逐日...], 'params': {...}}。"""
    n = len(spot_days)
    if n != len(perp_days) or n < 2:
        raise ValueError("现货与永续日线必须等长且至少 2 天")
    if leverage < 1:
        raise ValueError("杠杆不能小于 1")
    s0, p0 = spot_days[0]["close"], perp_days[0]["close"]
    qty = notional / s0
    perp_notional0 = qty * p0
    open_cost = notional * fee_spot + perp_notional0 * fee_perp
    margin = perp_notional0 / leverage
    capital = notional + margin
    spot_pnl = perp_pnl = funding = 0.0
    rows = []
    for i in range(n):
        s, p = spot_days[i]["close"], perp_days[i]["close"]
        if i > 0:
            spot_pnl += qty * (s - spot_days[i - 1]["close"])
            perp_pnl += -qty * (p - perp_days[i - 1]["close"])
            fr = funding_series[i] if funding_series and i < len(funding_series) and funding_series[i] is not None else funding_daily
            funding += qty * p * fr
        close_cost = qty * s * fee_spot + qty * p * fee_perp      # 此刻平仓要付的费用（估算）
        net = notional + spot_pnl + perp_pnl + funding - open_cost - close_cost
        rows.append({
            "t": spot_days[i]["t"], "spot": s, "perp": p, "basis": (p - s) / s,
            "spot_pnl": spot_pnl, "perp_pnl": perp_pnl, "funding": funding,
            "open_cost": open_cost, "close_cost": close_cost,
            "net": net, "pnl": net - notional, "ret_on_capital": (net - notional) / capital,
            "delta": qty * s - qty * p,                               # 两腿价值差（现货 − 永续）
        })
    return {"rows": rows, "params": {"notional": notional, "qty": qty, "margin": margin, "capital": capital,
                                     "open_cost": open_cost, "leverage": leverage, "fee_spot": fee_spot, "fee_perp": fee_perp}}


def decompose_basis(rows, notional):
    """最后一天拆成几块，加起来 = 盈亏（和 lp_sim.decompose 同一个口径，页面可以复用同一个拆解条）。"""
    last = rows[-1]
    parts = [
        ("现货价格盈亏", last["spot_pnl"]),
        ("永续空头盈亏", last["perp_pnl"]),
        ("资金费收支", last["funding"]),
        ("开仓手续费", -last["open_cost"]),
        ("平仓手续费（估算）", -last["close_cost"]),
    ]
    return {"parts": [{"name": n, "value": v} for n, v in parts], "total": sum(v for _, v in parts), "pnl": last["pnl"]}


def breakeven_day(rows, notional):
    """回放里净值第一次回到 ≥ 本金的那一天（相对开仓日的天数）；一直没回本返回 None。
    净值已含平仓费，所以这是"此刻平仓不亏"的天数，不是账面浮盈的天数。"""
    for i, r in enumerate(rows):
        if r["net"] >= notional:
            return i
    return None

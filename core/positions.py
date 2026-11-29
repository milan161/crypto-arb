"""模拟持仓（纸面交易）核心记账。纯函数，不联网、不下单、不接 API Key。

对应 Liminal xHYPE / xBTC / xETH 的结构：同一家交易所里，现货多头 + 等额永续空头，赚资金费率。
（跨所双永续、JLP+对冲 另见 positions_xxx，共用本文件的通用部分。）

记账口径（先定死，页面只是把它画出来）:
  本金 notional         开仓时现货买入的 USDT 金额；永续空头开等值名义价值（不加杠杆时，保证金另算）
  现货数量 qty          = notional / 开仓现货价
  永续数量              = qty（等量，所以 delta ≈ 0）
  开仓成本              = notional × (现货费率 + 永续费率)
  平仓成本（预估）       = 同上（按开仓时的价格估算；真正平仓时按平仓价算）
  资金费（应计）         每个采样间隔 dt 小时：  永续名义价值 × 单次费率 × (dt / 结算周期小时数)
                        费率为正 → 空头收钱；为负 → 空头付钱（亏）
  资金费（已结算）       只在跨过结算时点时，按"那一刻的费率"结算一次
  价差盈亏              现货盈亏 + 永续盈亏 = qty × (现货现价 − 开仓现货价) − qty × (永续现价 − 开仓永续价)
                        两腿大部分互相抵消，剩下的是"基差"的变化
  净值 NAV              = 本金 + 价差盈亏 + 资金费(应计) − 开仓成本 − 预估平仓成本
  delta（两腿价值差）     = 现货现值 − 永续名义现值；越接近 0 越中性
  杠杆 / 距强平          永续空头用 leverage 倍杠杆开：保证金 = 永续名义价值 / leverage；
                        做空强平价 ≈ 开仓永续价 × (1 + 1/leverage − 维持保证金率)
                        现货这一腿是自有资金，没有强平

所有金额单位 USDT，所有费率为小数（0.001 = 0.1%）。
"""
import time
import uuid

DEFAULT_FEE_SPOT = 0.0010
DEFAULT_FEE_PERP = 0.0005
DEFAULT_MAINT_MARGIN = 0.005      # 维持保证金率估算 0.5%（各所不同，这里是估算）


def new_position(strategy, base, exchange, notional, spot_px, perp_px, leverage=1.0,
                 fee_spot=None, fee_perp=None, now=None, note=""):
    """开一笔模拟持仓。返回可直接存 JSON 的 dict。
    fee_spot / fee_perp 不给时，取该交易所的真实费率（funding.EXCHANGE_FEES），查不到才用通用档。"""
    if fee_spot is None or fee_perp is None:
        try:
            import funding as _fd
            _f = _fd.fees_of(exchange)
            fee_spot = _f["spot"] if fee_spot is None else fee_spot
            fee_perp = _f["perp"] if fee_perp is None else fee_perp
        except Exception:  # noqa: BLE001  funding 模块不可用（比如单独测试）时退回通用档
            fee_spot = DEFAULT_FEE_SPOT if fee_spot is None else fee_spot
            fee_perp = DEFAULT_FEE_PERP if fee_perp is None else fee_perp
    if notional <= 0 or spot_px <= 0 or perp_px <= 0 or leverage < 1:
        raise ValueError("本金、价格必须为正，杠杆不能小于 1")
    now = now if now is not None else time.time()
    qty = notional / spot_px
    perp_notional = qty * perp_px                       # 永续名义价值（等量，不是等金额）
    return {
        "id": uuid.uuid4().hex[:8],
        "strategy": strategy,            # "spot_perp"（期现）
        "base": base, "exchange": exchange,
        "opened_at": now, "closed_at": None,
        "notional": notional, "qty": qty, "leverage": leverage,
        "spot_px0": spot_px, "perp_px0": perp_px,
        "fee_spot": fee_spot, "fee_perp": fee_perp,
        "open_cost": notional * fee_spot + perp_notional * fee_perp,
        "margin": perp_notional / leverage,             # 永续保证金（占用资金，不含在本金里）
        # 资金费累计
        "funding_accrued": 0.0,          # 应计：连续累计
        "funding_settled": 0.0,          # 已结算：只在跨过结算时点时入账
        "settle_log": [],                # [{ts, rate, amount}]
        "last_ts": now,                  # 上次记账时间
        "last_rate": None, "last_interval_h": None, "last_next_settle_ts": None,
        "note": note,
    }


def step(pos, now, spot_px, perp_px, rate, interval_h, next_settle_ts=None):
    """推进一次记账：用这一刻的费率和价格更新持仓。返回更新后的 pos（原地修改并返回）。

    rate / interval_h 为 None（取不到数据）时，只更新时间，不累计资金费，并记录 stale。
    """
    dt_h = max(0.0, (now - pos["last_ts"]) / 3600.0)
    perp_notional_now = pos["qty"] * perp_px
    if rate is not None and interval_h:
        # 应计：用"上一次的费率"还是"这一次的费率"？这一段时间里费率是连续变化的，
        # 取上次和这次的平均，比只取一端更接近真实（梯形近似）。首次记账没有上次，就用这次。
        prev = pos["last_rate"] if pos["last_rate"] is not None else rate
        avg_rate = (prev + rate) / 2.0
        pos["funding_accrued"] += perp_notional_now * avg_rate * (dt_h / interval_h)
        # 已结算：如果这段时间跨过了一个结算时点，在该时点按"当时的费率"结算一次
        prev_settle = pos.get("last_next_settle_ts")
        if prev_settle is not None and pos["last_ts"] < prev_settle <= now:
            amount = perp_notional_now * rate        # 结算时点的费率；这里用最近一次采样的 rate 近似
            pos["funding_settled"] += amount
            pos["settle_log"].append({"ts": prev_settle, "rate": rate, "amount": amount})
        pos["last_rate"] = rate
        pos["last_interval_h"] = interval_h
    if next_settle_ts is not None:
        pos["last_next_settle_ts"] = next_settle_ts
    pos["last_ts"] = now
    pos["spot_px"] = spot_px
    pos["perp_px"] = perp_px
    return pos


def snapshot(pos, spot_px=None, perp_px=None, now=None):
    """算出一笔持仓此刻的全部展示数字（不修改 pos）。"""
    spot_px = spot_px if spot_px is not None else pos.get("spot_px", pos["spot_px0"])
    perp_px = perp_px if perp_px is not None else pos.get("perp_px", pos["perp_px0"])
    now = now if now is not None else pos["last_ts"]
    qty = pos["qty"]

    spot_pnl = qty * (spot_px - pos["spot_px0"])
    perp_pnl = -qty * (perp_px - pos["perp_px0"])               # 空头：价格涨则亏
    price_pnl = spot_pnl + perp_pnl                              # 两腿合计（基差变化）
    spot_val = qty * spot_px
    perp_val = qty * perp_px
    close_cost_est = spot_val * pos["fee_spot"] + perp_val * pos["fee_perp"]

    funding = pos["funding_accrued"]
    nav = pos["notional"] + price_pnl + funding - pos["open_cost"] - close_cost_est
    pnl = nav - pos["notional"]
    held_days = max((now - pos["opened_at"]) / 86400.0, 1e-9)
    apr = pnl / pos["notional"] / held_days * 365.0              # 把已实现的净收益折成年化

    # 距强平：做空永续，价格上涨到强平价就爆仓
    lev = pos["leverage"]
    liq_px = pos["perp_px0"] * (1 + 1.0 / lev - DEFAULT_MAINT_MARGIN) if lev > 1 else None
    liq_dist = (liq_px / perp_px - 1.0) if liq_px else None      # 还要涨多少才强平（小数）

    return {
        "id": pos["id"], "strategy": pos["strategy"], "base": pos["base"], "exchange": pos["exchange"],
        "notional": pos["notional"], "leverage": lev, "margin": pos["margin"],
        "held_hours": round(held_days * 24, 2),
        "spot_px0": pos["spot_px0"], "perp_px0": pos["perp_px0"], "spot_px": spot_px, "perp_px": perp_px,
        "funding_accrued": funding, "funding_settled": pos["funding_settled"],
        "open_cost": pos["open_cost"], "close_cost_est": close_cost_est,
        "price_pnl": price_pnl, "spot_pnl": spot_pnl, "perp_pnl": perp_pnl,
        "nav": nav, "pnl": pnl, "pnl_pct": pnl / pos["notional"], "apr_realized": apr,
        "delta": spot_val - perp_val, "delta_pct": (spot_val - perp_val) / pos["notional"],
        "liq_px": liq_px, "liq_dist": liq_dist,
        "last_rate": pos["last_rate"], "last_interval_h": pos["last_interval_h"],
        "last_apr": (pos["last_rate"] * 24 / pos["last_interval_h"] * 365) if pos["last_rate"] is not None and pos["last_interval_h"] else None,
        "next_settle_ts": pos["last_next_settle_ts"],
        "n_settled": len(pos["settle_log"]),
    }


def alerts(snap, apr_min=0.0, delta_max=0.02, liq_dist_min=0.30):
    """给一笔持仓产生预警文字（空列表 = 没问题）。"""
    out = []
    if snap["last_apr"] is not None and snap["last_apr"] < apr_min:
        out.append(f"当前费率年化 {snap['last_apr']*100:.2f}% < {apr_min*100:.0f}%：空头开始付钱，考虑平仓")
    if abs(snap["delta_pct"]) > delta_max:
        out.append(f"两腿价值差 {snap['delta_pct']*100:.2f}% 超过 {delta_max*100:.0f}%：对冲偏离")
    if snap["liq_dist"] is not None and snap["liq_dist"] < liq_dist_min:
        out.append(f"距强平仅 {snap['liq_dist']*100:.1f}%（低于 {liq_dist_min*100:.0f}%）：保证金偏紧")
    if snap["pnl"] < 0 and snap["held_hours"] > 24:
        out.append("持有超过 24 小时仍为负收益：成本尚未被资金费覆盖")
    return out

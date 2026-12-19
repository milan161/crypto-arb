<script setup>
import { apiUrl } from './api.js'
// 机制演示：同一个 LP 池子 + 永续对冲，同样的波动，只改"方向"（下跌 / 上涨 / 横盘）会怎样。
// 不是收益预测。做法借鉴：
//   - 对冲只补净敞口、不是每轮全量重开
//   - 任何策略先和"持币不动"比
//   - 手续费水平做成可调：别人实测同类池年化远低于最近 30 天
import { ref, computed, onMounted, watch } from 'vue'

const pools = ref([])
const sel = ref(null)           // `${network}|${address}`
const scen = ref('down')        // down / up / flat / split / real
const feeMult = ref(0.25)       // 手续费倍数；默认 0.25：最近 30 天遇到大行情、成交量偏高，按 1 倍会过于乐观
const fundingApr = ref(0.05)    // 做空永续的年化资金费收益（常数，没有历史费率）
const hedgeOn = ref(true)
const data = ref(null)
const err = ref('')
const loading = ref(false)

const SCEN_TABS_BASE = [
  { v: 'down', label: '下跌行情' }, { v: 'up', label: '上涨行情' },
  { v: 'flat', label: '横盘震荡' }, { v: 'real', label: '过去 30 天真实走势' },
]
// 双波动币池多一个"分叉"情形（一个涨、一个跌）；标签直接用后端给的文字
const sceneTabs = computed(() => {
  if (!data.value) return SCEN_TABS_BASE
  const keys = ['down', 'up', 'flat', ...(data.value.dual ? ['split'] : []), 'real']
  return keys.map((k) => ({ v: k, label: k === 'real' ? '过去 30 天真实走势' : (data.value.scenarios[k] ? data.value.scenarios[k].label : k) }))
})
const FEE_STEPS = [{ v: 1, label: '1 倍（最近 30 天，偏乐观）' }, { v: 0.5, label: '0.5 倍' }, { v: 0.25, label: '0.25 倍（接近平时，默认）' }, { v: 0.1, label: '0.1 倍' }]

const pct = (v, d = 1) => (v === null || v === undefined ? '—' : (v * 100).toFixed(d) + '%')
const usd = (v) => (v === null || v === undefined ? '—' : (v >= 0 ? '+' : '−') + Math.abs(v).toLocaleString('en-US', { maximumFractionDigits: 0 }))
const usd0 = (v) => (v === null || v === undefined ? '—' : '$' + v.toLocaleString('en-US', { maximumFractionDigits: 0 }))

// 强相关币对：两边都是"需要对冲的波动币"，且都是大币（公开回测显示这类才有可能做成；一边是稳定币的池子不行）
const DUAL_READY = true      // 双波动币对冲（replay_dual）已实现并验算
const BIG = new Set(['ETH', 'BTC'])
// 两边必须是不同的资产（ETH 对 BTC）；同一资产的不同包装（wstETH/WETH、cbBTC/WBTC）价格几乎锁死，没有"方向"，不算
const isCorrelated = (r) => r.vol_assets && r.vol_assets.length === 2 && r.vol_assets.every((x) => BIG.has(x)) && r.vol_assets[0] !== r.vol_assets[1]

async function loadPools() {
  try {
    const d = await fetch(apiUrl('/api/lp?min_tvl=1000000')).then((x) => x.json())
    const ok = d.rows
      .filter((r) => !(r.flags || []).includes('tokenized_stock') && !(r.flags || []).includes('suspicious'))
      .filter((r) => r.vol_assets && r.vol_assets.length > 0)          // 稳定币对没有对冲可言
      .filter((r) => !(r.flags || []).includes('dynamic_fee'))        // 动态费率池的年化不可靠
    // 单边稳定币的池子（vol_assets 只有 1 个）：lp_sim 目前只对这一类算得对。
    // 两边都是波动币的强相关池，DUAL_READY 为 true 之前不出现在下拉框里。
    const single = ok.filter((r) => r.vol_assets.length === 1).sort((a, b) => (b.tvl ?? 0) - (a.tvl ?? 0))
    const dual = DUAL_READY ? ok.filter(isCorrelated).sort((a, b) => (b.tvl ?? 0) - (a.tvl ?? 0)) : []
    pools.value = [...dual.slice(0, 8), ...single.slice(0, 8)].map((r) => ({ ...r, _corr: isCorrelated(r) }))
    if (!sel.value && pools.value.length) sel.value = pools.value[0].network + '|' + pools.value[0].address
  } catch (e) {
    err.value = '连不上后端，请确认 “crypto-arb Backend” 窗口还在运行'
  }
}

async function loadCase() {
  if (!sel.value) return
  const [network, address] = sel.value.split('|')
  loading.value = true; err.value = ''
  try {
    const q = `?network=${network}&address=${address}&fee_mult=${feeMult.value}&funding_apr=${fundingApr.value}`
    const d = await fetch(apiUrl('/api/lp_mechanism') + q).then((x) => x.json())
    if (!d.ok) { data.value = null; err.value = d.error } else { data.value = d }
  } catch (e) {
    err.value = '连不上后端，请确认 “crypto-arb Backend” 窗口还在运行'
  } finally { loading.value = false }
}
onMounted(async () => { await loadPools(); await loadCase() })
watch([sel, feeMult, fundingApr], loadCase)

const cur = computed(() => {
  if (!data.value) return null
  return scen.value === 'real' ? data.value.real : data.value.scenarios[scen.value]
})
const decomp = computed(() => (cur.value ? (hedgeOn.value ? cur.value.decomp_hedged : cur.value.decomp_unhedged) : null))
const summary = (key) => {
  const c = cur.value
  if (!c) return null
  const arr = c[key]
  return arr[arr.length - 1] - data.value.params.notional
}

// 折线：价格、持币、不对冲、对冲 四条（SVG 手画，不引入图表库）
const W = 560, H = 190, PAD = 28
const lines = computed(() => {
  const c = cur.value
  if (!c) return []
  const series = [
    { key: 'hold', name: '持币不动', color: '#8a8f87', dash: '4 3', arr: c.hold },
    { key: 'unhedged', name: 'LP（不对冲）', color: '#c9791f', arr: c.unhedged },
    { key: 'hedged', name: 'LP + 永续对冲', color: '#1d6a4f', arr: c.hedged },
  ]
  const all = series.flatMap((s) => s.arr)
  const lo = Math.min(...all), hi = Math.max(...all)
  const x = (i, n) => PAD + (i / (n - 1)) * (W - PAD * 2)
  const y = (v) => H - PAD - ((v - lo) / (hi - lo || 1)) * (H - PAD * 2)
  const base = data.value.params.notional
  return {
    items: series.map((s) => ({ ...s, d: s.arr.map((v, i) => `${i ? 'L' : 'M'}${x(i, s.arr.length).toFixed(1)},${y(v).toFixed(1)}`).join(' ') })),
    baseY: y(base), lo, hi,
  }
})


// 资金费率小图：这个币（双币池是两个币）过去 30 天每天的"做空年化"（三家交易所中位数）。正 = 空头收钱，负 = 空头付钱。
const fundingCharts = computed(() => {
  const f = data.value && data.value.funding
  if (!f) return []
  const items = f.a ? [f.a, f.b] : [{ asset: f.asset, note: f.note, daily_apr: f.daily_apr }]
  return items.filter((x) => x && x.daily_apr).map((x) => {
    const arr = x.daily_apr.map((v) => (v === null || v === undefined ? 0 : v))
    const mx = Math.max(...arr.map((v) => Math.abs(v)), 0.01)
    const have = x.daily_apr.filter((v) => v !== null && v !== undefined)
    const mean = have.length ? have.reduce((a, b) => a + b, 0) / have.length : null
    const pos = have.filter((v) => v > 0).length
    return { asset: x.asset, note: x.note, mean, pos, n: have.length,
             bars: arr.map((v, i) => ({ i, v, h: (Math.abs(v) / mx) * 38, up: v >= 0, none: x.daily_apr[i] === null || x.daily_apr[i] === undefined })) }
  })
})

const maxAbs = computed(() => (decomp.value ? Math.max(...decomp.value.parts.map((p) => Math.abs(p.value)), 1) : 1))
const barStyle = (v) => ({
  width: Math.min(100, (Math.abs(v) / maxAbs.value) * 100) + '%',
  background: v >= 0 ? '#1d6a4f' : '#b4402f',
  marginLeft: v >= 0 ? '50%' : (50 - Math.min(50, (Math.abs(v) / maxAbs.value) * 50)) + '%',
  maxWidth: '50%',
})
</script>

<template>
  <div class="mech">
    <div class="head">
      <div>
        <h1 class="serif">LP 加对冲，钱从哪来、亏在哪？</h1>
        <div class="sub">
          同一个池子、同样的波动，<b>只改变方向</b>。看对冲怎样把结果拉到一条几乎水平的线上，也看它<b>在上涨行情里会少赚多少</b>。
          这是<b>机制演示，不是收益预测</b>：方向是人为设定的。
        </div>
      </div>
      <div class="honest">
        ⚠ 最近 30 天遇到一轮大跌，成交量偏高。手续费默认已<b>按 0.25 倍折算</b>（更接近平时），想看原始的 30 天数据可以选“1 倍”。<br />
        <template v-if="data && data.dual">⚠ 这是 ETH/BTC 这类强相关币对，公开回测认为它是<b>唯一有可能</b>的类型；但回测里手续费只够覆盖 LVR，收益主要靠资金费率，且资金费率会转负。</template>
        <template v-else>⚠ 这里的“一边是稳定币”的池子只为讲清机制。公开回测显示，<b>这类池子加对冲并不可行</b>，只有 ETH/BTC 这样强相关的币对才有可能（下面有结果摘要）。</template>
      </div>
    </div>

    <div v-if="err" class="err">{{ err }}</div>

    <div class="box">
      <div class="row">
        <span class="lbl">池子</span>
        <select v-model="sel" class="sel">
          <option v-for="p in pools" :key="p.network + p.address" :value="p.network + '|' + p.address">
            {{ p._corr ? '★ ' : '' }}{{ p.name }} · {{ p.chain }} · TVL {{ usd0(p.tvl) }}{{ p._corr ? '' : '（一边是稳定币，仅为讲清机制）' }}
          </option>
        </select>
        <span class="lbl" style="margin-left: 14px">手续费水平</span>
        <span v-for="f in FEE_STEPS" :key="f.v" class="chip" :class="{ on: feeMult === f.v }" @click="feeMult = f.v">{{ f.label }}</span>
      </div>
      <div class="row" style="margin-top: 8px">
        <span class="lbl">行情</span>
        <span v-for="s in sceneTabs" :key="s.v" class="chip" :class="{ on: scen === s.v }" @click="scen = s.v">{{ s.label }}</span>
        <span class="lbl" style="margin-left: 14px">拆解看</span>
        <span class="chip" :class="{ on: hedgeOn }" @click="hedgeOn = true">对冲后</span>
        <span class="chip" :class="{ on: !hedgeOn }" @click="hedgeOn = false">不对冲</span>
      </div>
    </div>

    <div v-if="loading" class="err">正在取这个池子过去 30 天的日线（GeckoTerminal 免费版有限流，首次要几秒）…</div>

    <template v-if="data && cur">
      <div class="cards">
        <div class="card"><div class="k">价格变化</div>
          <div class="v" v-if="!data.dual">{{ pct(cur.price_change, 0) }}</div>
          <div class="v" v-else style="font-size: 18px">{{ data.assets[0] }} {{ pct(cur.price_change, 0) }}<br />{{ data.assets[1] }} {{ pct(cur.price_change_b, 0) }}</div>
          <div class="s">{{ cur.label }}，30 天</div></div>
        <div class="card"><div class="k">持币不动</div><div class="v" :class="summary('hold') < 0 ? 'neg' : 'pos'">{{ usd(summary('hold')) }}</div><div class="s">对照基准</div></div>
        <div class="card"><div class="k">LP（不对冲）</div><div class="v" :class="summary('unhedged') < 0 ? 'neg' : 'pos'">{{ usd(summary('unhedged')) }}</div><div class="s">本金 {{ usd0(data.params.notional) }}</div></div>
        <div class="card"><div class="k">LP + 永续对冲</div><div class="v" :class="summary('hedged') < 0 ? 'neg' : 'pos'">{{ usd(summary('hedged')) }}</div><div class="s">≈ {{ pct(summary('hedged') / data.params.notional, 1) }} / 30 天</div></div>
      </div>

      <div class="layout">
        <div class="box">
          <div class="pt">净值曲线（30 天，起点 = 本金 {{ usd0(data.params.notional) }}）</div>
          <svg :viewBox="`0 0 ${W} ${H}`" class="chart">
            <line :x1="PAD" :x2="W - PAD" :y1="lines.baseY" :y2="lines.baseY" stroke="#d9d0bd" stroke-dasharray="2 3" />
            <path v-for="l in lines.items" :key="l.key" :d="l.d" fill="none" :stroke="l.color" :stroke-width="l.key === 'hedged' ? 2.6 : 1.8" :stroke-dasharray="l.dash || ''" />
            <text :x="PAD" :y="H - 6" font-size="10" fill="#6b7d70">{{ usd0(lines.lo) }}</text>
            <text :x="PAD" :y="12" font-size="10" fill="#6b7d70">{{ usd0(lines.hi) }}</text>
          </svg>
          <div class="legend">
            <span v-for="l in lines.items" :key="l.key"><i :style="{ background: l.color }"></i>{{ l.name }}</span>
          </div>
        </div>

        <div class="box">
          <div class="pt">钱从哪来、亏在哪（{{ hedgeOn ? '对冲后' : '不对冲' }}）</div>
          <div v-for="p in decomp.parts" :key="p.name" class="brow">
            <div class="bn">{{ p.name }}</div>
            <div class="bt"><div class="bb" :style="barStyle(p.value)"></div></div>
            <div class="bv" :class="p.value < 0 ? 'neg' : 'pos'">{{ usd(p.value) }}</div>
          </div>
          <div class="brow total"><div class="bn">合计盈亏</div><div class="bt"></div><div class="bv" :class="decomp.total < 0 ? 'neg' : 'pos'">{{ usd(decomp.total) }}</div></div>
          <div class="note2">
            看第一行和“永续空头盈亏”：<b>币价跌时 LP 亏、空头赚；币价涨时反过来</b>，两者大致抵消。剩下的才是手续费和资金费，这才是对冲后真正“挣”的部分。
          </div>
        </div>
      </div>

      <div class="box" v-if="fundingCharts.length">
        <div class="pt">对冲的另一半：过去 30 天，做空这个币每天收（或付）多少资金费</div>
        <div class="fgrid">
          <div v-for="c in fundingCharts" :key="c.asset" class="fbox">
            <div class="fhead"><b>{{ c.asset }}</b> · 平均年化 <b :class="(c.mean ?? 0) < 0 ? 'neg' : 'pos'">{{ pct(c.mean, 2) }}</b> · 为正的天数 {{ c.pos }}/{{ c.n }}</div>
            <svg viewBox="0 0 300 90" class="fchart">
              <line x1="0" x2="300" y1="45" y2="45" stroke="#d9d0bd" />
              <rect v-for="b in c.bars" :key="b.i" :x="b.i * 10 + 1" :width="8" :y="b.up ? 45 - b.h : 45" :height="Math.max(b.h, b.none ? 0 : 0.6)" :fill="b.none ? '#d9d0bd' : (b.up ? '#1d6a4f' : '#b4402f')" />
            </svg>
            <div class="note2">{{ c.note }}。绿柱 = 空头那天收钱，红柱 = 付钱；柱子越高，那天年化绝对值越大。</div>
          </div>
        </div>
        <div class="note2">看这张图想一个问题：有的回测说“收益主要靠资金费率”，但如果这些柱子几乎一半红一半绿，<b>对冲留下的收益来自哪里？</b></div>
      </div>

      <div class="box">
        <div class="pt">别人真金白银跑出来的结果，和上面的对照</div>
        <div v-for="b in data.benchmarks" :key="b.who" class="bm"><b>{{ b.who }}</b>：{{ b.what }}</div>
        <div class="note2">
          折合年化：本页手续费水平对应整池口径约 <b>{{ pct((data.fee_apr_equiv ?? 0), 0) }}</b>。{{ data.fee_apr_note }}
        </div>
      </div>

      <div class="box">
        <div class="pt">读这个页面要记住的几件事</div>
        <ul class="cav"><li v-for="c in data.caveats" :key="c">{{ c }}</li></ul>
      </div>
    </template>
  </div>
</template>

<style scoped>
.mech { --paper: #f8f4eb; --ink: #14301f; --ink2: #4c6354; --line: #d9d0bd; --green: #1d6a4f; --lime: #b7e35a; --amber: #c9791f; --red: #b4402f; color: var(--ink); font-size: 14px; line-height: 1.5; padding: 8px 0 30px; }
.serif { font-family: 'Noto Serif SC', 'Songti SC', Georgia, serif; }
.head { display: flex; justify-content: space-between; gap: 24px; align-items: flex-start; margin-bottom: 14px; }
.head > div:first-child { flex: 1 1 auto; min-width: 0; }
h1 { font-size: 30px; line-height: 1.15; margin: 0 0 6px; white-space: nowrap; }
.sub { color: var(--ink2); max-width: none; }
.honest { flex: 0 0 340px; border-left: 3px solid var(--amber); padding: 4px 12px; font-size: 12px; color: var(--ink2); max-width: 340px; background: #fff8ea; }
.err { background: #fff8ea; border: 1px solid #ecd9a8; color: #7a5a14; padding: 10px 14px; border-radius: 10px; margin: 10px 0; }
.box { background: var(--paper); border: 1px solid var(--line); border-radius: 14px; padding: 12px 16px; margin-bottom: 14px; }
.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.lbl { font-size: 12px; color: var(--ink2); }
.chip { border: 1px solid var(--line); background: var(--paper); padding: 5px 13px; border-radius: 999px; cursor: pointer; font-size: 13px; color: var(--ink2); user-select: none; }
.chip.on { background: var(--lime); border-color: #8fbf2f; color: #14301f; font-weight: 600; }
.sel { border: 1px solid var(--line); background: #fffdf8; border-radius: 999px; padding: 6px 12px; color: var(--ink); min-width: 280px; }
.cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }
.card { background: var(--paper); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; }
.card .k { font-size: 12px; color: var(--ink2); } .card .v { font-size: 24px; font-weight: 700; margin-top: 2px; } .card .s { font-size: 12px; color: var(--ink2); }
.neg { color: var(--red); } .pos { color: var(--green); }
.layout { display: grid; grid-template-columns: 1.1fr 1fr; gap: 14px; }
.pt { font-weight: 700; font-size: 13px; margin-bottom: 6px; }
.chart { width: 100%; height: auto; }
.legend { display: flex; gap: 16px; font-size: 12px; color: var(--ink2); } .legend i { display: inline-block; width: 14px; height: 3px; margin-right: 5px; vertical-align: middle; }
.brow { display: grid; grid-template-columns: 200px 1fr 70px; gap: 8px; align-items: center; padding: 4px 0; font-size: 12.5px; border-bottom: 1px dashed var(--line); }
.brow.total { font-weight: 700; border-bottom: 0; border-top: 1px solid var(--line); margin-top: 4px; padding-top: 8px; }
.bt { height: 14px; position: relative; background: linear-gradient(to right, transparent calc(50% - .5px), #d9d0bd calc(50% - .5px), #d9d0bd calc(50% + .5px), transparent calc(50% + .5px)); }
.bb { height: 100%; border-radius: 3px; } .bv { text-align: right; font-variant-numeric: tabular-nums; }
.note2 { font-size: 12px; color: var(--ink2); margin-top: 8px; }
.bm { font-size: 13px; padding: 4px 0; border-bottom: 1px dashed var(--line); } .bm:last-of-type { border: 0; }
.fgrid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 14px; margin-bottom: 6px; }
.fhead { font-size: 13px; margin-bottom: 4px; } .fchart { width: 100%; height: auto; background: #fffdf8; border-radius: 8px; border: 1px solid var(--line); }
.cav { margin: 0; padding-left: 18px; font-size: 12.5px; color: var(--ink2); }
@media (max-width: 1000px) { .layout { grid-template-columns: 1fr; } .cards { grid-template-columns: repeat(2, 1fr); } .head { flex-direction: column; align-items: flex-start; } h1 { white-space: normal; } .honest { flex: none; max-width: none; } .brow { grid-template-columns: 140px 1fr 60px; } }
</style>

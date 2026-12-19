<script setup>
import { apiUrl } from './api.js'
// 期现（现货多头 + 永续空头）：过去 30 天的真实回放，以及"要持有多久才回本"。
// 同一家交易所现货买 + 永续空，赚资金费。不是收益预测。
import { ref, computed, onMounted, watch } from 'vue'

const exchange = ref('okx')
const base = ref('BTC')
const leverage = ref(1)
const fill = ref('taker')
const notional = ref(10000)
const data = ref(null)
const err = ref('')
const loading = ref(false)

const EXS = [{ v: 'okx', label: 'okx（费率已核对）' }]   // gate / bitget 已于 2026-12-15 下线，不再提供选择
const BASES = ['BTC', 'ETH']      // 只有这两个币有三家交易所的历史资金费率；其他币等历史任务扩展后再加
const FILLS = [{ v: 'taker', label: '全吃单（最保守）' }, { v: 'perp_maker', label: '先挂永续，再吃现货' }, { v: 'maker', label: '全挂单（最省）' }]
const LEVS = [1, 2, 3]

const pct = (v, d = 2) => (v === null || v === undefined ? '—' : (v * 100).toFixed(d) + '%')
const usd = (v) => (v === null || v === undefined ? '—' : (v >= 0 ? '+' : '−') + Math.abs(v).toLocaleString('en-US', { maximumFractionDigits: 2 }))
const usd0 = (v) => (v === null || v === undefined ? '—' : '$' + v.toLocaleString('en-US', { maximumFractionDigits: 0 }))

async function load() {
  loading.value = true; err.value = ''
  try {
    const q = `?exchange=${exchange.value}&base=${base.value}&notional=${notional.value}&leverage=${leverage.value}&fill=${fill.value}`
    const d = await fetch(apiUrl('/api/basis') + q).then((x) => x.json())
    if (!d.ok) { data.value = null; err.value = d.error } else { data.value = d }
  } catch (e) {
    err.value = '连不上后端，请确认 “crypto-arb Backend” 窗口还在运行'
  } finally { loading.value = false }
}
onMounted(load)
watch([exchange, base, leverage, fill], load)

// 净值曲线（相对本金）：净值 − 本金，起点 = −开仓费
const W = 560, H = 180, PAD = 30
const line = computed(() => {
  if (!data.value) return null
  const arr = data.value.series.net.map((v) => v - notional.value)
  const lo = Math.min(...arr, 0), hi = Math.max(...arr, 0)
  const x = (i) => PAD + (i / (arr.length - 1)) * (W - PAD * 2)
  const y = (v) => H - PAD - ((v - lo) / (hi - lo || 1)) * (H - PAD * 2)
  return { d: arr.map((v, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' '), zeroY: y(0), lo, hi }
})

// 资金费率小图（每日年化）
const fbars = computed(() => {
  if (!data.value) return []
  const a = data.value.funding.daily_apr
  const mx = Math.max(...a.map((v) => Math.abs(v ?? 0)), 0.01)
  return a.map((v, i) => ({ i, up: (v ?? 0) >= 0, h: (Math.abs(v ?? 0) / mx) * 36, none: v === null || v === undefined }))
})
const fpos = computed(() => (data.value ? data.value.funding.daily_apr.filter((v) => v !== null && v > 0).length : 0))
const fn = computed(() => (data.value ? data.value.funding.daily_apr.filter((v) => v !== null).length : 0))

// "要持有多久才回本"：每天资金费的平均速度，对照一次性成本
const payback = computed(() => {
  if (!data.value) return null
  const p = data.value.params, d = data.value.decomp
  const cost = p.open_cost + (-d.parts[4].value)                   // 开仓费 + 平仓费（估算）
  const daily = d.parts[2].value / Math.max(1, data.value.days - 1)  // 回放期间平均每天的资金费收支
  return { cost, daily, days: daily > 0 ? cost / daily : null }
})

const maxAbs = computed(() => (data.value ? Math.max(...data.value.decomp.parts.map((p) => Math.abs(p.value)), 1) : 1))
const barStyle = (v) => ({
  width: Math.min(50, (Math.abs(v) / maxAbs.value) * 50) + '%',
  background: v >= 0 ? '#1d6a4f' : '#b4402f',
  marginLeft: v >= 0 ? '50%' : (50 - Math.min(50, (Math.abs(v) / maxAbs.value) * 50)) + '%',
})
</script>

<template>
  <div class="bs">
    <div class="head">
      <div>
        <h1 class="serif">期现：现货买、永续空，要拿多久才回本？</h1>
        <div class="sub">
          在同一家交易所<b>买现货、开等量永续空单</b>，价格涨跌两边互相抵消，只剩<b>资金费</b>（收到或付出）。
          成本是一次性的开平仓手续费。这页用过去 30 天的<b>真实日线和真实逐日资金费率</b>回放一遍，看钱从哪来、成本吃掉多少。
          这是机制演示，<b>不是收益预测</b>。
        </div>
      </div>
      <div class="honest">⚠ 过去 30 天的资金费率偏弱（BTC 平均约 2.9% 年化，ETH 不到 1%，且一半的日子为负）。别人的 4.5 年回测里，为正的日子占 83～87%，所以<b>短期亏、长期持有才可能回本</b>是正常的，不要用 30 天下结论。</div>
    </div>

    <div v-if="err" class="err">{{ err }}</div>
    <div v-if="loading" class="err">正在取这家交易所过去 30 天的现货和永续日线……首次要几秒。</div>

    <div class="box">
      <div class="row">
        <span class="lbl">交易所</span>
        <span v-for="e in EXS" :key="e.v" class="chip" :class="{ on: exchange === e.v }" @click="exchange = e.v">{{ e.label }}</span>
      </div>
      <div class="row" style="margin-top: 8px">
        <span class="lbl">币</span>
        <span v-for="b in BASES" :key="b" class="chip" :class="{ on: base === b }" @click="base = b">{{ b }}</span>
        <span class="lbl" style="margin-left: 14px">成交方式</span>
        <span v-for="f in FILLS" :key="f.v" class="chip" :class="{ on: fill === f.v }" @click="fill = f.v">{{ f.label }}</span>
        <span class="lbl" style="margin-left: 14px">杠杆（永续腿）</span>
        <span v-for="l in LEVS" :key="l" class="chip" :class="{ on: leverage === l }" @click="leverage = l">{{ l }} 倍</span>
      </div>
    </div>

    <template v-if="data">
      <div class="cards">
        <div class="card"><div class="k">30 天盈亏（本金 {{ usd0(notional) }}）</div><div class="v" :class="data.summary.pnl < 0 ? 'neg' : 'pos'">{{ usd(data.summary.pnl) }}</div><div class="s">已含开平仓手续费</div></div>
        <div class="card"><div class="k">占用资金回报</div><div class="v" :class="data.summary.ret_on_capital < 0 ? 'neg' : 'pos'">{{ pct(data.summary.ret_on_capital) }}</div><div class="s">占用 {{ usd0(data.params.capital) }}（现货 + 保证金）</div></div>
        <div class="card"><div class="k">资金费收支</div><div class="v" :class="data.decomp.parts[2].value < 0 ? 'neg' : 'pos'">{{ usd(data.decomp.parts[2].value) }}</div><div class="s">平均年化 {{ pct(data.funding.mean_apr) }}</div></div>
        <div class="card"><div class="k">回本</div><div class="v">{{ data.summary.breakeven_day === null ? '没回本' : '第 ' + data.summary.breakeven_day + ' 天' }}</div><div class="s">一次性成本 {{ usd0(payback.cost) }}</div></div>
      </div>

      <div class="layout">
        <div class="box">
          <div class="pt">净值 − 本金（30 天）：起点就是 −开仓费，要靠资金费慢慢爬回 0 以上</div>
          <svg :viewBox="`0 0 ${W} ${H}`" class="chart">
            <line :x1="PAD" :x2="W - PAD" :y1="line.zeroY" :y2="line.zeroY" stroke="#d9d0bd" stroke-dasharray="2 3" />
            <path :d="line.d" fill="none" stroke="#1d6a4f" stroke-width="2.4" />
            <text :x="PAD" :y="H - 6" font-size="10" fill="#6b7d70">{{ usd(line.lo) }}</text>
            <text :x="PAD" :y="12" font-size="10" fill="#6b7d70">{{ usd(line.hi) }}</text>
          </svg>
        </div>
        <div class="box">
          <div class="pt">钱从哪来、亏在哪</div>
          <div v-for="p in data.decomp.parts" :key="p.name" class="brow">
            <div class="bn">{{ p.name }}</div>
            <div class="bt"><div class="bb" :style="barStyle(p.value)"></div></div>
            <div class="bv" :class="p.value < 0 ? 'neg' : 'pos'">{{ usd(p.value) }}</div>
          </div>
          <div class="brow total"><div class="bn">合计盈亏</div><div class="bt"></div><div class="bv" :class="data.decomp.total < 0 ? 'neg' : 'pos'">{{ usd(data.decomp.total) }}</div></div>
          <div class="note2">价格涨跌时，<b>现货盈亏和永续盈亏几乎互相抵消</b>（看前两行），这就是“中性”。剩下的资金费和手续费，才决定你亏还是赚。</div>
        </div>
      </div>

      <div class="box">
        <div class="pt">要持有多久才回本？</div>
        <div class="note2" style="font-size: 13px; color: #14301f">
          一次性成本 <b>{{ usd0(payback.cost) }}</b>（开仓 + 平仓估算）。过去 30 天资金费平均每天 <b :class="payback.daily < 0 ? 'neg' : 'pos'">{{ usd(payback.daily) }}</b>。
          <template v-if="payback.days">按这个速度要持有约 <b>{{ payback.days.toFixed(0) }} 天</b>才回本。</template>
          <template v-else><b class="neg">这 30 天资金费是净付出，永远回不了本。</b></template>
        </div>
        <div class="pt" style="margin-top: 10px">过去 30 天每天的资金费年化（三家交易所中位数）：为正 {{ fpos }}/{{ fn }} 天</div>
        <svg viewBox="0 0 300 80" class="fchart">
          <line x1="0" x2="300" y1="40" y2="40" stroke="#d9d0bd" />
          <rect v-for="b in fbars" :key="b.i" :x="b.i * 10 + 1" :width="8" :y="b.up ? 40 - b.h : 40" :height="Math.max(b.h, b.none ? 0 : 0.6)" :fill="b.none ? '#d9d0bd' : (b.up ? '#1d6a4f' : '#b4402f')" />
        </svg>
        <div class="note2">{{ data.funding.note }}。绿柱 = 空头那天收钱，红柱 = 付钱。</div>
      </div>

      <div class="box">
        <div class="pt">读这个页面要记住的几件事</div>
        <ul class="cav"><li v-for="c in data.caveats" :key="c">{{ c }}</li></ul>
      </div>
    </template>
  </div>
</template>

<style scoped>
.bs { --paper: #f8f4eb; --ink: #14301f; --ink2: #4c6354; --line: #d9d0bd; --green: #1d6a4f; --lime: #b7e35a; --amber: #c9791f; --red: #b4402f; color: var(--ink); font-size: 14px; line-height: 1.5; padding: 8px 0 30px; }
.serif { font-family: 'Noto Serif SC', 'Songti SC', Georgia, serif; }
.head { display: flex; justify-content: space-between; gap: 24px; align-items: flex-end; margin-bottom: 14px; }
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
.cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }
.card { background: var(--paper); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; }
.card .k { font-size: 12px; color: var(--ink2); } .card .v { font-size: 24px; font-weight: 700; margin-top: 2px; } .card .s { font-size: 12px; color: var(--ink2); }
.neg { color: var(--red); } .pos { color: var(--green); }
.layout { display: grid; grid-template-columns: 1.1fr 1fr; gap: 14px; }
.pt { font-weight: 700; font-size: 13px; margin-bottom: 6px; }
.chart { width: 100%; height: auto; }
.fchart { width: 100%; height: auto; background: #fffdf8; border-radius: 8px; border: 1px solid var(--line); }
.brow { display: grid; grid-template-columns: 150px 1fr 80px; gap: 8px; align-items: center; padding: 4px 0; font-size: 12.5px; border-bottom: 1px dashed var(--line); }
.brow.total { font-weight: 700; border-bottom: 0; border-top: 1px solid var(--line); margin-top: 4px; padding-top: 8px; }
.bt { height: 14px; position: relative; background: linear-gradient(to right, transparent calc(50% - .5px), #d9d0bd calc(50% - .5px), #d9d0bd calc(50% + .5px), transparent calc(50% + .5px)); }
.bb { height: 100%; border-radius: 3px; } .bv { text-align: right; font-variant-numeric: tabular-nums; }
.note2 { font-size: 12px; color: var(--ink2); margin-top: 8px; }
.cav { margin: 0; padding-left: 18px; font-size: 12.5px; color: var(--ink2); }
@media (max-width: 1000px) { .layout { grid-template-columns: 1fr; } .cards { grid-template-columns: repeat(2, 1fr); } .head { flex-direction: column; align-items: flex-start; } h1 { white-space: normal; } .honest { flex: none; max-width: none; } }
</style>

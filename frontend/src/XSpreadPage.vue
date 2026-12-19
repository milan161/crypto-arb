<script setup>
import { apiUrl, poll } from './api.js'
// 跨所价差（第 5 页，2026-12-19）：币安 USDC 永续 × Hyperliquid 永续
// 两条永续腿、一空一多，不涉及现货（同 USDC 抵押）。当前榜 + SQLite 历史持续性。
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'

const data = ref(null)
const points = ref([])
const selected = ref('')
const hours = ref(24)
const error = ref('')

const WINDOWS = [
  { v: 6, label: '近 6 小时' },
  { v: 24, label: '近 24 小时' },
  { v: 72, label: '近 72 小时' },
  { v: 0, label: '全部历史' },
]
const EX_LABEL = { binance_usdc: '币安 USDC', hyperliquid: 'Hyperliquid' }

const pct = (v, d = 2) => (v === null || v === undefined ? '—' : (v * 100).toFixed(d) + '%')
const money = (v) => (v === null || v === undefined ? '—' : v >= 1e8 ? '$' + (v / 1e8).toFixed(2) + ' 亿' : v >= 1e4 ? '$' + (v / 1e4).toFixed(0) + ' 万' : '$' + Math.round(v))
const hm = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false }) : '—')
const hmFull = (ts) => (ts ? new Date(ts * 1000).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }) : '—')
const sideText = (r) => `空 ${EX_LABEL[r.short_ex] || r.short_ex} · 多 ${EX_LABEL[r.long_ex] || r.long_ex}`

let stopPoll
onMounted(() => { stopPoll = poll(load, { dev: 30000, prod: 60000 }) })
onBeforeUnmount(() => stopPoll && stopPoll())
watch(hours, load)

async function loadSeries() {
  if (!selected.value) { points.value = []; return }
  try {
    const q = `?base=${encodeURIComponent(selected.value)}` + (hours.value ? `&hours=${hours.value}` : '')
    const d = await fetch(apiUrl('/api/xspread_history') + q).then((x) => x.json())
    if (d.ok) points.value = d.points || []
  } catch (e) { /* 保留上一次 */ }
}

async function load() {
  try {
    const q = hours.value ? `?hours=${hours.value}` : ''
    const d = await fetch(apiUrl('/api/xspread') + q).then((x) => x.json())
    data.value = d
    error.value = ''
    const cur = d.rows || []
    const hist = (d.history && d.history.bases) || []
    const has = selected.value && (cur.some((r) => r.base === selected.value) || hist.some((r) => r.base === selected.value))
    if (!has) selected.value = (cur[0] && cur[0].base) || (hist[0] && hist[0].base) || ''
    await loadSeries()
  } catch (e) {
    error.value = '连不上后端，请确认 “crypto-arb Backend” 窗口还在运行'
  }
}

async function pick(base) {
  selected.value = base
  await loadSeries()
}

const histSelected = computed(() => {
  const h = data.value && data.value.history && data.value.history.bases
  if (!h) return null
  return h.find((x) => x.base === selected.value) || null
})

const chart = computed(() => {
  const pts = points.value || []
  const n = pts.length
  if (!n) return null
  const W = 640, H = 220, L = 56, R = 14, T = 14, B = 28
  const vals = pts.map((p) => p.net_taker).filter((v) => v !== null && v !== undefined)
  const histVals = pts.map((p) => p.gross_apr).filter((v) => v !== null && v !== undefined)
  if (!vals.length) return { W, H, empty: true, n }
  const all = vals.concat(histVals)
  let lo = Math.min(0, ...all), hi = Math.max(0, ...all)
  if (hi === lo) { hi = lo + 0.01 }
  const pad = (hi - lo) * 0.12
  lo -= pad; hi += pad
  const x = (i) => (n === 1 ? L + (W - L - R) / 2 : L + (i / (n - 1)) * (W - L - R))
  const y = (v) => H - B - ((v - lo) / (hi - lo || 1)) * (H - T - B)
  const segments = []
  let cur = []
  pts.forEach((p, i) => {
    if (p.net_taker === null || p.net_taker === undefined) { if (cur.length) { segments.push(cur.join(' ')); cur = [] } return }
    cur.push(`${cur.length ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.net_taker).toFixed(1)}`)
  })
  if (cur.length) segments.push(cur.join(' '))
  const dots = []
  pts.forEach((p, i) => {
    if (p.net_taker === null || p.net_taker === undefined) return
    dots.push({ cx: x(i), cy: y(p.net_taker), ts: p.ts, v: p.net_taker, g: p.gross_apr, short_ex: p.short_ex, long_ex: p.long_ex })
  })
  const ticks = [hi, 0, lo].map((v) => ({ v, y: y(v) }))
  return { W, H, L, R, T, B, n, lo, hi, segments, dots, ticks, zeroY: y(0),
           x0: pts[0] && pts[0].ts, x1: pts[n - 1] && pts[n - 1].ts }
})
</script>

<template>
  <div class="xs">
    <div class="head">
      <div>
        <h1 class="serif">跨所价差：币安 USDC 永续 × Hyperliquid 永续</h1>
        <div class="sub">
          两条<b>永续</b>腿、一空一多：做空费率高的一边、做多费率低的一边，不涉及现货，两边都是 <b>USDC 抵押</b>。
          毛年化差扣掉 4 笔永续手续费（按 30 天摊）就是净年化。下面是<b>当前榜</b>和 SQLite 里攒下来的<b>历史持续性</b>。
        </div>
      </div>
      <div class="honest">
        ⚠ 本页历史数据从 <b>2026-12-19 15:01</b> 才开始进库，样本很短；跨所价差对瞬时快照<b>非常敏感</b>，现在看着高不等于能持续吃到。这不是收益预测，也不构成投资建议。
      </div>
    </div>

    <div v-if="error" class="err">{{ error }}</div>

    <div class="chips">
      <span class="lbl">历史统计窗口</span>
      <span v-for="w in WINDOWS" :key="w.v" class="chip" :class="{ on: hours === w.v }" @click="hours = w.v">{{ w.label }}</span>
      <span v-if="data && data.history" class="lbl" style="margin-left: 10px">
        历史样本 {{ data.history.rounds }} 轮 · {{ hm(data.history.first_ts) }} → {{ hm(data.history.last_ts) }}（约 {{ data.history.span_hours }} 小时）
      </span>
    </div>

    <template v-if="data">
      <div class="cards">
        <div class="card"><div class="k">当前上榜</div><div class="v">{{ data.rows.length }}</div><div class="s">两边都非默认、成交额达标</div></div>
        <div class="card"><div class="k">两家都有这个永续</div><div class="v">{{ data.stats.both ?? '—' }}</div><div class="s">币安 USDC 与 Hyperliquid</div></div>
        <div class="card"><div class="k">默认基准费率淘汰</div><div class="v">{{ data.stats.dropped_default ?? '—' }}</div><div class="s">至少一边是固定利息，不算机会</div></div>
        <div class="card"><div class="k">成交额不足淘汰</div><div class="v">{{ data.stats.dropped_vlm ?? '—' }}</div><div class="s">两边 24h 成交额都需 ≥ {{ money(data.params.min_vlm_usd) }}</div></div>
      </div>

      <div class="box">
        <div class="pt">规则与手续费口径</div>
        <div class="rule">
          ① 只比 <b>币安 USDC 永续</b> 和 <b>Hyperliquid 永续</b>（同为 USDC 抵押，口径一致）；② 两边任一为<b>默认基准费率</b>（固定利息，不是多空供需）就不上榜；
          ③ 两边 24h 成交额都需 ≥ {{ money(data.params.min_vlm_usd) }}；④ <b>毛年化差</b> = 高腿年化 − 低腿年化；⑤ <b>净年化</b> = 毛年化差 − 4 笔永续手续费摊到 {{ data.params.hold_days }} 天。
          费率：Hyperliquid 吃单 {{ data.params.fees.hyperliquid.perp_pct }}% / 挂单 {{ data.params.fees.hyperliquid.perp_maker_pct }}%（基础档，未计折扣）；币安 USDC 永续吃单 {{ data.params.fees.binance_usdc.perp_pct }}% / 挂单 {{ data.params.fees.binance_usdc.perp_maker_pct }}%（公开普通档，⚠未核对你的账户）。
        </div>
      </div>

      <div class="box">
        <div class="pt">当前榜（{{ data.at ? '最近一轮 ' + data.at : '等待新一轮' }}）</div>
        <table v-if="data.rows.length">
          <thead>
            <tr>
              <th>币种</th><th>方向</th><th>毛年化差</th><th>净年化（吃单）</th><th>净年化（挂单）</th>
              <th>回本天数</th><th>两边最小日成交额</th><th>币安 USDC</th><th>Hyperliquid</th><th>持续性（当前窗口）</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in data.rows" :key="r.base" :class="{ sel: selected === r.base }" @click="pick(r.base)">
              <td class="b">{{ r.base }}</td>
              <td>{{ sideText(r) }}</td>
              <td>{{ pct(r.gross_apr) }}</td>
              <td><span class="big" :class="(r.net_taker ?? 0) < 0 ? 'neg' : 'pos'">{{ pct(r.net_taker) }}</span></td>
              <td>{{ pct(r.net_maker) }}</td>
              <td>{{ r.breakeven_days === null || r.breakeven_days === undefined ? '—' : r.breakeven_days.toFixed(1) }}</td>
              <td>{{ money(r.vlm_min) }}</td>
              <td>{{ pct(r.bn_apr) }}</td>
              <td>{{ pct(r.hl_apr) }}</td>
              <td class="sm">
                <template v-if="r.hist">上榜 {{ r.hist.rounds }}/{{ data.history.rounds }} 轮（{{ pct(r.hist.appear_pct, 0) }}）· 均 {{ pct(r.hist.avg_net_taker) }}</template>
                <template v-else>—</template>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-else class="empty">当前没有符合条件的币（两边都不是默认基准费率、成交额达标后为空）。</div>
        <div class="note2">点任意一行，下面显示这个币每一轮的净年化走势。净年化两档：吃单 = 两条腿都吃单；挂单 = 两条腿都挂单（可能不成交）。</div>
      </div>

      <div class="layout">
        <div class="box">
          <div class="pt">{{ selected || '—' }} 跨所价差历史（{{ WINDOWS.find((w) => w.v === hours)?.label }}）</div>
          <div v-if="histSelected" class="note2" style="margin-top: 0; margin-bottom: 6px">
            上榜 {{ histSelected.rounds }}/{{ data.history.rounds }} 轮（{{ pct(histSelected.appear_pct, 0) }}）·
            平均净年化（吃单）<b :class="(histSelected.avg_net_taker ?? 0) < 0 ? 'neg' : 'pos'">{{ pct(histSelected.avg_net_taker) }}</b> ·
            最高 {{ pct(histSelected.max_net_taker) }} / 最低 {{ pct(histSelected.min_net_taker) }} ·
            净年化为正 {{ pct(histSelected.pos_share, 0) }} 的轮次
          </div>
          <svg v-if="chart && !chart.empty" :viewBox="`0 0 ${chart.W} ${chart.H}`" class="chart">
            <line v-for="t in chart.ticks" :key="t.v" :x1="chart.L" :x2="chart.W - chart.R" :y1="t.y" :y2="t.y"
                  :stroke="t.v === 0 ? '#b9ad94' : '#e4dcc9'" :stroke-dasharray="t.v === 0 ? '' : '2 3'" />
            <text v-for="t in chart.ticks" :key="'lab' + t.v" :x="chart.L - 6" :y="t.y + 3" text-anchor="end" font-size="10" fill="#6b7d70">{{ (t.v * 100).toFixed(1) }}%</text>
            <path v-for="(d, i) in chart.segments" :key="i" :d="d" fill="none" stroke="#1d6a4f" stroke-width="2" />
            <circle v-for="(p, i) in chart.dots" :key="'c' + i" :cx="p.cx" :cy="p.cy" r="2.4" fill="#1d6a4f">
              <title>{{ hm(p.ts) }} 净 {{ pct(p.v) }} ｜ 毛 {{ pct(p.g) }} ｜ {{ sideText(p) }}</title>
            </circle>
            <text :x="chart.L" :y="chart.H - 8" font-size="10" fill="#6b7d70">{{ hm(chart.x0) }}</text>
            <text :x="chart.W - chart.R" :y="chart.H - 8" font-size="10" fill="#6b7d70" text-anchor="end">{{ hm(chart.x1) }}</text>
          </svg>
          <div v-else class="empty">这个币在所选窗口内没有上榜记录（或者那一轮缺数据）。</div>
          <div v-if="chart && !chart.empty" class="note2">折线是每轮<b>净年化（吃单）</b>；点圆点看当轮毛年化与方向。中间断开 = 那一轮没上榜（可能变成默认值、成交额不足或一方缺数据）。</div>
        </div>
        <div class="box">
          <div class="pt">读这页要记住</div>
          <ul class="cav">
            <li><b>不是无风险套利</b>：两条都是永续，一边做空、一边做多，价格波动两边抵消一部分，但仍有基差、爆仓、费率为负、交易所/链上合约风险。</li>
            <li><b>为什么两边都不能是默认费率</b>：默认是固定基准利息，不是真实多空供需；拿默认值算价差会制造假机会（当前大部分币被这一条淘汰）。</li>
            <li><b>持续性怎么读</b>：在榜占比 = 在榜轮数 ÷ 窗口总轮数；平均净年化比单轮高低更重要。只有 2~3 小时数据说明不了长期，先观察几天。</li>
            <li><b>手续费未核对</b>：币安 USDC 永续用公开普通档，你的 VIP/折扣可能不同；Hyperliquid 基础档未计成交量折扣或质押折扣。</li>
            <li>数据每轮资金费率循环（约 2 分钟）落库一次；不是收益预测，不构成投资建议。</li>
          </ul>
        </div>
      </div>

      <div class="box">
        <div class="pt">窗口内上过榜的币（含当前不在榜）</div>
        <table v-if="data.history && data.history.bases.length">
          <thead>
            <tr>
              <th>币种</th><th>在榜轮数 / 总轮数</th><th>在榜占比</th><th>平均净年化（吃单）</th><th>最高 / 最低净年化</th>
              <th>净年化为正的轮次占比</th><th>首次 → 最近</th><th>当前在榜</th><th>最近方向</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="h in data.history.bases" :key="h.base" :class="{ sel: selected === h.base }" @click="pick(h.base)">
              <td class="b">{{ h.base }}</td>
              <td>{{ h.rounds }} / {{ data.history.rounds }}</td>
              <td>{{ pct(h.appear_pct, 0) }}</td>
              <td><span :class="(h.avg_net_taker ?? 0) < 0 ? 'neg' : 'pos'">{{ pct(h.avg_net_taker) }}</span></td>
              <td>{{ pct(h.max_net_taker) }} / {{ pct(h.min_net_taker) }}</td>
              <td>{{ pct(h.pos_share, 0) }}</td>
              <td class="sm">{{ hm(h.first_ts) }} → {{ hm(h.last_ts) }}</td>
              <td><span class="tag" :class="h.in_current ? 'on' : ''">{{ h.in_current ? '在榜' : '不在榜' }}</span></td>
              <td class="sm">{{ h.last ? sideText(h.last) : '—' }}</td>
            </tr>
          </tbody>
        </table>
        <div v-else class="empty">窗口内还没有历史记录。</div>
        <div class="note2">"不在榜"不是没有这个币，而是最近一轮被规则淘汰（默认值 / 成交额 / 缺一边）；点任意一行可切换上面的走势图。</div>
      </div>
    </template>

    <div v-if="!data && !error" class="empty">正在加载跨所价差数据…</div>
  </div>
</template>

<style scoped>
.xs { --paper: #f8f4eb; --ink: #14301f; --ink2: #4c6354; --line: #d9d0bd; --green: #1d6a4f; --lime: #b7e35a; --amber: #c9791f; --red: #b4402f; color: var(--ink); font-size: 14px; line-height: 1.5; padding: 8px 0 30px; }
.serif { font-family: 'Noto Serif SC', 'Songti SC', Georgia, serif; }
.head { display: flex; justify-content: space-between; gap: 24px; align-items: flex-start; margin-bottom: 14px; }
.head > div:first-child { flex: 1 1 auto; min-width: 0; }
h1 { font-size: 28px; line-height: 1.15; margin: 0 0 6px; white-space: nowrap; }
.sub { color: var(--ink2); max-width: none; }
.honest { flex: 0 0 340px; border-left: 3px solid var(--amber); padding: 4px 12px; font-size: 12px; color: var(--ink2); max-width: 340px; background: #fff8ea; }
.err { background: #fff8ea; border: 1px solid #ecd9a8; color: #7a5a14; padding: 10px 14px; border-radius: 10px; margin: 10px 0; }
.chips { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 10px 0 12px; }
.lbl { font-size: 12px; color: var(--ink2); }
.chip { border: 1px solid var(--line); background: var(--paper); padding: 5px 13px; border-radius: 999px; cursor: pointer; font-size: 13px; color: var(--ink2); user-select: none; }
.chip.on { background: var(--lime); border-color: #8fbf2f; color: #14301f; font-weight: 600; }
.box { background: var(--paper); border: 1px solid var(--line); border-radius: 14px; padding: 12px 16px; margin-bottom: 14px; overflow-x: auto; }
.cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }
.card { background: var(--paper); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; }
.card .k { font-size: 12px; color: var(--ink2); } .card .v { font-size: 24px; font-weight: 700; margin-top: 2px; } .card .s { font-size: 12px; color: var(--ink2); }
.pt { font-weight: 700; font-size: 13px; margin-bottom: 6px; }
.rule { font-size: 12.5px; color: var(--ink2); line-height: 1.7; }
table { width: 100%; border-collapse: separate; border-spacing: 0 6px; }
th { font-size: 12px; color: var(--ink2); font-weight: 600; text-align: right; padding: 0 8px 4px; white-space: nowrap; }
th:first-child, th:nth-child(2) { text-align: left; }
td { background: #fffdf8; padding: 8px 8px; text-align: right; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); cursor: pointer; font-size: 12.5px; white-space: nowrap; }
td:first-child { text-align: left; border-left: 1px solid var(--line); border-radius: 10px 0 0 10px; }
td:last-child { border-right: 1px solid var(--line); border-radius: 0 10px 10px 0; }
td.b { font-weight: 700; font-size: 13px; }
tr.sel td { background: #e6f1d3; border-color: #bfd89a; }
.big { font-size: 13.5px; font-weight: 700; }
.sm { font-size: 11.5px; color: var(--ink2); }
.neg { color: var(--red); } .pos { color: var(--green); }
.tag { display: inline-block; font-size: 11px; padding: 1px 8px; border-radius: 999px; background: #e7dfcc; color: var(--ink2); }
.tag.on { background: #d9ecd0; color: var(--green); font-weight: 600; }
.note2 { font-size: 12px; color: var(--ink2); margin-top: 8px; }
.empty { font-size: 12.5px; color: var(--ink2); padding: 8px 0; }
.layout { display: grid; grid-template-columns: 1.15fr 1fr; gap: 14px; align-items: start; margin-bottom: 14px; }
.layout .box { margin-bottom: 0; }
.chart { width: 100%; height: auto; background: #fffdf8; border-radius: 8px; border: 1px solid var(--line); }
.cav { margin: 0; padding-left: 18px; font-size: 12.5px; color: var(--ink2); line-height: 1.75; }
@media (max-width: 1000px) { .head { flex-direction: column; align-items: flex-start; } h1 { white-space: normal; } .honest { flex: none; max-width: none; } .layout { grid-template-columns: 1fr; } .cards { grid-template-columns: repeat(2, 1fr); } }
</style>

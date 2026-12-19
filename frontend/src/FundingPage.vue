<script setup>
import { apiUrl, poll } from './api.js'
import { ref, computed, onMounted, onBeforeUnmount, h } from 'vue'
import {
  NCard, NDataTable, NGrid, NGi, NStatistic, NTag, NSpace, NAlert, NText,
  NSwitch, NSelect, NTooltip, NInput, NInputNumber,
} from 'naive-ui'
import { use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent } from 'echarts/components'
import VChart from 'vue-echarts'

use([CanvasRenderer, LineChart, GridComponent, TooltipComponent, LegendComponent])

const data = ref(null)
const history = ref([])
const selected = ref('BTC')
const error = ref('')
const onlyPositive = ref(false)
const minVenues = ref(1)
const showUnknown = ref(true)
const keyword = ref('')

// ---- 可调参数：改了以后，净年化和回本天数立刻按新参数重算（公式与后端一致）----
const holdDays = ref(30)        // 假设持有多少天，用来摊销开平仓成本
const feeSpot = ref(null)       // 现货手续费覆盖值（%）；留空 = 用各交易所自己的费率
const feePerp = ref(null)       // 永续手续费覆盖值（%）；留空 = 用各交易所自己的费率
const fillMode = ref('perp_maker')   // 成交方式，默认"先挂永续，再吃现货"
const FILL = {
  taker:      { spot: 'taker', perp: 'taker' },
  perp_maker: { spot: 'taker', perp: 'maker' },
  spot_maker: { spot: 'maker', perp: 'taker' },
  maker:      { spot: 'maker', perp: 'maker' },
}
const fillOptions = [
  { label: '全吃单（最保守）', value: 'taker' },
  { label: '先挂永续，再吃现货', value: 'perp_maker' },
  { label: '先挂现货，再吃永续', value: 'spot_maker' },
  { label: '全挂单（最省，可能不成交）', value: 'maker' },
]
const EX_NAME = { binance: '币安 USDT', binance_usdc: '币安 USDC', hyperliquid: 'Hyperliquid', okx: 'OKX' }
const feeTable = computed(() => (data.value && data.value.params.fees) || {})
const FALLBACK = { spot_pct: 0.10, perp_pct: 0.05, spot_maker_pct: null, perp_maker_pct: null, verified: false }
const feesOf = (ex) => (data.value && data.value.params.fees && data.value.params.fees[ex]) || FALLBACK
// 某一条腿实际用的费率（%）。选了挂单但该所没有核对过挂单费率，就退回吃单
const legPct = (ex, leg) => {
  const f = feesOf(ex)
  const wantMaker = FILL[fillMode.value][leg] === 'maker'
  const maker = leg === 'spot' ? f.spot_maker_pct : f.perp_maker_pct
  const taker = leg === 'spot' ? f.spot_pct : f.perp_pct
  return wantMaker && maker !== null && maker !== undefined ? maker : taker
}
const fellBack = (ex) => {
  const f = feesOf(ex)
  return (FILL[fillMode.value].spot === 'maker' && (f.spot_maker_pct === null || f.spot_maker_pct === undefined)) ||
         (FILL[fillMode.value].perp === 'maker' && (f.perp_maker_pct === null || f.perp_maker_pct === undefined))
}
const spotPctOf = (b) => (feeSpot.value !== null && feeSpot.value !== undefined ? feeSpot.value : legPct(b.carry_ex, 'spot'))
const perpPctOf = (b) => (feePerp.value !== null && feePerp.value !== undefined ? feePerp.value : legPct(b.carry_ex, 'perp'))
// 开平仓成本（小数）= 现货买卖各一次 + 永续开平各一次
const costOf = (b) => (2 * spotPctOf(b) + 2 * perpPctOf(b)) / 100
const annualOf = (b) => (costOf(b) / Math.max(holdDays.value, 0.01)) * 365
const netOf = (b) => (b.carry_apr === null || b.carry_apr === undefined ? null : Math.abs(b.carry_apr) - annualOf(b))
const breakevenOf = (b) => {
  if (b.carry_apr === null || b.carry_apr === undefined) return null
  const daily = Math.abs(b.carry_apr) / 365
  return daily <= 1e-9 ? null : costOf(b) / daily
}
// —— 进场结论：规则与后端 core/funding.py 的 verdict_of 一致，但净年化/回本用的是你"我的参数"，所以改参数结论会跟着变 ——
const V_BE_DO = 15        // 回本 ≤ 15 天才算"可做"
const V_BE_MAX = 30       // 回本 > 30 天一律"不做"
const V_MIN_VLM = 2e7     // 做期现那家日成交额 ≥ 2000 万美元，否则降一档（okx 不提供成交额：不判薄，只注明未知）
const VERDICT_LABEL = { do: '可做', careful: '小心', wait: '先等', no: '不做' }
const VERDICT_TYPE = { do: 'success', careful: 'warning', wait: 'info', no: 'default' }
const VERDICT_ORDER = { do: 0, careful: 1, wait: 2, no: 3 }
const verdictOf = (b) => {
  if (!b.carry_ex) return { k: 'no', why: b.reason || '做不了期现' }
  if (b.carry_abnormal) return { k: 'no', why: '费率异常（年化超过 200%），多半是小币或特殊合约，不碰' }
  const net = netOf(b), be = breakevenOf(b)
  if (net === null || net <= 0) return { k: 'no', why: '扣完开平仓成本后净年化不为正' }
  if (be === null || be > V_BE_MAX) return { k: 'no', why: `回本要 ${be === null ? '?' : Math.round(be)} 天，超过 ${V_BE_MAX} 天，费率稍一变就亏` }
  if (b.single_source) return { k: 'wait', why: '只有一家给出真实费率，没有第二家印证，先观察' }
  const v = b.venues && b.venues[b.carry_ex]
  const vlm = v ? v.vlm_usd : null
  const why = []
  let k = 'do'
  if (be > V_BE_DO) { k = 'careful'; why.push(`回本 ${Math.round(be)} 天偏长`) }
  if (vlm !== null && vlm !== undefined && vlm < V_MIN_VLM) { k = 'careful'; why.push(`日成交额只有 ${Math.round(vlm / 1e6)} 百万美元，盘口偏薄`) }
  if (b.win && b.win.spike) { k = 'careful'; why.push('当前费率明显高于近期水平（尖峰），可能是一过性') }
  // 过去约 30 天的实际结算记录（后端从币安公开历史接口取，目前只有"做期现在币安"的币有）
  const hs = b.hist
  if (hs) {
    if (hs.pos_share < 0.6) { k = 'careful'; why.push(`过去 ${Math.round(hs.days)} 天只有 ${Math.round(hs.pos_share * 100)}% 的结算费率为正，不是常态`) }
    if (hs.vs_now !== null && hs.vs_now !== undefined && hs.vs_now > 0.15) { k = 'careful'; why.push(`现在比过去 ${Math.round(hs.days)} 天的中位数（${(hs.med_apr * 100).toFixed(1)}%）高 ${Math.round(hs.vs_now * 100)} 个点，可能回落`) }
    if (hs.med_apr <= 0) { k = 'careful'; why.push(`过去 ${Math.round(hs.days)} 天的中位费率年化 ${(hs.med_apr * 100).toFixed(1)}%，长期是付钱的`) }
  }
  if (k === 'do') return { k, why: `回本 ${Math.round(be)} 天，有第二家印证` + (vlm === null || vlm === undefined ? '，成交额未知（该所不提供）' : '，成交额够') + (hs ? `；过去 ${Math.round(hs.days)} 天中位 ${(hs.med_apr * 100).toFixed(1)}%、${Math.round(hs.pos_share * 100)}% 的结算为正` : '') }
  return { k, why: why.join('；') }
}
const tableH = ref(Math.max(420, (typeof window !== 'undefined' ? window.innerHeight : 900) - 340))
const onResize = () => { tableH.value = Math.max(420, window.innerHeight - 340) }
const onlyMajor = ref(true)       // 默认只看主流币，避免一打开就是几百个小币
const onlyDoable = ref(false)     // 只看"能做期现"的
const hlMinVlm = ref(1_000_000)   // Hyperliquid 日成交额门槛（美元）。只作用于"有 HL 数据"的币；0 = 不过滤
const VLM_OPTIONS = [
  { label: 'HL 不限成交额', value: 0 },
  { label: 'HL 日成交额 ≥ 10 万', value: 100_000 },
  { label: 'HL 日成交额 ≥ 100 万', value: 1_000_000 },
  { label: 'HL 日成交额 ≥ 1000 万', value: 10_000_000 },
]
const usdShort = (v) => (v === null || v === undefined ? '—' : v >= 1e8 ? (v / 1e8).toFixed(1) + ' 亿' : v >= 1e4 ? (v / 1e4).toFixed(0) + ' 万' : Math.round(v).toString())

// 主流币清单（可按需增减）。搜索框有输入时，会忽略这个开关，直接在全部币里搜。
const MAJORS = new Set([
  'BTC', 'ETH', 'BNB', 'SOL', 'XRP', 'DOGE', 'ADA', 'TRX', 'LINK', 'AVAX', 'DOT', 'LTC',
  'BCH', 'ATOM', 'UNI', 'NEAR', 'APT', 'ARB', 'OP', 'SUI', 'AAVE', 'FIL', 'ETC', 'HYPE', 'TON', 'ENA',
])

// 期现行是否"可信"：费率年化没有超过 200%，且至少有两家 CEX 能互相印证。不可信的行仍然显示，但排到后面，也不参与"当前净年化最高"
const carryTrusted = (b) => !b.carry_abnormal && !b.single_source
// 选中币的多时间窗平均年化（后端按每 2 分钟一点算；服务每天 04:00 重启后从零累积，所以凌晨窗口常常不满）
const selRow = computed(() => (data.value ? data.value.board.find((b) => b.base === selected.value) : null))
const WIN_LABEL = { h1: '近 1 小时', h4: '近 4 小时', h24: '近 24 小时' }
const winText = (w) => {
  if (!w) return '—'
  if (!w.full) return `数据不足（已有 ${w.n} 个点，约 ${w.n * 2} 分钟）`
  return apr(w.avg)
}
const hlThin = (b) => hlMinVlm.value > 0 && b.hl_vlm_usd !== null && b.hl_vlm_usd !== undefined && b.hl_vlm_usd < hlMinVlm.value
const ageText = (sec) => (sec && sec > 0 ? ` · ${Math.max(1, Math.round(sec / 60))}分前` : '')
// 下次结算：next_ts 是毫秒时间戳。过去的时间（数据取得早、或后端暂停）不能显示成负数，标"已过期"
const nextText = (ts) => {
  if (!ts) return '下次结算：该所未提供'
  const diff = ts - Date.now()
  const clock = new Date(ts).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  if (diff < 0) return `下次结算：${clock}（已过，等下一轮刷新）`
  const m = Math.round(diff / 60000)
  return `下次结算：${clock}（还有 ${m >= 60 ? Math.floor(m / 60) + ' 小时 ' + (m % 60) + ' 分' : m + ' 分钟'}）`
}
const apr = (v, d = 2) => (v === null || v === undefined ? '-' : (v * 100).toFixed(d) + '%')
const sign = (v) => (v === null || v === undefined ? '' : v > 0 ? 'success' : v < 0 ? 'error' : 'default')

async function load() {
  try {
    const q = `?min_venues=${minVenues.value}&only_positive=${onlyPositive.value}`
    const [d, hs] = await Promise.all([
      fetch(apiUrl('/api/funding') + q).then((x) => x.json()),
      fetch(apiUrl('/api/funding_history?base=') + encodeURIComponent(selected.value)).then((x) => x.json()),
    ])
    data.value = d
    history.value = hs
    error.value = ''
  } catch (e) {
    error.value = '连不上后端，请确认 “crypto-arb Backend” 窗口还在运行'
  }
}

let stopPoll
onMounted(() => { stopPoll = poll(load, { dev: 10000, prod: 60000 }); window.addEventListener('resize', onResize) })
onBeforeUnmount(() => { stopPoll && stopPoll(); window.removeEventListener('resize', onResize) })

const exchanges = computed(() => (data.value ? data.value.params.exchanges : []))
const rows = computed(() => {
  if (!data.value) return []
  let list = data.value.board
  const kw = keyword.value.trim().toUpperCase()
  if (kw) {
    list = list.filter((b) => b.base.toUpperCase().includes(kw))     // 有搜索词：在全部币里搜
  } else if (onlyMajor.value) {
    list = list.filter((b) => MAJORS.has(b.base))
  }
  if (onlyDoable.value) list = list.filter((b) => b.carry_apr !== null && b.carry_apr !== undefined)
  if (!showUnknown.value) list = list.filter((b) => !b.any_unknown_interval)
  // 排序：先按结论档位（可做 → 小心 → 先等 → 不做）；同档内，能做期现的按重算后的净年化，不能做期现的按排除默认值/异常值后的跨所年化差
  return [...list].sort((a, b) => {
    const va = VERDICT_ORDER[verdictOf(a).k], vb = VERDICT_ORDER[verdictOf(b).k]
    if (va !== vb) return va - vb
    const na = netOf(a), nb = netOf(b)
    if (na !== null && nb !== null) return nb - na
    if (na !== null) return -1
    if (nb !== null) return 1
    return (b.spread_real ?? -Infinity) - (a.spread_real ?? -Infinity)
  })
})

const columns = computed(() => {
  const EX_LABEL = { binance: '币安 USDT', binance_usdc: '币安 USDC', hyperliquid: 'Hyperliquid', okx: 'OKX' }
  const exCols = exchanges.value.map((ex) => ({
    title: (EX_LABEL[ex] || ex) + ' 年化',
    key: 'ex_' + ex,
    width: ex === 'hyperliquid' ? 150 : 110,
    render: (r) => {
      const v = r.venues[ex]
      if (!v) return '-'
      const text = apr(v.apr)
      const unknown = !v.interval_known
      const isHl = ex === 'hyperliquid'
      const thin = isHl && hlThin(r)
      return h(
        NTooltip,
        {},
        {
          trigger: () =>
            h('span', {
              style: Object.assign(
                v.is_default
                  ? { color: '#8a8f87', textDecoration: 'line-through' }
                  : { color: v.apr > 0 ? '#1d6a4f' : v.apr < 0 ? '#b4402f' : '#6b7d70' },
                v.age_sec > 0 || thin ? { opacity: 0.55, fontStyle: 'italic' } : {},
                { whiteSpace: 'nowrap' },
              ),
            }, text + (v.is_default ? ' 默认' : '') + (unknown ? ' ⚠' : '') + (thin ? ' 薄' : '') + ageText(v.age_sec)),
          default: () =>
            `单次费率 ${(v.rate * 100).toFixed(5)}% ｜ 结算周期 ${v.interval_h}h ｜ ${nextText(v.next_ts)}` +
            (v.is_default ? ' ｜ 这是交易所的默认基准费率（几轮采样不变），不是真实的多空供需，不计入机会' : '') +
            (v.age_sec > 0 ? ` ｜ 这家交易所本轮取数失败，显示的是 ${Math.round(v.age_sec / 60)} 分钟前的数据` : '') +
            (unknown ? '（该所未返回周期，按 8h 估算）' : '') +
            (isHl ? ` ｜ Hyperliquid：每小时结算；24h 成交额 ${usdShort(v.vlm_usd)} 美元，持仓量 ${usdShort(v.oi_usd)} 美元` +
              (thin ? '；成交额低于你设的门槛，盘口可能很薄，看到的价差未必吃得进去' : '') + '；链上永续，没有现货腿；USDC 本位（OKX、币安 USDT 是 USDT 本位，抵押品与清算机制不同，费率不能直接当同一口径；跟币安 USDC 才是同一抵押品）' : ''),
        },
      )
    },
  }))
  return [
    { title: '币种', key: 'base', width: 90, fixed: 'left' },
    {
      title: '结论', key: 'verdict', width: 80, fixed: 'left',
      render: (r) => {
        const v = verdictOf(r)
        return h(NTooltip, {}, {
          trigger: () => h(NTag, { size: 'small', type: VERDICT_TYPE[v.k], bordered: false }, { default: () => VERDICT_LABEL[v.k] }),
          default: () => v.why,
        })
      },
    },
    ...exCols,
    {
      title: '跨所年化差',
      key: 'spread_apr',
      width: 110,
      render: (r) => h(NTooltip, {}, {
        trigger: () => h('span', { style: { cursor: 'help', color: r.spread_real === null || r.spread_real === undefined ? '#8a8f87' : undefined } },
          r.spread_real === null || r.spread_real === undefined ? '—' : apr(r.spread_real)),
        default: () => `排除默认基准费率后，最高所减最低所。` +
          (r.spread_real === null || r.spread_real === undefined ? '真实费率不足两家（其余是默认值），没有可比的价差。' : '') +
          (r.spread_apr !== null && r.spread_apr !== undefined ? ` 未排除默认值的原始差：${apr(r.spread_apr)}（含固定利息，容易虚高）。` : ''),
      }),
    },
    { title: 'HL 日成交额', key: 'hl_vlm_usd', width: 110, render: (r) => (r.hl_vlm_usd === null || r.hl_vlm_usd === undefined ? '—' : usdShort(r.hl_vlm_usd)) },
    {
      title: '期现净年化',
      key: 'net_apr',
      width: 130,
      render: (r) => {
        const net = netOf(r)
        if (net === null) {
          return h(NTooltip, {}, {
            trigger: () => h('span', { style: { color: '#6b7d70', cursor: 'help' } }, '不可做期现'),
            default: () => r.carry_reason || '-',
          })
        }
        return h(NTag, { type: net > 0 ? 'success' : 'error', bordered: false }, { default: () => apr(net) })
      },
    },
    {
      title: '回本天数',
      key: 'breakeven_days',
      width: 90,
      render: (r) => { const d = breakevenOf(r); return d === null ? '-' : d.toFixed(1) },
    },
    {
      title: '提示',
      key: 'flags',
      width: 240,
      render: (r) => {
        const tags = []
        if (r.carry_age_sec > 0) tags.push(h(NTag, { size: 'small', type: 'warning', bordered: false }, { default: () => `期现数据${Math.max(1, Math.round(r.carry_age_sec / 60))}分钟前` }))
        if (r.single_venue) tags.push(h(NTag, { size: 'small', type: 'warning', bordered: false }, { default: () => '仅一所有此合约' }))
        else if (r.single_source && netOf(r) !== null) tags.push(h(NTooltip, {}, { trigger: () => h(NTag, { size: 'small', type: 'warning', bordered: false }, { default: () => '单一来源' }), default: () => '做期现的那一家以外，没有第二家 CEX 给出"非默认、同为正"的真实费率来印证（其余家要么没这个合约，要么是默认值，要么是负的；Hyperliquid 是链上永续，不算印证）。不计入"当前净年化最高"，排在可信行后面。' }))
        if (r.win && r.win.spike) tags.push(h(NTooltip, {}, { trigger: () => h(NTag, { size: 'small', type: 'warning', bordered: false }, { default: () => '尖峰' }), default: () => `当前值明显高于近期水平：${r.win_ex} 当前 ${apr(r.venues[r.win_ex]?.apr)}，近 24 小时均值 ${apr(r.win.h24.avg)}（已有 ${r.win.h24.n} 个点）。瞬时尖峰通常很难吃到。` }))
        if (r.carry_abnormal) tags.push(h(NTooltip, {}, { trigger: () => h(NTag, { size: 'small', type: 'error', bordered: false }, { default: () => '异常' }), default: () => '做期现的费率年化超过 200%，多半是小币每小时结算的瞬时极端读数或特殊合约，不可持续。不计入"当前净年化最高"，排在可信行后面。' }))
        if (r.zero_others) tags.push(h(NTag, { size: 'small', type: 'warning', bordered: false }, { default: () => '其余所费率为 0' }))
        return h(NSpace, { size: 4 }, { default: () => tags })
      },
    },
    { title: '做期现的所', key: 'carry_ex', width: 100, render: (r) => r.carry_ex || '-' },
  ]
})

const rowProps = (r) => ({
  style: 'cursor: pointer',
  onClick: () => {
    selected.value = r.base
    load()
  },
})

const fmt = (v) => (typeof v === 'number' ? v.toFixed(2) + '%' : v)
const chartOption = computed(() => ({
  tooltip: { trigger: 'axis', valueFormatter: fmt },
  legend: { data: exchanges.value, textStyle: { color: '#4c6354' } },
  grid: { left: 60, right: 20, top: 40, bottom: 30 },
  xAxis: { type: 'category', data: history.value.map((p) => p.t) },
  yAxis: { type: 'value', axisLabel: { formatter: (v) => v.toFixed(1) + '%' } },
  series: exchanges.value.map((ex) => ({
    name: ex, type: 'line', showSymbol: false, connectNulls: true,
    data: history.value.map((p) => (p[ex] === undefined ? null : p[ex] * 100)),
  })),
}))

const stat = computed(() => {
  if (!data.value) return { n: '-', pos: '-', posNote: '', best: '-' }
  const b = data.value.board
  const withNet = b.filter((x) => netOf(x) !== null)
  const trusted = withNet.filter(carryTrusted)
  const pos = trusted.filter((x) => netOf(x) > 0)
  const best = [...trusted].sort((a, c) => netOf(c) - netOf(a))[0]
  const doubtful = withNet.length - trusted.length
  const cnt = { do: 0, careful: 0, wait: 0 }
  for (const x of b) { const k = verdictOf(x).k; if (k in cnt) cnt[k]++ }
  return {
    n: b.length,
    pos: `可做 ${cnt.do} · 小心 ${cnt.careful} · 先等 ${cnt.wait}`,
    posNote: `净年化为正且可信 ${pos.length}/${trusted.length}，另有 ${doubtful} 个可疑，不计入`,
    best: best ? best.base + ' ' + apr(netOf(best)) : '-',
  }
})
</script>

<template>
  <div>
    <n-alert v-if="error" type="error" style="margin-bottom: 16px">{{ error }}</n-alert>

    <n-alert type="warning" style="margin-bottom: 12px" :show-icon="false">
      年化 = 单次费率 × (24 ÷ 结算周期) × 365，周期逐币取自交易所返回值。
      <b>期现净年化</b> = 费率年化 − 开平仓成本摊销。当前参数：持有 {{ holdDays }} 天，开平仓成本按<b>该币做期现的交易所</b>的真实费率算
      <template v-if="feeSpot !== null || feePerp !== null">（你已手动覆盖：现货 {{ feeSpot ?? '各所' }}% / 永续 {{ feePerp ?? '各所' }}%）</template>
      <template v-else>：
        <span v-for="(f, ex) in feeTable" :key="ex" style="margin-right: 10px">
          {{ EX_NAME[ex] || ex }} 现货 {{ legPct(ex, 'spot') }}% + 永续 {{ legPct(ex, 'perp') }}%（成本 {{ (2 * (legPct(ex, 'spot') + legPct(ex, 'perp'))).toFixed(2) }}%）{{ f.verified ? '' : '⚠未核对' }}{{ fellBack(ex) ? '（缺挂单费率，已按吃单）' : '' }}
        </span>
      </template>。
      这是<b>此刻一次采样</b>的费率，不代表能持续；高年化往往对应小币、低流动性和高爆仓风险。
    </n-alert>

    <n-card size="small" style="margin-bottom: 12px">
      <n-space align="center" :size="16">
        <n-text strong>我的参数</n-text>
        <n-space align="center" :size="6">
          <n-text depth="3">持有天数</n-text>
          <n-input-number v-model:value="holdDays" :min="1" :max="365" size="small" style="width: 100px" />
        </n-space>
        <n-space align="center" :size="6">
          <n-text depth="3">成交方式</n-text>
          <n-select v-model:value="fillMode" :options="fillOptions" size="small" style="width: 190px" />
        </n-space>
        <n-space align="center" :size="6">
          <n-text depth="3">现货手续费 %</n-text>
          <n-input-number v-model:value="feeSpot" :min="0" :max="1" :step="0.01" size="small" style="width: 110px" placeholder="按各所" clearable />
        </n-space>
        <n-space align="center" :size="6">
          <n-text depth="3">永续手续费 %</n-text>
          <n-input-number v-model:value="feePerp" :min="0" :max="1" :step="0.01" size="small" style="width: 110px" placeholder="按各所" clearable />
        </n-space>
        <n-text depth="3" style="font-size: 12px">
          留空 = 用各交易所自己的费率（okx 取自你账户截图；币安暂用普通档位，标⚠未核对）。填了就对所有币统一覆盖。
        </n-text>
      </n-space>
    </n-card>

    <n-space v-if="data" style="margin-bottom: 12px">
      <n-tag v-for="(st, ex) in data.per_ex" :key="ex"
             :type="st.ok ? 'success' : (st.initializing || st.stale_sec ? 'warning' : 'error')">
        <template v-if="st.ok">{{ EX_NAME[ex] || ex }} 在线 {{ st.n }} 个币 · {{ st.secs }}s{{ st.tries > 1 ? ' · 重试' + (st.tries - 1) + '次' : '' }}</template>
        <template v-else-if="st.initializing">{{ EX_NAME[ex] || ex }} 初始化未成功，后台会自动重试，成功后自动加入</template>
        <template v-else-if="st.stale_sec">{{ EX_NAME[ex] || ex }} 本轮取数失败（{{ st.error }}，已试 {{ st.tries }} 次）· 沿用 {{ Math.round(st.stale_sec / 60) }} 分钟前的数据</template>
        <template v-else>{{ EX_NAME[ex] || ex }} 失败（{{ st.error }}，已试 {{ st.tries || '-' }} 次）· 没有可用的数据</template>
      </n-tag>
    </n-space>

    <n-grid :cols="4" :x-gap="12" style="margin-bottom: 16px">
      <n-gi><n-card><n-statistic label="币种数" :value="stat.n" /></n-card></n-gi>
      <n-gi><n-card><n-statistic label="进场结论（按你的参数实时算）" :value="stat.pos" /><div class="statnote">{{ stat.posNote }}</div></n-card></n-gi>
      <n-gi><n-card><n-statistic label="当前净年化最高" :value="stat.best" /></n-card></n-gi>
      <n-gi><n-card><n-statistic label="已采样轮数" :value="data ? data.rounds : '-'" /></n-card></n-gi>
    </n-grid>

    <n-card title="资金费率榜（能做期现的排前面，点击行看各所历史）" style="margin-bottom: 16px">
      <template #header-extra>
        <n-space align="center">
          <n-input v-model:value="keyword" size="small" placeholder="搜索币种，如 LINK" clearable style="width: 160px" />
          <n-text depth="3">只看主流币</n-text>
          <n-switch v-model:value="onlyMajor" :disabled="!!keyword.trim()" />
          <n-text depth="3">只看能做期现</n-text>
          <n-switch v-model:value="onlyDoable" />
          <n-text depth="3">隐藏周期未知</n-text>
          <n-switch :value="!showUnknown" @update:value="(v) => (showUnknown = !v)" />
          <n-select v-model:value="hlMinVlm" :options="VLM_OPTIONS" size="small" style="width: 170px" />
        </n-space>
      </template>
      <n-data-table
        :columns="columns" :data="rows" :row-key="(r) => r.base" :row-props="rowProps"
        :max-height="tableH" size="small" :scroll-x="900"
      />
      <n-text depth="3" style="font-size: 12px; display: block; margin-top: 8px">
        <b>结论列</b>：<b>可做</b> = 扣完成本后净年化为正、回本 ≤ 15 天、有第二家真实费率印证、做期现那家日成交额 ≥ 2000 万美元、不是尖峰；<b>小心</b> = 净年化为正但回本 15~30 天、或盘口偏薄、或是尖峰；<b>先等</b> = 只有一家给出真实费率，没人印证；<b>不做</b> = 净年化不为正、回本超过 30 天、费率异常、或买不到现货。鼠标放在标签上看理由。这是按<b>此刻一次采样</b>算的规则判断，不是预测，也不构成投资建议。<br/>⚠ = 该所没有返回结算周期，按 8h 估算（币安没有周期的合约不进榜，所以现在几乎看不到）。<b>币安 USDC</b> 没有现货，和 HL 一样只参与“跨所年化差”，不会被选作期现。<b>hyperliquid</b> 是链上永续、每小时结算，没有现货，所以它那一列只参与“跨所年化差”，不会被选作期现；
        <b>划线 + “默认”</b>= 交易所的固定基准费率（每 8 小时 0.01%，年化约 10.95%），不是真实多空供需，不算机会也不算印证。<b>红色负数 + “薄”</b>= 这家做空要付钱，且 24h 成交额低于你设的门槛，这一格基本可忽略。<b>单一来源</b>= 做期现那家以外没有第二家给出真实正费率，没人印证。“薄”= 它的 24h 成交额低于你设的门槛。<b>尖峰</b>：当前年化超过 20%，且是近 24 小时均值的 3 倍以上（至少已有 60 个点≈2 小时才判断）。服务每天 04:00 重启，之后的前几小时窗口还没攒够，会显示“数据不足”，别当成“很稳”。<b>排序</b>：先放“能做期现且可信”的（按净年化），再放“可疑”的（标“单一来源”= 做期现的那一家以外，没有第二家 CEX 给出非默认、同为正的真实费率来印证；标“异常”= 费率年化超过 200%），最后是不能做期现的；“当前净年化最高”和“净年化为正”的统计只算可信的。OKX 接口不提供成交额，所以榜单里只有 Hyperliquid 有日成交额这一列。带删除线和“默认”的数字，是交易所的固定基准费率，不计入机会；斜体变淡并带“N分前”的，是该所本轮取数失败、沿用的旧数据。数据每 2 分钟采一轮，页面每 10 秒刷新。
      </n-text>
    </n-card>

    <n-card :title="selected + ' 各所资金费率年化走势（约最近 24 小时，每 2 分钟一个点）'">
      <n-text v-if="selRow && selRow.win" depth="2" style="display: block; margin-bottom: 8px; font-size: 13px">
        <b>{{ selRow.win_ex }}</b> 的平均年化：
        <span v-for="k in ['h1', 'h4', 'h24']" :key="k" style="margin-right: 14px">{{ WIN_LABEL[k] }} {{ winText(selRow.win[k]) }}</span>
        <span>｜ 当前相对 24 小时均值 {{ selRow.win.h24.full || selRow.win.h24.n >= 60 ? (selRow.win.dev24 >= 0 ? '+' : '') + apr(selRow.win.dev24) : '—（数据不足）' }}</span>
        <n-tag v-if="selRow.win.spike" size="small" type="warning" :bordered="false" style="margin-left: 8px">尖峰</n-tag>
      </n-text>
      <n-text v-else-if="selRow" depth="3" style="display: block; margin-bottom: 8px; font-size: 12px">这个币还没有历史点（服务刚启动，或参考交易所没有返回）。</n-text>
      <v-chart :option="chartOption" autoresize style="height: 320px" />
    </n-card>

    <n-text v-if="data" depth="3" style="display: block; margin-top: 12px; font-size: 12px">
      最后采样 {{ data.last_at || '-' }}。数据来自币安（USDT / USDC 本位，经采集器拉回本机）、Hyperliquid、OKX 的公开行情接口，不需要账户或 Key。完整说明见《使用手册》。
    </n-text>
  </div>
</template>

<style scoped>
.statnote { margin-top: 4px; font-size: 11px; color: #6b7d70; line-height: 1.4; }
</style>

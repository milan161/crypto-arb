<script setup>
import { apiUrl, poll } from './api.js'
// LP 收益真相：导航卡片 → 筛选 → 列表 + 右侧联动面板
// 暖米色调与"数据脉搏" + 我们自己的"毛收益 vs 扣风险后"对比
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'

const data = ref(null)
const error = ref('')
const win = ref('h24')                 // 统计口径：h1 / h6 / h24
const net = ref('')                    // 网络筛选，'' = 全部
const kind = ref('')                   // 类型筛选：'' / stable / major / small / suspicious
const keyword = ref('')
const holdDays = ref(30)               // 对应草图里"我的参数：持有 30 天"（用于摊销开平仓成本）
const sel = ref(null)                  // 选中的池子 address

const WINDOWS = [
  { v: 'h1', label: '1 小时' },
  { v: 'h6', label: '6 小时' },
  { v: 'h24', label: '1 天' },
]
const NETS = [{ v: '', label: '全部' }, { v: 'eth', label: 'Ethereum' }, { v: 'base', label: 'Base' }]
const KINDS = [
  { v: '', label: '全部' }, { v: 'stable', label: '稳定币对' }, { v: 'major', label: '主流币' },
  { v: 'small', label: '小池（<$1M）' }, { v: 'suspicious', label: '疑似异常' },
]

async function load() {
  try {
    data.value = await fetch(apiUrl('/api/lp')).then((x) => x.json())
    error.value = ''
  } catch (e) {
    error.value = '连不上后端，请确认 “crypto-arb Backend” 窗口还在运行'
  }
}
let stopPoll
onMounted(() => { stopPoll = poll(load, { dev: 15000, prod: 60000 }) })
onBeforeUnmount(() => stopPoll && stopPoll())

const pct = (v, d = 1) => (v === null || v === undefined ? '—' : (v * 100).toFixed(d) + '%')
const money = (v) => {
  if (v === null || v === undefined) return '—'
  if (v >= 1e9) return '$' + (v / 1e9).toFixed(2) + 'B'
  if (v >= 1e6) return '$' + (v / 1e6).toFixed(2) + 'M'
  if (v >= 1e3) return '$' + (v / 1e3).toFixed(0) + 'K'
  return '$' + v.toFixed(0)
}

// 当前统计口径下的毛年化（后端按 h1/h6/h24 分别算好）
const grossOf = (r) => r['apr_' + win.value]
// 净年化：后端已按"可信度"过滤（链上股票/毛年化>300% 一律不给）。统计口径切换时，用当前窗口的毛年化重算。
const netUnhedgedOf = (r) => (!r.reliable || grossOf(r) === null || grossOf(r) === undefined || r.il_apr === null || r.il_apr === undefined ? null : grossOf(r) - r.il_apr)
const netHedgedOf = (r) => {
  const n = netUnhedgedOf(r)
  return n === null || r.hedge_apr === null || r.hedge_apr === undefined ? null : n + r.hedge_apr
}
const isStablePair = (r) => r.vol_assets && r.vol_assets.length === 0
const isMajor = (r) => r.vol_assets && r.vol_assets.length > 0 && r.vol_assets.every((x) => ['ETH', 'BTC', 'BNB', 'SOL'].includes(x))
// 毛年化 >300%：多半是小池子、短窗口放大出来的，不能当成能持续的收益
const isSuspicious = (r) => (r.flags || []).includes('suspicious') || (grossOf(r) ?? 0) > 3

const rows = computed(() => {
  if (!data.value) return []
  let list = data.value.rows
  if (net.value) list = list.filter((r) => r.network === net.value)
  const kw = keyword.value.trim().toUpperCase()
  if (kw) list = list.filter((r) => r.name.toUpperCase().includes(kw) || (r.address || '').toUpperCase().includes(kw))
  if (kind.value === 'stable') list = list.filter(isStablePair)
  if (kind.value === 'major') list = list.filter(isMajor)
  if (kind.value === 'small') list = list.filter((r) => (r.tvl ?? 0) < 1e6)
  if (kind.value === 'suspicious') list = list.filter(isSuspicious)
  return [...list].sort((a, b) => (grossOf(b) ?? -1) - (grossOf(a) ?? -1))
})
const current = computed(() => rows.value.find((r) => r.address === sel.value) || rows.value[0] || null)

// 顶部四张卡片
const median = (a) => { const s = [...a].sort((x, y) => x - y); const m = s.length >> 1; return s.length ? (s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2) : null }
const cards = computed(() => {
  const list = rows.value
  const sigmaN = list.filter((r) => r.sigma !== null && r.sigma !== undefined).length
  // 稳健池：TVL≥$1M、非异常、波动率已取到（净年化才算得出）。取中位数而不是最大值，估算值里挑最大会放大误差
  const sane = list.filter((r) => !isSuspicious(r) && (r.tvl ?? 0) >= 1e6 && (netHedgedOf(r) ?? netUnhedgedOf(r)) !== null)
  const med = median(sane.map((r) => netHedgedOf(r) ?? netUnhedgedOf(r)))
  const gs = list.map((r) => grossOf(r)).filter((x) => x !== null && x !== undefined)
  return [
    { k: '收录池子', v: list.length, s: `其中 ${sigmaN} 个已取到波动率` },
    { k: '最高毛年化', v: gs.length ? pct(Math.max(...gs), 0) : '—', s: '含疑似异常，仅看一眼' },
    { k: '可对冲的池子', v: list.filter((r) => r.hedgeable).length, s: '池内币种在交易所有永续' },
    { k: '稳健池净年化中位数', v: med === null ? '—' : pct(med, 1), s: sane.length ? `${sane.length} 个池（TVL≥$1M、非异常）；估算值` : '等波动率取齐后显示' },
  ]
})

const ageText = (d) => (d === null || d === undefined ? '—' : d >= 365 ? (d / 365).toFixed(1) + ' 年' : d + ' 天')
const rowClass = (r) => ({ sel: current.value && r.address === current.value.address })
const FLAG_TAG = {
  tokenized_stock: { txt: '链上股票', cls: 'warn', tip: '代币化股票，成交多为与美股盘价的套利，不是自然手续费，年化不可信' },
  suspicious: { txt: '疑似异常', cls: 'hot', tip: '毛年化 >300%，多半是小池子被短窗口放大' },
  small_pool: { txt: '小池', cls: 'warn', tip: 'TVL < $1M' },
  dynamic_fee: { txt: '动态费率', cls: '', tip: 'V4 动态费率池，费率会随行情调整，年化只作参考' },
  funding_abnormal: { txt: '费率异常', cls: 'warn', tip: '池内币种的资金费率年化 >200%，永续对冲不可行' },
}
const tags = (r) => {
  const t = []
  if (isStablePair(r)) t.push({ txt: '稳定币对', cls: '' })
  if (r.age_days !== null && r.age_days !== undefined && r.age_days < 30) t.push({ txt: '新池', cls: 'new' })
  for (const f of r.flags || []) if (FLAG_TAG[f]) t.push(FLAG_TAG[f])
  return t
}
// 净年化为空时，说明原因（而不是只写 —）
const whyNoNet = (r) => {
  if ((r.flags || []).includes('tokenized_stock')) return '链上股票，年化不可信'
  if ((r.flags || []).includes('suspicious')) return '毛年化过高，不可信'
  if (r.il_apr === null || r.il_apr === undefined) return '波动率未取到，暂不可算'
  return ''
}

// 右侧分解条：毛 → 无常损失 → 对冲 → 留下（以毛年化为 100% 的宽度）
const bar = computed(() => {
  const r = current.value
  if (!r) return null
  const g = Math.max(grossOf(r) ?? 0, 1e-9)
  const il = Math.min(1, (r.il_apr ?? 0) / g)
  const hedgeCost = r.hedge_apr !== null && r.hedge_apr < 0 ? Math.min(1 - il, -r.hedge_apr / g) : 0
  return { il: il * 100, hedge: hedgeCost * 100, keep: Math.max(0, 100 - il * 100 - hedgeCost * 100) }
})
const lastAt = computed(() => (data.value ? data.value.meta.last_at : null))
</script>

<template>
  <div class="lp">
    <div class="head">
      <div>
        <h1 class="serif">LP 池，扣掉风险还剩多少？<span class="live"><i></i>LIVE</span></h1>
        <div class="sub">
          有的网站展示的是池子的<b>毛手续费年化</b>。这里多算两步：扣掉无常损失的估算，再叠加用永续对冲的资金费收支，
          看<b>可能留下的部分</b>。所有“扣除”都是估算，不是你一定拿得到的收益。
        </div>
      </div>
      <div class="honest">
        ⚠ 毛年化按<b>整个池子的 TVL</b> 计算；V3/V4 选了区间的真实年化会更高，但无常损失与出界风险也同比例放大（见右侧面板）。
      </div>
    </div>

    <div v-if="error" class="err">{{ error }}</div>
    <div v-else-if="data && !data.rows.length" class="err">
      后端还没取到池子数据。LP 每 {{ Math.round(data.meta.interval_sec / 60) }} 分钟取一轮，首轮要等 1～3 分钟
      （GeckoTerminal 免费版限流，程序会放慢请求）。下面“数据脉搏”会显示进度。
    </div>

    <div class="chips">
      <span class="lbl">统计口径</span>
      <span v-for="w in WINDOWS" :key="w.v" class="chip" :class="{ on: win === w.v }" @click="win = w.v">{{ w.label }}</span>
    </div>
    <div class="box">
      <div class="row">
        <span class="lbl">网络</span>
        <span v-for="n in NETS" :key="n.v" class="chip" :class="{ on: net === n.v }" @click="net = n.v">{{ n.label }}</span>
        <span class="lbl" style="margin-left: 14px">类型</span>
        <span v-for="k in KINDS" :key="k.v" class="chip" :class="{ on: kind === k.v }" @click="kind = k.v">{{ k.label }}</span>
        <input v-model="keyword" class="search" placeholder="搜索币种或池子地址，如 WETH" />
      </div>
    </div>

    <div class="cards">
      <div v-for="c in cards" :key="c.k" class="card">
        <div class="k">{{ c.k }}</div>
        <div class="v">{{ c.v }}</div>
        <div class="s">{{ c.s }}</div>
      </div>
    </div>

    <div class="layout">
      <div>
        <table>
          <thead>
            <tr>
              <th>池子 / 费率</th><th>TVL</th><th>毛年化</th><th>扣无常损失</th><th>叠加对冲后</th><th>池龄</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in rows" :key="r.address" :class="rowClass(r)" @click="sel = r.address">
              <td>
                <div class="pn">{{ r.name }}<span v-for="t in tags(r)" :key="t.txt" class="tag" :class="t.cls">{{ t.txt }}</span></div>
                <div class="pm">{{ r.dex }} · {{ r.chain }}</div>
              </td>
              <td><div class="big" :class="{ neg: (r.tvl ?? 0) < 1e6 }">{{ money(r.tvl) }}</div></td>
              <td>
                <div class="big" :class="{ strike: isSuspicious(r) }">{{ pct(grossOf(r), 0) }}</div>
                <div class="sm">{{ pct((grossOf(r) ?? 0) / 365, 2) }}/天</div>
              </td>
              <td>
                <div class="big" :class="(netUnhedgedOf(r) ?? 0) < 0 ? 'neg' : 'pos'">{{ pct(netUnhedgedOf(r), 1) }}</div>
                <div class="sm">{{ whyNoNet(r) || ('无常损失 −' + pct(r.il_apr, 1)) }}</div>
              </td>
              <td>
                <div class="big" :class="netHedgedOf(r) === null ? '' : netHedgedOf(r) < 0 ? 'neg' : 'pos'">
                  {{ r.hedgeable ? pct(netHedgedOf(r), 1) : '无法对冲' }}
                </div>
                <div class="sm">{{ r.hedge_note || '—' }}</div>
                <div v-if="r.hedgeable && (r.tvl ?? 0) < 1e6" class="sm neg">小池：实际难以对冲</div>
              </td>
              <td><div class="big">{{ ageText(r.age_days) }}</div></td>
            </tr>
          </tbody>
        </table>
        <div v-if="!rows.length && data && data.rows.length" class="err">当前筛选下没有池子，换个条件试试。</div>
      </div>

      <aside>
        <div v-if="current" class="box side">
          <h3>{{ current.name }}</h3>
          <div class="pm">{{ current.dex }} · {{ current.chain }} · 池龄 {{ ageText(current.age_days) }}</div>
          <div v-if="current.sigma === null || current.sigma === undefined" class="err" style="margin: 8px 0">
            这个池子的波动率还没取到（GeckoTerminal 免费版限流，程序会一个个补）。取到前，无常损失、净年化、出界概率都算不出，不显示猜测值。
          </div>
          <div v-if="bar" class="bar">
            <div :style="{ width: bar.il + '%', background: '#b4402f' }">无常损失</div>
            <div v-if="bar.hedge > 0" :style="{ width: bar.hedge + '%', background: '#c9791f' }">对冲</div>
            <div :style="{ flex: 1, background: '#1d6a4f' }">留下</div>
          </div>
          <div class="kv"><span>毛年化（整池口径）</span><b>{{ pct(grossOf(current), 1) }}</b></div>
          <div class="kv"><span>− 无常损失（全区间估算）</span><b class="neg">−{{ pct(current.il_apr, 1) }}</b></div>
          <div v-if="current.hedgeable && (current.tvl ?? 0) < 1e6" class="note2 neg" style="margin: 2px 0">⚠ 池子只有 {{ money(current.tvl) }}，下面的对冲收支是按资金费率套公式算出的，实际建仓冲击和滑点会远大于此，数字仅作参考。</div>
          <div class="kv">
            <span>{{ current.hedge_apr !== null && current.hedge_apr < 0 ? '− 永续对冲成本' : '+ 永续对冲资金费' }}</span>
            <b :class="(current.hedge_apr ?? 0) < 0 ? 'neg' : 'pos'">{{ current.hedgeable ? pct(current.hedge_apr, 1) : '无法对冲' }}</b>
          </div>
          <div class="kv"><span>= 留下的净年化（估算）</span><b :class="(netHedgedOf(current) ?? netUnhedgedOf(current) ?? 0) < 0 ? 'neg' : 'pos'">{{ pct(netHedgedOf(current) ?? netUnhedgedOf(current), 1) }}</b></div>
          <div class="kv"><span>波动率（近 30 日年化）</span><b>{{ current.sigma === null || current.sigma === undefined ? '未取到' : pct(current.sigma, 0) }}</b></div>

          <div v-if="current.net_range_cap !== null && current.net_range_cap !== undefined" class="rangebox">
            <div class="kv"><span>±25% 区间的“理想上限”</span><b>{{ pct(current.net_range_cap, 0) }}</b></div>
            <div class="note2 neg">⚠ 这是<b>上限，不是预期</b>：假设全年价格都不出区间、每天都按放大后的比例分成。真实价格迟早出界，出界后不再赚手续费，所以这个数字不能当收益来看，只用来理解“窄区间为什么看起来年化很高”。</div>
          </div>
          <div class="sec">选了区间会怎样（持有 7 天）</div>
          <table class="mini">
            <thead><tr><th>区间</th><th>手续费与无常损失同放大</th><th>价格跑出区间的概率</th></tr></thead>
            <tbody>
              <tr v-for="g in current.ranges" :key="g.label">
                <td>{{ g.label }}</td>
                <td>{{ g.amp === null ? '—' : g.amp.toFixed(1) + ' 倍' }}</td>
                <td :class="{ neg: (g.exit_prob ?? 0) > 0.3 }">{{ g.exit_prob === null ? '—' : pct(g.exit_prob, 0) }}</td>
              </tr>
            </tbody>
          </table>
          <div class="note2">出界后不再赚手续费，但无常损失封顶保留——所以“区间越窄年化越高”要连同出界概率一起看。出界概率为粗估，真实行情有趋势和跳空，通常更高。</div>
        </div>
      </aside>
    </div>

    <div class="pulse">
      <div class="pt">数据脉搏 <span v-if="lastAt">· 最近一轮 {{ lastAt }}</span></div>
      <div v-if="data && data.meta.pulse.length">
        <div v-for="p in data.meta.pulse" :key="p.t + p.n" class="pl">
          <b>{{ p.t }}</b> · {{ p.n }} 个池 · {{ p.secs }}s · {{ p.note }}
        </div>
      </div>
      <div v-else class="pl">等待第一轮采集…</div>
      <div class="note">
        <b>读法：</b>毛年化 = 窗口内成交额 × 费率档位 ÷ 池子规模 × 折成一年。无常损失用近 30 日波动率按 σ²/8 估算（全区间下限，窄区间会放大）；
        对冲 = 池内每个非稳定币各 50% 价值做空永续，赚（或付）资金费，数据取自“资金费率”页多家交易所的中位数。
        <span class="strike">划线</span> = 毛年化 &gt;300%，多半是小池子被短窗口放大，不要当成能持续的收益。
        数据来源 GeckoTerminal（CoinGecko 链上 DEX 数据），免费版有共享限流，仅供学习。
      </div>
    </div>
  </div>
</template>

<style scoped>
.lp { --bg: #f1ebe0; --paper: #f8f4eb; --ink: #14301f; --ink2: #4c6354; --line: #d9d0bd; --green: #1d6a4f; --lime: #b7e35a; --amber: #c9791f; --red: #b4402f; --chip: #e7dfcc;
  color: var(--ink); padding: 8px 0 30px; font-size: 14px; line-height: 1.5; }
.serif { font-family: 'Noto Serif SC', 'Songti SC', Georgia, serif; }
.head { display: flex; justify-content: space-between; gap: 24px; align-items: flex-end; margin-bottom: 14px; }
.head > div:first-child { flex: 1 1 auto; min-width: 0; }
h1 { font-size: 32px; line-height: 1.15; margin: 0 0 6px; letter-spacing: 0.5px; color: var(--ink); white-space: nowrap; }
.live { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--green); font-weight: 600; margin-left: 10px; vertical-align: middle; }
.live i { width: 8px; height: 8px; border-radius: 50%; background: var(--green); box-shadow: 0 0 0 3px #1d6a4f33; }
.sub { color: var(--ink2); max-width: none; }
.honest { flex: 0 0 340px; border-left: 3px solid var(--amber); padding: 4px 12px; font-size: 12px; color: var(--ink2); max-width: 340px; background: #fff8ea; }
.err { background: #fff8ea; border: 1px solid #ecd9a8; color: #7a5a14; padding: 10px 14px; border-radius: 10px; margin: 10px 0; }
.chips { display: flex; gap: 8px; margin: 12px 0 10px; align-items: center; }
.box { background: var(--paper); border: 1px solid var(--line); border-radius: 14px; padding: 12px 16px; margin-bottom: 14px; }
.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.lbl { font-size: 12px; color: var(--ink2); }
.chip { border: 1px solid var(--line); background: var(--paper); padding: 5px 13px; border-radius: 999px; cursor: pointer; font-size: 13px; color: var(--ink2); user-select: none; }
.chip.on { background: var(--lime); border-color: #8fbf2f; color: #14301f; font-weight: 600; }
.search { margin-left: auto; border: 1px solid var(--line); background: #fffdf8; border-radius: 999px; padding: 6px 14px; min-width: 240px; color: var(--ink); outline: none; }
.cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
.card { background: var(--paper); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; }
.card .k { font-size: 12px; color: var(--ink2); } .card .v { font-size: 24px; font-weight: 700; margin-top: 2px; } .card .s { font-size: 12px; color: var(--ink2); }
.layout { display: grid; grid-template-columns: 1fr 360px; gap: 14px; align-items: start; margin-top: 12px; }
table { width: 100%; border-collapse: separate; border-spacing: 0 6px; }
th { font-size: 12px; color: var(--ink2); font-weight: 600; text-align: right; padding: 0 10px 4px; } th:first-child { text-align: left; }
td { background: var(--paper); padding: 10px; text-align: right; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); cursor: pointer; }
td:first-child { text-align: left; border-left: 1px solid var(--line); border-radius: 12px 0 0 12px; }
td:last-child { border-right: 1px solid var(--line); border-radius: 0 12px 12px 0; }
tr.sel td { background: #e6f1d3; border-color: #bfd89a; }
.pn { font-weight: 700; font-size: 15px; } .pm { font-size: 12px; color: var(--ink2); }
.big { font-size: 16px; font-weight: 700; } .sm { font-size: 11.5px; color: var(--ink2); }
.neg { color: var(--red); } .pos { color: var(--green); } .strike { text-decoration: line-through; color: #8a8f87; }
.tag { display: inline-block; font-size: 11px; padding: 1px 8px; border-radius: 999px; background: var(--chip); color: var(--ink2); margin-left: 5px; font-weight: 400; }
.tag.hot { background: #fde2c3; color: #9a4d0a; } .tag.warn { background: #f6dcd6; color: var(--red); } .tag.new { background: #d9ecd0; color: var(--green); }
.side { position: sticky; top: 12px; }
.side h3 { margin: 0 0 2px; font-size: 18px; }
.bar { height: 22px; border-radius: 6px; display: flex; overflow: hidden; margin: 10px 0 6px; font-size: 11px; color: #fff; }
.bar div { display: flex; align-items: center; justify-content: center; white-space: nowrap; }
.kv { display: flex; justify-content: space-between; padding: 5px 0; border-bottom: 1px dashed var(--line); font-size: 13px; }
.sec { font-weight: 700; margin: 14px 0 4px; font-size: 13px; }
.mini { border-spacing: 0 3px; } .mini th, .mini td { font-size: 12px; padding: 5px 6px; cursor: default; border: 0; background: transparent; text-align: right; border-radius: 0 !important; }
.mini th:first-child, .mini td:first-child { text-align: left; }
.note2 { font-size: 11.5px; color: var(--ink2); margin-top: 6px; }
.pulse { margin-top: 20px; border-top: 1px solid var(--line); padding-top: 10px; }
.pt { font-weight: 700; font-size: 13px; margin-bottom: 4px; } .pl { font-size: 12px; color: var(--ink2); }
.note { font-size: 12px; color: var(--ink2); margin-top: 12px; border-top: 1px solid var(--line); padding-top: 10px; }
@media (max-width: 1000px) { .layout { grid-template-columns: 1fr; } .cards { grid-template-columns: repeat(2, 1fr); } .head { flex-direction: column; align-items: flex-start; } h1 { white-space: normal; } .honest { flex: none; max-width: none; } }
</style>

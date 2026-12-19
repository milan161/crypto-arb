<script setup>
import { apiUrl, poll } from './api.js'
// 整站外壳：暖米色 + 深绿墨色、顶部横向菜单（内容区横撑满）、右上角后端状态。
// 2026-12-19 起顶部三级：资金费率（二级：资金费率机会 / 期现回放）、跨所价差、LP 市场（二级：LP 收益真相 / LP 加对冲）。
// 三个页面的内部代码不动，靠 Naive UI 主题变量统一成同一套配色。
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { NConfigProvider, NGlobalStyle } from 'naive-ui'
import FundingPage from './FundingPage.vue'
import LpPage from './LpPage.vue'
import MechanismPage from './MechanismPage.vue'
import BasisPage from './BasisPage.vue'
import XSpreadPage from './XSpreadPage.vue'

const tab = ref('funding')   // 默认进资金费率（主战场）
const subTab = ref({ funding: 'funding', lp: 'lp' })   // 每组二级 TAB 各自记住上次选的页
const NAV = [
  {
    key: 'funding', label: '资金费率', hint: '币安 / Hyperliquid / OKX 资金费率机会 + 期现回本回放',
    sub: [
      { key: 'funding', label: '资金费率机会', hint: '币安 / Hyperliquid / OKX，扣成本后的净年化' },
      { key: 'basis', label: '期现回放', hint: '现货买 + 永续空：要拿多久才回本' },
    ],
  },
  {
    key: 'xspread', label: '跨所价差', hint: '币安 USDC 永续 × Hyperliquid 永续：当前榜 + 历史持续性',
  },
  {
    key: 'lp', label: 'LP 市场', hint: '池子手续费、无常损失、永续对冲',
    sub: [
      { key: 'lp', label: 'LP 收益真相', hint: '池子手续费 − 无常损失 + 对冲' },
      { key: 'mech', label: 'LP 加对冲', hint: '同样的波动，方向不同结果怎么变' },
    ],
  },
]
const curGroup = computed(() => NAV.find((n) => n.key === tab.value))
const cur = computed(() => {
  const g = curGroup.value
  if (!g) return {}
  if (g.sub) {
    const s = g.sub.find((x) => x.key === subTab.value[g.key]) || g.sub[0]
    return { key: s.key, label: g.label + ' · ' + s.label, hint: s.hint }
  }
  return { key: g.key, label: g.label, hint: g.hint }
})
function pickMain(n) {
  tab.value = n.key
  if (n.sub && !n.sub.some((s) => s.key === subTab.value[n.key])) subTab.value[n.key] = n.sub[0].key
}
function pickSub(k) {
  if (curGroup.value && curGroup.value.sub) subTab.value[curGroup.value.key] = k
}

// 暖米色浅色主题：只覆盖 Naive UI 的通用变量，页面内部的组件会跟着变
const themeOverrides = {
  common: {
    primaryColor: '#1d6a4f', primaryColorHover: '#25805f', primaryColorPressed: '#165540', primaryColorSuppl: '#1d6a4f',
    successColor: '#1d6a4f', errorColor: '#b4402f', warningColor: '#c9791f', infoColor: '#2f6f8f',
    bodyColor: '#f1ebe0', cardColor: '#f8f4eb', modalColor: '#f8f4eb', popoverColor: '#fffdf8',
    tableColor: '#f8f4eb', tableHeaderColor: '#efe8d8', inputColor: '#fffdf8',
    textColorBase: '#14301f', textColor1: '#14301f', textColor2: '#2f4a3a', textColor3: '#6b7d70',
    borderColor: '#d9d0bd', dividerColor: '#e2dac7', hoverColor: '#ece4d1',
    fontSize: '13px', fontSizeMedium: '13px', fontSizeSmall: '12px', fontSizeTiny: '11px', fontSizeLarge: '14px', fontSizeHuge: '15px', borderRadius: '10px', fontFamily: '"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif',
  },
  Card: { borderRadius: '12px', color: '#f8f4eb', borderColor: '#d9d0bd', titleFontSizeMedium: '15px', paddingMedium: '14px 16px' },
  Statistic: { valueFontSize: '18px', labelFontSize: '12px' },
  DataTable: { thColor: '#efe8d8', tdColor: '#f8f4eb', tdColorHover: '#ece4d1', borderColor: '#e2dac7', fontSizeSmall: '12px', thPaddingSmall: '8px 10px', tdPaddingSmall: '6px 10px' },
  Tabs: { tabTextColorActiveLine: '#1d6a4f', barColor: '#1d6a4f' },
  Tag: { borderRadius: '999px' },
  Alert: { borderRadius: '10px' },
}

// 顶部状态：后端是否在线、各条数据线最近一次更新（数据脉搏）
const pulse = ref({ ok: null, funding: null, lp: null, spread: null })
const pulseTip = computed(() => `资金费率更新：${pulse.value.funding || '—'}\nLP 更新：${pulse.value.lp || '—'}`)
async function loadPulse() {
  try {
    const d = await fetch(apiUrl('/api/pulse')).then((x) => x.json())
    pulse.value = { ok: true, funding: d.funding.last_at, lp: d.lp.last_at, spread: d.spread.last_at }
  } catch (e) {
    pulse.value = { ok: false, funding: null, lp: null, spread: null }
  }
}
let stopPoll
onMounted(() => { stopPoll = poll(loadPulse, { dev: 15000, prod: 60000 }) })
onBeforeUnmount(() => stopPoll && stopPoll())
</script>

<template>
  <n-config-provider :theme-overrides="themeOverrides">
    <n-global-style />
    <div class="shell">
      <header class="top">
        <div class="brand">
          <span class="logo">crypto-arb</span>
          <span class="tag">中性策略学习 · 和小伙伴一起</span>
        </div>
        <nav class="menu">
          <a v-for="n in NAV" :key="n.key" class="nav" :class="{ on: tab === n.key }" :title="n.hint" @click="pickMain(n)">{{ n.label }}</a>
        </nav>
        <div class="status" :title="pulseTip">
          <i :class="pulse.ok === null ? 'wait' : pulse.ok ? 'ok' : 'bad'"></i>
          <span class="st-t">{{ pulse.ok === null ? '连接中…' : pulse.ok ? '后端在线' : '连不上后端' }}</span>
          <span v-if="pulse.ok && pulse.funding" class="st-s">资金费率 {{ pulse.funding }}</span>
          <span v-if="pulse.ok && pulse.lp" class="st-s">LP {{ pulse.lp }}</span>
        </div>
      </header>
      <div class="sub">
        <div class="crumbline">
          <span class="crumb">{{ cur.label }}</span>
          <span class="hint">· {{ cur.hint }}</span>
        </div>
        <div v-if="curGroup && curGroup.sub" class="subtabs">
          <a v-for="s in curGroup.sub" :key="s.key" class="subtab" :class="{ on: subTab[curGroup.key] === s.key }" :title="s.hint" @click="pickSub(s.key)">{{ s.label }}</a>
        </div>
      </div>
      <main class="pane">
        <FundingPage v-if="tab === 'funding' && subTab.funding === 'funding'" />
        <BasisPage v-else-if="tab === 'funding' && subTab.funding === 'basis'" />
        <XSpreadPage v-else-if="tab === 'xspread'" />
        <LpPage v-else-if="tab === 'lp' && subTab.lp === 'lp'" />
        <MechanismPage v-else-if="tab === 'lp' && subTab.lp === 'mech'" />
      </main>
      <footer class="foot">
        <span>仅供学习交流，不构成投资建议。页面上的净年化都是估算。</span>
        <span>数据：币安 · Hyperliquid · OKX 公开行情，不需要 Key</span>
      </footer>
    </div>
  </n-config-provider>
</template>

<style>
html, body { margin: 0; background: #f1ebe0; }
</style>

<style scoped>
.shell { min-height: 100vh; background: #f1ebe0; color: #14301f; display: flex; flex-direction: column; }
.top { position: sticky; top: 0; z-index: 20; height: 50px; box-sizing: border-box; display: flex; align-items: center; gap: 28px; padding: 0 24px; background: #14301f; color: #e9e3d2; }
.brand { display: flex; align-items: baseline; gap: 10px; white-space: nowrap; }
.logo { font-family: 'Noto Serif SC', 'Songti SC', Georgia, serif; font-size: 19px; font-weight: 700; letter-spacing: .5px; }
.tag { font-size: 12px; color: #9bb3a2; }
.menu { display: flex; gap: 4px; flex: 1; min-width: 0; overflow-x: auto; scrollbar-width: none; }
.menu::-webkit-scrollbar { display: none; }
.nav { padding: 6px 14px; border-radius: 999px; cursor: pointer; color: #cfd9cf; text-decoration: none; font-weight: 600; font-size: 13px; white-space: nowrap; }
.nav:hover { background: #1d3f2c; }
.nav.on { background: #e9e3d2; color: #14301f; }
.status { display: flex; align-items: center; gap: 8px; font-size: 12px; color: #9bb3a2; white-space: nowrap; }
.status i { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
.status i.ok { background: #7fd39a; box-shadow: 0 0 0 3px #7fd39a33; } .status i.bad { background: #e07a6a; } .status i.wait { background: #c9b46a; }
.st-t { color: #e9e3d2; }
.sub { padding: 10px 24px 0; font-size: 12px; color: #4c6354; display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
.crumbline { min-width: 0; }
.crumb { font-weight: 700; } .hint { opacity: .8; }
.subtabs { display: flex; gap: 6px; background: #e9e2d2; border: 1px solid #d9d0bd; border-radius: 999px; padding: 3px; }
.subtab { padding: 4px 14px; border-radius: 999px; cursor: pointer; font-size: 12.5px; font-weight: 600; color: #4c6354; text-decoration: none; white-space: nowrap; }
.subtab:hover { background: #ded5c1; }
.subtab.on { background: #1d6a4f; color: #fffdf8; }
.pane { flex: 1; min-width: 0; padding: 8px 24px 32px; }
.foot { display: flex; justify-content: space-between; gap: 16px; flex-wrap: wrap; padding: 14px 24px; border-top: 1px solid #ddd3bf; font-size: 12px; color: #6b7d70; }
@media (max-width: 900px) {
  .top { gap: 12px; padding: 0 12px; }
  .tag, .st-s { display: none; }
  .pane, .sub, .foot { padding-left: 12px; padding-right: 12px; }
}
</style>

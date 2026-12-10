<script setup>
import { apiUrl, poll } from './api.js'
// 整站外壳：暖米色 + 深绿墨色（借鉴群友 Yield Atlas 的皮肤）、左侧竖导航、顶部"LIVE"状态
// （借鉴 dfarm 的"页面骨架"：每页都有清楚的标题与数据是否在更新的提示）。
// 三个页面的内部代码不动，靠 Naive UI 主题变量统一成同一套配色。
import { ref, computed, onMounted, onBeforeUnmount, defineAsyncComponent } from 'vue'
import { NConfigProvider, NGlobalStyle } from 'naive-ui'
// 价差页只在本机开发时存在：线上构建（import.meta.env.DEV 为 false）整页裁掉，连代码都不进 dist
const SpreadPage = import.meta.env.DEV ? defineAsyncComponent(() => import('./SpreadPage.vue')) : null
import FundingPage from './FundingPage.vue'
import LpPage from './LpPage.vue'
import MechanismPage from './MechanismPage.vue'
import BasisPage from './BasisPage.vue'

const tab = ref('lp')
const NAV = [
  { key: 'lp', label: 'LP 收益真相', hint: '池子手续费 − 无常损失 + 对冲' },
  { key: 'mech', label: 'LP 加对冲', hint: '同样的波动，方向不同结果怎么变' },
  { key: 'basis', label: '期现回放', hint: '现货买 + 永续空：要拿多久才回本' },
  { key: 'funding', label: '资金费率', hint: '期现 / 跨所，扣成本后的净年化' },
  ...(import.meta.env.DEV ? [{ key: 'spread', label: '跨所价差', hint: '第一周：现货搬砖为什么不行（仅本机）' }] : []),
]
const cur = computed(() => NAV.find((n) => n.key === tab.value))

// 暖米色浅色主题：只覆盖 Naive UI 的通用变量，页面内部的组件会跟着变
const themeOverrides = {
  common: {
    primaryColor: '#1d6a4f', primaryColorHover: '#25805f', primaryColorPressed: '#165540', primaryColorSuppl: '#1d6a4f',
    successColor: '#1d6a4f', errorColor: '#b4402f', warningColor: '#c9791f', infoColor: '#2f6f8f',
    bodyColor: '#f1ebe0', cardColor: '#f8f4eb', modalColor: '#f8f4eb', popoverColor: '#fffdf8',
    tableColor: '#f8f4eb', tableHeaderColor: '#efe8d8', inputColor: '#fffdf8',
    textColorBase: '#14301f', textColor1: '#14301f', textColor2: '#2f4a3a', textColor3: '#6b7d70',
    borderColor: '#d9d0bd', dividerColor: '#e2dac7', hoverColor: '#ece4d1',
    borderRadius: '10px', fontFamily: '"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif',
  },
  Card: { borderRadius: '14px', color: '#f8f4eb', borderColor: '#d9d0bd' },
  DataTable: { thColor: '#efe8d8', tdColor: '#f8f4eb', tdColorHover: '#ece4d1', borderColor: '#e2dac7' },
  Tabs: { tabTextColorActiveLine: '#1d6a4f', barColor: '#1d6a4f' },
  Tag: { borderRadius: '999px' },
  Alert: { borderRadius: '10px' },
}

// 顶部状态：后端是否在线、各条数据线最近一次更新（和 Yield Atlas 的"数据脉搏"同一思路，但放在外壳里）
const pulse = ref({ ok: null, funding: null, lp: null, spread: null })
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
      <nav class="side">
        <div class="brand">
          <div class="logo">crypto-arb</div>
          <div class="tag">中性策略学习 · 和小伙伴一起</div>
        </div>
        <a v-for="n in NAV" :key="n.key" class="nav" :class="{ on: tab === n.key }" @click="tab = n.key">
          <span class="nl">{{ n.label }}</span>
          <span class="nh">{{ n.hint }}</span>
        </a>
        <div class="foot">
          <div class="st"><i :class="pulse.ok === null ? 'wait' : pulse.ok ? 'ok' : 'bad'"></i>
            {{ pulse.ok === null ? '连接中…' : pulse.ok ? '后端在线' : '连不上后端' }}</div>
          <div v-if="pulse.ok" class="pl">资金费率 {{ pulse.funding || '—' }}</div>
          <div v-if="pulse.ok" class="pl">LP {{ pulse.lp || '—' }}</div>
          <div v-if="pulse.ok && pulse.spread" class="pl">价差 {{ pulse.spread }}</div>
          <div class="disc">仅供学习交流，不构成投资建议。页面上的净年化都是估算。</div>
        </div>
      </nav>
      <main class="main">
        <div class="topbar">
          <div class="crumb">{{ cur.label }} <span>· {{ cur.hint }}</span></div>
        </div>
        <div class="pane">
          <LpPage v-if="tab === 'lp'" />
          <MechanismPage v-else-if="tab === 'mech'" />
          <BasisPage v-else-if="tab === 'basis'" />
          <FundingPage v-else-if="tab === 'funding'" />
          <component :is="SpreadPage" v-else-if="SpreadPage" />
        </div>
      </main>
    </div>
  </n-config-provider>
</template>

<style>
html, body { margin: 0; background: #f1ebe0; }
</style>

<style scoped>
.shell { display: grid; grid-template-columns: 220px 1fr; min-height: 100vh; background: #f1ebe0; color: #14301f; }
.side { background: #14301f; color: #e9e3d2; padding: 22px 14px; display: flex; flex-direction: column; gap: 6px; position: sticky; top: 0; height: 100vh; box-sizing: border-box; }
.brand { padding: 0 8px 14px; }
.logo { font-family: 'Noto Serif SC', 'Songti SC', Georgia, serif; font-size: 22px; font-weight: 700; letter-spacing: .5px; }
.tag { font-size: 12px; color: #9bb3a2; margin-top: 2px; }
.nav { display: block; padding: 10px 12px; border-radius: 10px; cursor: pointer; color: #cfd9cf; text-decoration: none; }
.nav:hover { background: #1d3f2c; }
.nav.on { background: #e9e3d2; color: #14301f; }
.nl { display: block; font-weight: 600; font-size: 14px; }
.nh { display: block; font-size: 11.5px; opacity: .75; margin-top: 2px; }
.foot { margin-top: auto; font-size: 12px; color: #9bb3a2; padding: 0 8px; }
.st { display: flex; align-items: center; gap: 6px; color: #e9e3d2; margin-bottom: 4px; }
.st i { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
.st i.ok { background: #7fd39a; box-shadow: 0 0 0 3px #7fd39a33; } .st i.bad { background: #e07a6a; } .st i.wait { background: #c9b46a; }
.pl { line-height: 1.6; }
.disc { margin-top: 10px; font-size: 11px; line-height: 1.5; opacity: .8; border-top: 1px solid #2b4a38; padding-top: 8px; }
.main { min-width: 0; }
.topbar { padding: 14px 30px 0; }
.crumb { font-size: 13px; color: #4c6354; font-weight: 600; } .crumb span { font-weight: 400; opacity: .8; }
.pane { padding: 8px 30px 40px; max-width: 1480px; }
@media (max-width: 900px) { .shell { grid-template-columns: 1fr; } .side { position: static; height: auto; flex-direction: row; flex-wrap: wrap; } .foot { display: none; } }
</style>

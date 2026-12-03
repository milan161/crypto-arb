<script setup>
import { ref } from 'vue'
import { NConfigProvider, NGlobalStyle, darkTheme, NTabs, NTabPane } from 'naive-ui'
import SpreadPage from './SpreadPage.vue'
import FundingPage from './FundingPage.vue'
import LpPage from './LpPage.vue'

const tab = ref('lp')
</script>

<template>
  <n-config-provider :theme="darkTheme">
    <n-global-style />
    <div style="padding: 20px; max-width: 1400px; margin: 0 auto">
      <h2 style="margin: 0 0 12px">crypto-arb 仪表盘</h2>
      <n-tabs v-model:value="tab" type="line" animated>
        <n-tab-pane name="lp" tab="LP 收益真相">
          <LpPage />
        </n-tab-pane>
        <n-tab-pane name="funding" tab="资金费率">
          <FundingPage />
        </n-tab-pane>
        <n-tab-pane name="spread" tab="跨所价差（第一周）">
          <SpreadPage />
        </n-tab-pane>
      </n-tabs>
    </div>
  </n-config-provider>
</template>

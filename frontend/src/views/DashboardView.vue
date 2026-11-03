<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import {
  Coin,
  Connection,
  Present,
  TrophyBase,
} from "@element-plus/icons-vue"

import { api } from "@/api"
import { getUser } from "@/lib/auth"
import type { ModuleToggle, Overview } from "@/types"
import { KIND_LABEL, WALLET_LABEL } from "@/types"
import { VChart } from "@/lib/echarts"
import { usePolling } from "@/composables/usePolling"
import PageHeader from "@/components/PageHeader.vue"
import StatCard from "@/components/StatCard.vue"

const ov = ref<Overview | null>(null)
const modules = ref<ModuleToggle[]>([])
const loading = ref(true)
const updatedAt = ref("")

const isAdmin = getUser()?.is_admin === true

// 浅色 SaaS 图表配色
const C = {
  primary: "#2563eb",
  success: "#16a34a",
  gray: "#94a3b8",
  grid: "#e9eef6",
  text: "#94a3b8",
  legend: "#64748b",
}

const tooltipBase = {
  backgroundColor: "#ffffff",
  borderColor: "#e6eaf1",
  borderWidth: 1,
  padding: [8, 12],
  textStyle: { color: "#0f172a", fontSize: 12 },
  extraCssText: "box-shadow: 0 8px 24px rgba(15,23,42,.1); border-radius: 8px;",
}

async function load() {
  try {
    ov.value = await api.getOverview()
    updatedAt.value = fmtNow()
  } catch (e) {
    ElMessage.error("加载总览失败：" + (e as Error).message)
  } finally {
    loading.value = false
  }
}

async function loadModules() {
  try {
    modules.value = await api.getModules()
  } catch {
    /* 非管理员或无权限时静默 */
  }
}

function fmtNow() {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, "0")
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

const hasTrend = computed(() => (ov.value?.trend ?? []).some((d) => d.total > 0))
const hasAccount = computed(() => (ov.value?.by_account ?? []).length > 0)

const trendOption = computed(() => {
  const t = ov.value?.trend ?? []
  return {
    tooltip: { ...tooltipBase, trigger: "axis", axisPointer: { type: "line", lineStyle: { color: "#dbe1ea" } } },
    legend: {
      data: ["尝试", "成功"],
      left: 0,
      top: 0,
      itemWidth: 9,
      itemHeight: 9,
      itemGap: 18,
      icon: "circle",
      textStyle: { color: C.legend, fontSize: 12 },
    },
    grid: { left: 4, right: 12, top: 38, bottom: 2, containLabel: true },
    xAxis: {
      type: "category",
      boundaryGap: false,
      data: t.map((d) => (d.date.length >= 10 ? d.date.slice(5) : d.date)),
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: C.text, fontSize: 11, margin: 12 },
    },
    yAxis: {
      type: "value",
      minInterval: 1,
      splitLine: { lineStyle: { color: C.grid, type: "dashed" } },
      axisLabel: { color: C.text, fontSize: 11 },
    },
    series: [
      {
        name: "尝试",
        type: "line",
        smooth: true,
        symbol: "circle",
        symbolSize: 5,
        showSymbol: false,
        data: t.map((d) => d.total),
        itemStyle: { color: C.gray },
        lineStyle: { width: 1.5, color: C.gray, type: "dashed" },
      },
      {
        name: "成功",
        type: "line",
        smooth: true,
        symbol: "circle",
        symbolSize: 5,
        showSymbol: false,
        data: t.map((d) => d.success),
        itemStyle: { color: C.primary },
        lineStyle: { width: 2.5, color: C.primary },
        areaStyle: {
          color: {
            type: "linear",
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: "rgba(37, 99, 235, 0.18)" },
              { offset: 1, color: "rgba(37, 99, 235, 0.02)" },
            ],
          },
        },
      },
    ],
  }
})

const accountOption = computed(() => {
  const a = ov.value?.by_account ?? []
  return {
    tooltip: { ...tooltipBase, trigger: "axis", axisPointer: { type: "shadow" } },
    grid: { left: 4, right: 12, top: 16, bottom: 2, containLabel: true },
    xAxis: {
      type: "category",
      data: a.map((x) => x.name),
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: C.text, fontSize: 11, interval: 0, rotate: a.length > 5 ? 30 : 0 },
    },
    yAxis: {
      type: "value",
      minInterval: 1,
      splitLine: { lineStyle: { color: C.grid, type: "dashed" } },
      axisLabel: { color: C.text, fontSize: 11 },
    },
    series: [
      {
        type: "bar",
        data: a.map((x) => x.count),
        itemStyle: {
          color: C.primary,
          borderRadius: [6, 6, 0, 0],
        },
        barMaxWidth: 34,
      },
    ],
  }
})

function fmtTime(iso: string) {
  if (!iso) return ""
  return new Date(iso).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  })
}

onMounted(() => {
  load()
  loadModules()
})
usePolling(load, 10000, false)
</script>

<template>
  <div class="dash">
    <PageHeader
      title="总览"
      :desc="`实时监控红包秒包运行状态 · 最近更新 ${updatedAt || '—'}`"
    />

    <el-skeleton v-if="loading && !ov" :rows="8" animated />

    <template v-else-if="ov">
      <!-- KPI -->
      <div class="kpi-grid">
        <StatCard
          label="运行账号"
          :value="ov.accounts.running"
          :total="ov.accounts.total"
          :sub="`共 ${ov.accounts.total} 个账号，${ov.accounts.running} 个监听中`"
          tone="primary"
        >
          <template #icon><el-icon><Connection /></el-icon></template>
        </StatCard>
        <StatCard
          label="今日成功"
          :value="ov.today.success"
          :total="ov.today.total"
          :sub="`成功率 ${ov.today.success_rate}%`"
          tone="success"
        >
          <template #icon><el-icon><Present /></el-icon></template>
        </StatCard>
        <StatCard
          label="福利来池"
          :value="ov.pool.available"
          :total="ov.pool.pool_size"
          :sub="`池内可用 token ${ov.pool.available} 个`"
          tone="warning"
        >
          <template #icon><el-icon><Coin /></el-icon></template>
        </StatCard>
        <StatCard
          label="累计成功"
          :value="ov.totals.success"
          :sub="`共 ${ov.totals.total} 次尝试`"
          tone="info"
        >
          <template #icon><el-icon><TrophyBase /></el-icon></template>
        </StatCard>
      </div>

      <!-- 趋势 + 模块状态 -->
      <div class="panel-grid">
        <el-card shadow="never" class="panel panel--wide">
          <template #header>
            <div class="panel-head">
              <span class="ch-title">近 7 天领取趋势</span>
              <router-link to="/records" class="more-link">更多 ›</router-link>
            </div>
          </template>
          <VChart v-if="hasTrend" :option="trendOption" autoresize class="chart" />
          <el-empty v-else description="近 7 日暂无领取数据" :image-size="70" />
        </el-card>

        <el-card shadow="never" class="panel">
          <template #header>
            <div class="panel-head">
              <span class="ch-title">红包模块状态</span>
              <router-link v-if="isAdmin" to="/modules" class="more-link">更多 ›</router-link>
            </div>
          </template>
          <div v-if="modules.length" class="module-list">
            <div v-for="m in modules" :key="m.key" class="module-row">
              <span class="module-name">{{ m.label }}</span>
              <span class="module-pill" :class="m.enabled ? 'module-pill--on' : 'module-pill--off'">
                {{ m.enabled ? "启用" : "停用" }}
              </span>
            </div>
          </div>
          <el-empty v-else description="暂无模块数据" :image-size="60" />
        </el-card>
      </div>

      <!-- 账号战绩 + 最近成功 -->
      <div class="panel-grid">
        <el-card shadow="never" class="panel panel--wide">
          <template #header>
            <div class="panel-head">
              <span class="ch-title">账号战绩（成功数）</span>
            </div>
          </template>
          <VChart v-if="hasAccount" :option="accountOption" autoresize class="chart" />
          <el-empty v-else description="暂无成功记录" :image-size="70" />
        </el-card>

        <el-card shadow="never" class="panel">
          <template #header>
            <div class="panel-head">
              <span class="ch-title">最近成功</span>
            </div>
          </template>
          <div v-if="ov.recent.length" class="recent">
            <div v-for="r in ov.recent" :key="r.id" class="recent-item">
              <div class="recent-main">
                <span class="recent-acct">{{ r.account_name }}</span>
                <el-tag v-if="r.wallet" class="tag-wallet" size="small">
                  {{ WALLET_LABEL[r.wallet] || r.wallet }}
                </el-tag>
                <span class="recent-amount tnum">{{ r.amount || "" }}</span>
              </div>
              <div class="recent-sub">
                <span class="recent-chat">{{ r.chat || KIND_LABEL[r.kind] || "" }}</span>
                <span class="recent-time">{{ fmtTime(r.created_at) }}</span>
              </div>
            </div>
          </div>
          <el-empty v-else description="暂无成功记录" :image-size="70" />
        </el-card>
      </div>
    </template>
  </div>
</template>

<style scoped>
.dash {
  display: flex;
  flex-direction: column;
}

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: var(--app-gap);
  margin-bottom: var(--app-gap);
}

.panel-grid {
  display: grid;
  grid-template-columns: 2fr 1fr;
  gap: var(--app-gap);
  margin-bottom: var(--app-gap);
}

.panel {
  border-radius: var(--app-radius);
}

.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.ch-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.more-link {
  font-size: 12.5px;
  color: var(--el-text-color-secondary);
  transition: color 0.15s;
}

.more-link:hover {
  color: var(--el-color-primary);
}

.chart {
  height: 280px;
  width: 100%;
}

/* 模块状态行 */
.module-list {
  display: flex;
  flex-direction: column;
}

.module-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 2px;
  border-bottom: 1px solid var(--el-border-color-extra-light);
}

.module-row:last-child {
  border-bottom: none;
}

.module-name {
  font-size: 13.5px;
  color: var(--el-text-color-primary);
}

.module-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  line-height: 18px;
  flex-shrink: 0;
}

.module-pill--on {
  background: #ecfdf5;
  color: #15803d;
}

.module-pill--off {
  background: #f1f5f9;
  color: #94a3b8;
}

/* 最近成功 */
.recent {
  display: flex;
  flex-direction: column;
}

.recent-item {
  padding: 10px 0;
  border-bottom: 1px solid var(--el-border-color-extra-light);
}

.recent-item:last-child {
  border-bottom: none;
}

.recent-main {
  display: flex;
  align-items: center;
  gap: 8px;
}

.recent-acct {
  font-weight: 500;
  font-size: 13px;
  color: var(--el-text-color-primary);
}

.recent-amount {
  margin-left: auto;
  color: var(--el-color-success);
  font-weight: 600;
  font-size: 13px;
}

.recent-sub {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  margin-top: 4px;
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.recent-chat {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 60%;
}

@media (max-width: 1100px) {
  .kpi-grid {
    grid-template-columns: repeat(2, 1fr);
  }
  .panel-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 480px) {
  .kpi-grid {
    grid-template-columns: 1fr;
  }
}
</style>

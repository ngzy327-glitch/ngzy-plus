<script setup lang="ts">
import { computed, onMounted, ref, reactive } from "vue"
import { Refresh, Connection, Setting, Edit, Lightning } from "@element-plus/icons-vue"
import { ElMessage, ElMessageBox } from "element-plus"
import { fingerprint } from "@/api"
import type { DeviceTemplate } from "@/api/fingerprint"
import PageHeader from "@/components/PageHeader.vue"

type Account = Awaited<ReturnType<typeof fingerprint.accounts>>[number]
type Template = Record<string, DeviceTemplate>
const drawerOpen = computed(() => !!selected.value)
function closeDrawer() { selected.value = null }

const accounts = ref<Account[]>([])
const templates = ref<Record<string, DeviceTemplate>>({})
const loading = ref(true)
const selected = ref<Account | null>(null)
const logs = ref<any[]>([])

async function load() {
  loading.value = true
  try {
    accounts.value = await fingerprint.accounts()
    templates.value = await fingerprint.templates()
  } catch (e) {
    ElMessage.error("加载失败: " + (e as Error).message)
  } finally {
    loading.value = false
  }
}
onMounted(load)

async function toggle(a: Account) {
  try {
    const r = await fingerprint.toggle(a.id, !a.fingerprint_enabled)
    a.fingerprint_enabled = r.fingerprint_enabled
    ElMessage.success(r.fingerprint_enabled ? "指纹已启用" : "指纹已关闭")
  } catch (e) { ElMessage.error((e as Error).message) }
}

async function checkIp(a: Account) {
  try {
    const r = await fingerprint.ip(a.id)
    ElMessageBox.alert(
      `<b>账号:</b> ${a.name ?? a.username ?? a.phone}<br>
       <b>出口 IP:</b> ${r.ip ?? "未知"}<br>
       <b>代理:</b> ${r.proxy ?? "直连"}<br>
       <b>状态:</b> ${r.ok ? "✅ OK" : "❌ " + (r.error ?? "失败")}`,
      "出口 IP 检测", { dangerouslyUseHTMLString: true }
    )
  } catch (e) { ElMessage.error((e as Error).message) }
}

async function test(a: Account) {
  try {
    const r = await fingerprint.test(a.id)
    ElMessageBox.alert(
      `<b>运行中:</b> ${r.running}<br><b>说明:</b> ${r.note}`,
      "指纹匹配度测试", { dangerouslyUseHTMLString: true }
    )
  } catch (e) { ElMessage.error((e as Error).message) }
}

function openLogs(a: Account) {
  selected.value = a
  logs.value = []
  fingerprint.logs(a.id, 20).then((d: any[]) => logs.value = d).catch((e) => ElMessage.error((e as Error).message))
}

async function applyTemplate(a: Account, name: string) {
  const tpl = templates.value[name]
  if (!tpl) return
  try {
    await fingerprint.update(a.id, { device_json: tpl, fingerprint_enabled: true })
    a.device_json = tpl as any
    a.fingerprint_enabled = true
    ElMessage.success(`已应用: ${name}`)
  } catch (e) { ElMessage.error((e as Error).message) }
}
</script>

<template>
  <PageHeader title="指纹状态" subtitle="设备指纹 · 独立 IP · 领取日志">
    <el-button :icon="Refresh" @click="load">刷新</el-button>
  </PageHeader>

  <el-table :data="accounts" v-loading="loading" stripe>
    <el-table-column label="启用" width="90" align="center">
      <template #default="{ row }">
        <el-switch :model-value="row.fingerprint_enabled" @update:model-value="toggle(row)" />
      </template>
    </el-table-column>
    <el-table-column prop="name" label="账号" width="160">
      <template #default="{ row }">
        <b>{{ row.name ?? row.username ?? row.phone }}</b><br>
        <span style="color:#888;font-size:11px">{{ row.status }}</span>
      </template>
    </el-table-column>
    <el-table-column label="设备模型" min-width="200">
      <template #default="{ row }">
        <span v-if="row.device_json?.device_model">{{ row.device_json.device_model }} / {{ row.device_json.system_version }}</span>
        <span v-else style="color:#aaa">未配置</span>
      </template>
    </el-table-column>
    <el-table-column label="出口 IP / 代理" min-width="180">
      <template #default="{ row }">
        <span style="font-family:monospace;font-size:12px">{{ row.proxy ?? "直连" }}</span>
      </template>
    </el-table-column>
    <el-table-column label="AI 路径" width="80" align="center">
      <template #default="{ row }">
        <el-tag v-if="row.ai_enabled" type="success" effect="dark">AI</el-tag>
        <span v-else style="color:#aaa">OFF</span>
      </template>
    </el-table-column>
    <el-table-column label="运行中" width="90" align="center">
      <template #default="{ row }">
        <el-tag v-if="row.running" type="success" effect="dark">●</el-tag>
        <span v-else style="color:#aaa">○</span>
      </template>
    </el-table-column>
    <el-table-column label="指纹模板" min-width="240">
      <template #default="{ row }">
        <el-dropdown trigger="click">
          <el-button size="small" :icon="Setting">套模板 ▾</el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item v-for="(tpl, name) in templates" :key="name"
                @click="applyTemplate(row, name)">{{ name }}</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </template>
    </el-table-column>
    <el-table-column label="操作" width="220" fixed="right">
      <template #default="{ row }">
        <el-button size="small" :icon="Connection" @click="checkIp(row)">查IP</el-button>
        <el-button size="small" :icon="Lightning" @click="test(row)">测试</el-button>
        <el-button size="small" :icon="Edit" @click="openLogs(row)">日志</el-button>
      </template>
    </el-table-column>
  </el-table>

  <!-- 日志抽屉 -->
  <el-drawer v-model="drawerOpen" @update:model-value="(v: boolean) => !v && closeDrawer()" :title="`领取日志 · ${selected?.name ?? selected?.username ?? ''}`" size="620px">
    <el-table :data="logs" v-loading="!logs.length && selected" stripe>
      <el-table-column prop="created_at" label="时间" width="170" />
      <el-table-column prop="chat_title" label="群" min-width="120" />
      <el-table-column prop="kind" label="类型" width="90" />
      <el-table-column prop="amount" label="金额" width="100" />
      <el-table-column label="路径" width="70">
        <template #default="{ row }">
          <el-tag :type="row.path === 'AI' ? 'warning' : 'info'" effect="dark" size="small">{{ row.path }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="结果" width="70">
        <template #default="{ row }">
          <span v-if="row.ok" style="color:#16a34a">✅</span>
          <span v-else style="color:#ef4444">❌</span>
        </template>
      </el-table-column>
    </el-table>
  </el-drawer>
</template>

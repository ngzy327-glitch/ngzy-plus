<script setup lang="ts">
import { onMounted, ref } from "vue"
import { Refresh, VideoPause, Edit } from "@element-plus/icons-vue"
import { ElMessage, ElMessageBox } from "element-plus"
import { thinkpacket } from "@/api"
import PageHeader from "@/components/PageHeader.vue"

type Trigger = Awaited<ReturnType<typeof thinkpacket.triggers>>[number]

const triggers = ref<Trigger[]>([])
const loading = ref(true)
const expanded = ref<number | null>(null)

async function load() {
  loading.value = true
  try { triggers.value = await thinkpacket.triggers(100) }
  catch (e) { ElMessage.error((e as Error).message) }
  finally { loading.value = false }
}
onMounted(load)

function expand(id: number) {
  expanded.value = expanded.value === id ? null : id
}

async function retry(t: Trigger) {
  try {
    await thinkpacket.retry(t.id)
    t.status = "pending"
    ElMessage.success("已标记重试")
  } catch (e) { ElMessage.error((e as Error).message) }
}

function statusTag(s: string) {
  if (s === "success") return { type: "success" as const, label: "✅ 成功" }
  if (s === "fail") return { type: "danger" as const, label: "❌ 失败" }
  return { type: "warning" as const, label: "⏳ 待处理" }
}
</script>

<template>
  <PageHeader title="思考红包" subtitle="AI 自动解题 · FAST/AI 分流">
    <el-button :icon="Refresh" @click="load">刷新</el-button>
  </PageHeader>

  <el-alert type="info" :closable="false" show-icon class="mb-4">
    <b>工作流:</b> 红包进来 → red captcha claimer 尝试解题 → <b>解不出</b>（单 emoji / 常识题 / 多步验证）→ fasi AI 思考 → 产出 <code>button_index</code> → red 快路径点按钮领取。点 <b>展开</b> 看 AI 完整思考过程。
  </el-alert>

  <el-table :data="triggers" v-loading="loading" stripe>
    <el-table-column label="展开" width="70" align="center">
      <template #default="{ row }">
        <el-button link type="primary" @click="expand(row.id)">{{ expanded === row.id ? '▾' : '▸' }}</el-button>
      </template>
    </el-table-column>
    <el-table-column prop="chat_title" label="群" min-width="160" />
    <el-table-column prop="account_name" label="账号" width="120" />
    <el-table-column prop="kind" label="类型" width="100" />
    <el-table-column label="状态" width="110">
      <template #default="{ row }">
        <el-tag :type="statusTag(row.status).type" effect="dark">{{ statusTag(row.status).label }}</el-tag>
      </template>
    </el-table-column>
    <el-table-column prop="created_at" label="时间" width="170" />
    <el-table-column label="操作" width="100" fixed="right">
      <template #default="{ row }">
        <el-button size="small" @click="retry(row)">重试</el-button>
      </template>
    </el-table-column>

    <el-table-column label="AI 思考" min-width="400">
      <template #default="{ row }">
        <div style="background:#f6f8fa;padding:12px;border-radius:6px;font-size:13px">
          <div><b>红包原文:</b> {{ row.original_text }}</div>
          <div style="margin-top:6px"><b>AI 决策:</b>
            <span v-if="row.ai_decision" style="color:#0ea5e9;font-family:monospace">
              {{ JSON.stringify(row.ai_decision) }}
            </span>
            <span v-else style="color:#aaa">—</span>
          </div>
          <div style="margin-top:6px" v-if="row.ai_reasoning">
            <b>AI 思考:</b> {{ row.ai_reasoning }}
          </div>
          <div style="margin-top:6px;color:#888" v-if="row.result_msg">
            <b>结果:</b> {{ row.result_msg }}
          </div>
        </div>
      </template>
    </el-table-column>
  </el-table>
</template>

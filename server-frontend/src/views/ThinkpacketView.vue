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

// 思考红包独立策略
const cfg = ref({ enabled: false, wallet_whitelist: "kpay", min_per_packet: "kpay:10", qa_bank: "" })
const saving = ref(false)

async function loadCfg() {
  try { cfg.value = await thinkpacket.config() }
  catch (e) { ElMessage.error((e as Error).message) }
}

async function saveCfg() {
  saving.value = true
  try {
    await thinkpacket.saveConfig(cfg.value)
    ElMessage.success("已保存，运行中的账号即时生效")
  } catch (e) { ElMessage.error((e as Error).message) }
  finally { saving.value = false }
}

async function load() {
  loading.value = true
  try { triggers.value = await thinkpacket.triggers(100) }
  catch (e) { ElMessage.error((e as Error).message) }
  finally { loading.value = false }
}
onMounted(() => { load(); loadCfg() })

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
  <PageHeader title="思考红包" desc="AI 自动解题 · FAST/AI 分流">
    <el-button :icon="Refresh" @click="load">刷新</el-button>
  </PageHeader>

  <el-alert type="info" :closable="false" show-icon class="mb-4">
    <b>工作流:</b> 红包进来 → red captcha claimer 尝试解题 → <b>解不出</b>（单 emoji / 常识题 / 多步验证）→ fasi AI 思考 → 产出 <code>button_index</code> → red 快路径点按钮领取。点 <b>展开</b> 看 AI 完整思考过程。
  </el-alert>

  <el-card class="mb-4" shadow="never">
    <template #header>
      <div class="strategy-header">
        <b>思考红包独立策略</b>
        <div class="strategy-actions">
          <el-switch v-model="cfg.enabled" active-text="启用" />
          <el-button type="primary" size="small" :loading="saving" @click="saveCfg">保存</el-button>
        </div>
      </div>
    </template>
    <el-form label-width="120px" :disabled="!cfg.enabled">
      <el-form-item label="接管钱包">
        <el-input v-model="cfg.wallet_whitelist" placeholder="kpay" />
        <div class="cfg-hint">命中这些钱包的红包<b>完全绕过主屏蔽策略</b>（关键词/币种/金额/钱包黑名单/条件全部不生效），由思考红包独占处理。逗号分隔，小写。</div>
      </el-form-item>
      <el-form-item label="单包最低金额">
        <el-input v-model="cfg.min_per_packet" placeholder="kpay:10" />
        <div class="cfg-hint">格式 <code>钱包:金额</code>，单个红包 = 总金额 ÷ 份数，低于该值不抢。多个用逗号分隔，如 <code>kpay:10,okpay:5</code>。</div>
      </el-form-item>
      <el-form-item label="答题库">
        <el-input
          v-model="cfg.qa_bank"
          type="textarea"
          :rows="6"
          placeholder="南宫频道官方用户名=NG99/ng99"
        />
        <div class="cfg-hint">
          每行一条 <code>问题关键词=答案1/答案2</code>。红包问题里包含该关键词时，直接用答案去匹配按钮文字（忽略大小写/空格/@/括号），<b>命中即点、秒级完成、不调 AI</b>。新增条目直接追加一行即可。
        </div>
      </el-form-item>
    </el-form>
  </el-card>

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
        <div class="ai-box">
          <div class="ai-row"><b>红包原文:</b> <span class="ai-text">{{ row.original_text }}</span></div>
          <div class="ai-row">
            <b>AI 决策:</b>
            <span v-if="row.ai_decision" class="ai-decision">{{ JSON.stringify(row.ai_decision) }}</span>
            <span v-else class="ai-muted">—</span>
          </div>
          <div class="ai-row" v-if="row.ai_reasoning">
            <b>AI 思考:</b> <span class="ai-text">{{ row.ai_reasoning }}</span>
          </div>
          <div class="ai-row ai-result" v-if="row.result_msg">
            <b>结果:</b> {{ row.result_msg }}
          </div>
        </div>
      </template>
    </el-table-column>
  </el-table>
</template>

<style scoped>
.strategy-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.strategy-actions {
  display: flex;
  align-items: center;
  gap: 12px;
}

.cfg-hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.6;
}

.cfg-hint code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  background: rgba(255, 255, 255, 0.06);
  padding: 1px 5px;
  border-radius: 4px;
  color: #c4cfdf;
}

/* AI 思考面板 */
.ai-box {
  background: var(--bg-elevated, #1b2940);
  border: 1px solid rgba(255, 255, 255, 0.07);
  border-radius: 8px;
  padding: 12px;
  font-size: 13px;
  line-height: 1.6;
}

.ai-row {
  margin-top: 6px;
}

.ai-row:first-child {
  margin-top: 0;
}

.ai-row b {
  color: var(--el-text-color-primary);
}

.ai-text {
  color: var(--el-text-color-regular);
}

.ai-decision {
  color: #22d3ee;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.ai-muted {
  color: var(--el-text-color-secondary);
}

.ai-result {
  color: var(--el-text-color-secondary);
}
</style>
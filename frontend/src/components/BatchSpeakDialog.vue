<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue"

import { api, type SpeakJob } from "@/api"
import { getUser } from "@/lib/auth"
import type { Account } from "@/types"

const props = defineProps<{ modelValue: boolean; accounts: Account[] }>()
const emit = defineEmits<{
  "update:modelValue": [boolean]
  success: []
}>()

const visible = ref(props.modelValue)
watch(
  () => props.modelValue,
  (v) => {
    visible.value = v
    if (v) reset()
  }
)
watch(visible, (v) => emit("update:modelValue", v))

const me = getUser()

// ── 账号选择（规则与批量加群一致） ──
const selected = ref<Set<number>>(new Set())
const keyword = ref("")

// 我的账号：管理员=owner_id 是自己；子账户=列表里全部
const myAccountIds = computed(() =>
  props.accounts
    .filter((a) => !me?.is_admin || a.owner_id === me?.id)
    .map((a) => a.id)
)

const filteredAccounts = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  if (!kw) return props.accounts
  return props.accounts.filter((a) =>
    [a.name, a.username, a.phone, a.owner_name]
      .filter(Boolean)
      .some((v) => String(v).toLowerCase().includes(kw))
  )
})

function isMine(a: Account) {
  return !me?.is_admin || a.owner_id === me?.id
}

function toggle(a: Account) {
  const s = new Set(selected.value)
  if (s.has(a.id)) s.delete(a.id)
  else s.add(a.id)
  selected.value = s
}

function selectAllMine() {
  selected.value = new Set(myAccountIds.value)
}

function selectAll() {
  selected.value = new Set(props.accounts.map((a) => a.id))
}

function clearAll() {
  selected.value = new Set()
}

const mineSelected = computed(
  () => myAccountIds.value.filter((id) => selected.value.has(id)).length
)
const otherSelected = computed(() => selected.value.size - mineSelected.value)

// ── 任务表单 ──
const group = ref("")
const text = ref("")
const delay = ref(3)
const submitting = ref(false)

// ── 进度轮询 ──
const job = ref<SpeakJob | null>(null)
const jobErr = ref("")
let pollTimer: ReturnType<typeof setTimeout> | null = null

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

onUnmounted(stopPoll)

function reset() {
  stopPoll()
  // 默认勾选：自己添加的账号全选；子账户的号不勾
  selected.value = new Set(myAccountIds.value)
  keyword.value = ""
  group.value = ""
  text.value = ""
  delay.value = 3
  submitting.value = false
  job.value = null
  jobErr.value = ""
}

async function submit() {
  const ids = [...selected.value]
  if (!ids.length) {
    ElMessage.error("请选择至少一个账号")
    return
  }
  if (!group.value.trim()) {
    ElMessage.error("请填写目标群链接或 @用户名")
    return
  }
  if (!text.value.trim()) {
    ElMessage.error("请填写发言内容")
    return
  }
  submitting.value = true
  job.value = null
  jobErr.value = ""
  try {
    const r = await api.speakBatch(ids, group.value.trim(), text.value.trim(), delay.value)
    ElMessage.success(`任务已提交：${r.total} 个账号逐个发送`)
    poll(r.job_id)
  } catch (e) {
    jobErr.value = (e as Error).message
    ElMessage.error((e as Error).message)
  } finally {
    submitting.value = false
  }
}

function poll(jobId: string) {
  const tick = async () => {
    try {
      const j = await api.speakJob(jobId)
      job.value = j
      if (j.state === "done") {
        const sent = j.accounts.filter((a) => a.status === "sent").length
        ElMessage.success(`批量发言完成：${sent}/${j.total} 个账号发送成功`)
        emit("success")
        return
      }
    } catch {
      // 轮询失败静默重试
    }
    pollTimer = setTimeout(tick, 1500)
  }
  tick()
}

function statusText(s: string) {
  switch (s) {
    case "sent":
      return "已发送"
    case "skipped":
      return "已跳过"
    case "invalid":
      return "群无效"
    case "failed":
      return "失败"
    case "running":
      return "发送中"
    default:
      return s
  }
}

function statusTagType(s: string) {
  if (s === "sent") return "success"
  if (s === "skipped") return "info"
  if (s === "invalid") return "warning"
  if (s === "running") return "primary"
  return "danger"
}

const progress = computed(() =>
  job.value && job.value.total
    ? Math.round((job.value.done / job.value.total) * 100)
    : 0
)

const dialogTitle = computed(() =>
  job.value ? "批量发言 · 执行结果" : "批量发言"
)

function close() {
  visible.value = false
}
</script>

<template>
  <el-dialog v-model="visible" :title="dialogTitle" width="720px" top="6vh">
    <p class="dialog-desc">
      指定一批账号，向同一个群发送一条文本消息。目标群填 @用户名、t.me/用户名（公开群）或群数字 ID
      （-100 开头，下方群组列表可复制；私有群需账号已在群内）。不在群里的账号会自动跳过并在结果中标注。
      账号之间按随机间隔发送，降低风控风险。子账户只能操作自己添加的账号。
    </p>

    <!-- 表单（提交后隐藏，切换到进度视图） -->
    <div v-if="!job" class="pane">
      <label class="field-label">目标群（@用户名 或 t.me 链接）</label>
      <el-input
        v-model="group"
        placeholder="@some_group / https://t.me/some_group / -1001234567890"
        clearable
      />
      <div class="field-hint">
        邀请链接（t.me/+xxx）不能用于发言，请先用「批量加群」入群。
      </div>

      <label class="field-label">发言内容</label>
      <el-input
        v-model="text"
        type="textarea"
        :rows="4"
        maxlength="4000"
        show-word-limit
        placeholder="要发送到群里的文本内容，所有选中账号各发一条"
      />

      <label class="field-label">账号间隔（秒）</label>
      <el-input-number v-model="delay" :min="0.1" :max="10" :step="0.1" :precision="1" />
      <div class="field-hint">
        每个账号之间的基础间隔（0.1~10 秒，实际按 0.6~1.4 倍随机抖动）。间隔越小越快，但越容易被限流，建议 ≥1 秒。
      </div>

      <label class="field-label">
        选择账号（已选 {{ selected.size }} 个）
      </label>
      <div class="acc-toolbar">
        <el-input
          v-model="keyword"
          placeholder="搜索账号名 / 手机号 / 归属"
          clearable
          class="acc-search"
        />
        <el-button link type="primary" @click="selectAllMine">勾选我的账号</el-button>
        <el-button v-if="me?.is_admin" link @click="selectAll">全选</el-button>
        <el-button link @click="clearAll">清空</el-button>
      </div>
      <div class="acc-list">
        <div
          v-for="a in filteredAccounts"
          :key="a.id"
          class="acc-row"
          :class="{ checked: selected.has(a.id) }"
          @click="toggle(a)"
        >
          <el-checkbox
            :model-value="selected.has(a.id)"
            @click.stop
            @change="toggle(a)"
          />
          <span class="acc-name">{{ a.name || a.phone }}</span>
          <span class="acc-sub">{{ a.phone }}</span>
          <el-tag v-if="me?.is_admin" size="small" :type="isMine(a) ? 'primary' : 'info'">
            {{ isMine(a) ? "我的" : a.owner_name || "子账户" }}
          </el-tag>
          <el-tag v-if="!a.has_session" size="small" type="danger">无会话</el-tag>
        </div>
        <div v-if="!filteredAccounts.length" class="acc-empty">没有匹配的账号</div>
      </div>
      <div v-if="me?.is_admin && otherSelected > 0" class="field-hint warn">
        ⚠️ 本次包含 {{ otherSelected }} 个子账户账号，将以它们的身份在群里发言。
      </div>
    </div>

    <!-- 进度视图 -->
    <div v-else class="pane">
      <div class="progress-row">
        <el-progress
          :percentage="progress"
          :status="job.state === 'done' ? 'success' : undefined"
        />
        <span class="progress-text">
          {{ job.done }} / {{ job.total }}
          {{ job.state === "done" ? "· 完成" : "· 进行中" }}
        </span>
      </div>
      <el-alert v-if="jobErr" :title="jobErr" type="error" :closable="false" />
      <div class="result-list">
        <div v-for="acc in job.accounts" :key="acc.account_id" class="result-item">
          <span class="acc-name">{{ acc.account_name }}</span>
          <el-tag size="small" :type="statusTagType(acc.status)">
            {{ statusText(acc.status) }}
          </el-tag>
          <span v-if="acc.error" class="item-err">{{ acc.error }}</span>
        </div>
      </div>
    </div>

    <template #footer>
      <el-button v-if="job" @click="reset">再次发起</el-button>
      <el-button @click="close">{{ job ? "关闭" : "取消" }}</el-button>
      <el-button
        v-if="!job"
        type="primary"
        :loading="submitting"
        :disabled="!selected.size || !group.trim() || !text.trim()"
        @click="submit"
      >
        开始发言
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.dialog-desc {
  margin: 0 0 12px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.pane {
  min-height: 120px;
}

.field-label {
  display: block;
  margin: 14px 0 6px;
  font-size: 13px;
  font-weight: 500;
}

.field-hint {
  margin-top: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.field-hint.warn {
  color: var(--el-color-warning);
  margin-top: 10px;
}

.acc-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

.acc-search {
  width: 220px;
}

.acc-list {
  max-height: 260px;
  overflow-y: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}

.acc-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 10px;
  cursor: pointer;
  border-bottom: 1px solid var(--el-border-color-extra-light);
}

.acc-row:last-child {
  border-bottom: none;
}

.acc-row.checked {
  background: var(--el-color-primary-light-9);
}

.acc-row:hover {
  background: var(--el-fill-color-light);
}

.acc-name {
  font-size: 13px;
  min-width: 120px;
}

.acc-sub {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  flex: 1;
}

.acc-empty {
  padding: 16px;
  text-align: center;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.progress-row {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}

.progress-row :deep(.el-progress) {
  flex: 1;
}

.progress-text {
  font-size: 13px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.result-list {
  max-height: 380px;
  overflow-y: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 6px 10px;
}

.result-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 5px 0;
  border-bottom: 1px solid var(--el-border-color-extra-light);
  font-size: 13px;
}

.result-item:last-child {
  border-bottom: none;
}

.item-err {
  font-size: 12px;
  color: var(--el-color-danger);
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>

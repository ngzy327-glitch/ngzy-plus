<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue"

import { api, type JoinJob } from "@/api"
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

// ── 账号选择 ──
const selected = ref<Set<number>>(new Set())
const keyword = ref("")

// 我的账号（登录用户自己添加的）：管理员=owner_id 是自己；子账户=列表里全部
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
const otherSelected = computed(
  () => selected.value.size - mineSelected.value
)

// ── 任务表单 ──
const text = ref("")
const delay = ref(2)
const mute = ref(false)
const submitting = ref(false)

// 目标行数（非空非注释）
const targetCount = computed(
  () =>
    text.value
      .split("\n")
      .map((l) => l.trim())
      .filter((l) => l && !l.startsWith("#")).length
)

// ── 进度轮询 ──
const job = ref<JoinJob | null>(null)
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
  // 默认勾选：自己添加的账号全选；子账户的号不勾（子账户本来就只能看到自己的）
  selected.value = new Set(myAccountIds.value)
  keyword.value = ""
  text.value = ""
  delay.value = 2
  mute.value = false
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
  if (!targetCount.value) {
    ElMessage.error("请粘贴至少一个群链接或 @用户名")
    return
  }
  submitting.value = true
  job.value = null
  jobErr.value = ""
  try {
    const r = await api.joinBatch(ids, text.value, delay.value, mute.value)
    ElMessage.success(
      `任务已提交：${ids.length} 个账号 × ${r.total} 次加入${mute.value ? "（加入后自动静音）" : ""}`
    )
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
      const j = await api.joinJob(jobId)
      job.value = j
      if (j.state === "done") {
        const joined = j.accounts.reduce(
          (n, a) => n + a.items.filter((it) => it.status === "joined").length,
          0
        )
        const muted = j.accounts.reduce(
          (n, a) => n + a.items.filter((it) => it.muted === "ok").length,
          0
        )
        ElMessage.success(
          `批量加群完成：新加入 ${joined} 个群${j.mute ? `，静音成功 ${muted} 个` : ""}`
        )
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
    case "joined":
      return "已加入"
    case "already":
      return "已在群中"
    case "invalid":
      return "链接无效"
    case "failed":
      return "失败"
    default:
      return s
  }
}

function statusTagType(s: string) {
  if (s === "joined") return "success"
  if (s === "already") return "info"
  if (s === "invalid") return "warning"
  return "danger"
}

const progress = computed(() =>
  job.value && job.value.total
    ? Math.round((job.value.done / job.value.total) * 100)
    : 0
)

const dialogTitle = computed(() =>
  job.value ? "批量加群 · 执行结果" : "批量加群"
)

function close() {
  visible.value = false
}
</script>

<template>
  <el-dialog v-model="visible" :title="dialogTitle" width="720px" top="6vh">
    <p class="dialog-desc">
      把一批群/频道交给多个账号并发加入。支持 @用户名、t.me/xxx、t.me/+hash
      邀请链接，每行一个。子账户只能操作自己添加的账号。可勾选「加入后静音」，
      加群成功即自动设为免打扰。
    </p>

    <!-- 表单（提交后隐藏，切换到进度视图） -->
    <div v-if="!job" class="pane">
      <label class="field-label">群链接 / 用户名</label>
      <el-input
        v-model="text"
        type="textarea"
        :rows="7"
        placeholder="@some_group&#10;https://t.me/some_channel&#10;https://t.me/+AbCdEfHash&#10;# 注释行会被忽略"
      />
      <div class="field-hint">
        识别到 <b>{{ targetCount }}</b> 个目标，单次最多 200 个。
      </div>

      <label class="field-label">加入间隔（秒）</label>
      <el-input-number v-model="delay" :min="0.5" :max="10" :step="0.5" />
      <div class="field-hint">
        同一账号内逐个加入的间隔，防止触发 Telegram 限流。
      </div>

      <label class="field-label">加入后静音（免打扰）</label>
      <div class="mute-row">
        <el-switch v-model="mute" />
        <span class="mute-hint">
          开启后，每个账号成功加入的群会自动设为永久静音，客户端不再弹通知；
          不影响机器人收消息、抢红包。默认关闭。
        </span>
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
        ⚠️ 本次包含 {{ otherSelected }} 个子账户账号，加群将使用它们的身份执行。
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
        <div v-for="acc in job.accounts" :key="acc.account_id" class="result-acc">
          <div class="result-acc-title">
            {{ acc.account_name }}
            <el-tag v-if="acc.error" size="small" type="danger">{{ acc.error }}</el-tag>
          </div>
          <div
            v-for="(it, i) in acc.items"
            :key="i"
            class="result-item"
          >
            <code class="mono">{{ it.raw }}</code>
            <el-tag size="small" :type="statusTagType(it.status)">
              {{ statusText(it.status) }}
            </el-tag>
            <el-tag v-if="it.muted === 'ok'" size="small" type="info">🔇 已静音</el-tag>
            <el-tag v-else-if="it.muted === 'failed'" size="small" type="warning">
              静音失败
            </el-tag>
            <el-tag v-else-if="it.muted === 'skipped'" size="small" type="info">
              静音跳过
            </el-tag>
            <span v-if="it.error" class="item-err">{{ it.error }}</span>
            <span v-else-if="it.title" class="item-title">{{ it.title }}</span>
            <span v-if="it.mute_error" class="item-err">{{ it.mute_error }}</span>
          </div>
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
        :disabled="!selected.size || !targetCount"
        @click="submit"
      >
        开始加群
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

.mute-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.mute-hint {
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
  flex: 1;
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
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.progress-row {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}

.progress-row .el-progress {
  flex: 1;
}

.progress-text {
  font-size: 13px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.result-list {
  max-height: 420px;
  overflow-y: auto;
}

.result-acc {
  margin-bottom: 12px;
}

.result-acc-title {
  font-size: 13px;
  font-weight: 500;
  margin-bottom: 4px;
  display: flex;
  align-items: center;
  gap: 8px;
}

.result-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 3px 0 3px 12px;
  font-size: 12px;
}

.item-title {
  color: var(--el-text-color-secondary);
}

.item-err {
  color: var(--el-color-danger);
}

.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>

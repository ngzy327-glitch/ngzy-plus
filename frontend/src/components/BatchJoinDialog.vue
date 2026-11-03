<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue"

import { api } from "@/api"
import { getUser } from "@/lib/auth"
import type { Account, JoinJob } from "@/types"

const props = defineProps<{
  modelValue: boolean
  accounts: Account[]
  preselect?: number[]
}>()
const emit = defineEmits<{
  (e: "update:modelValue", v: boolean): void
  (e: "done"): void
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (v: boolean) => emit("update:modelValue", v),
})

const running = ref(false)
const form = reactive({ account_ids: [] as number[], text: "", delay: 2 })
const job = ref<JoinJob | null>(null)
let timer: number | undefined

const accountOptions = computed(() =>
  props.accounts
    .filter((a) => a.has_session)
    .map((a) => ({
      id: a.id,
      label: `${a.name || a.username || a.phone}${a.running ? "" : "（未运行）"}`,
    }))
)

watch(visible, (v) => {
  if (!v) {
    stopPoll()
    return
  }
  job.value = null
  form.text = ""
  form.delay = 2
  if (props.preselect && props.preselect.length) {
    form.account_ids = props.preselect.filter((id) =>
      props.accounts.some((a) => a.id === id && a.has_session)
    )
  } else {
    // 未预选时，只默认勾选「当前登录用户自己」名下的账号，避免管理员默认勾选全平台所有号
    const me = getUser()?.id ?? null
    form.account_ids = props.accounts
      .filter(
        (a) =>
          a.has_session &&
          a.enabled &&
          a.running &&
          (me == null || a.user_id === me)
      )
      .map((a) => a.id)
  }
})

async function start() {
  if (running.value) return
  if (!form.account_ids.length) {
    ElMessage.warning("请选择至少一个账号")
    return
  }
  if (!form.text.trim()) {
    ElMessage.warning("请粘贴群链接或 @用户名")
    return
  }
  running.value = true
  try {
    const r = await api.joinGroups({
      account_ids: form.account_ids,
      text: form.text,
      delay: form.delay,
    })
    job.value = {
      id: r.job_id,
      state: "running",
      total: r.total,
      done: 0,
      created_at: Date.now() / 1000,
      accounts: [],
    }
    startPoll()
  } catch (e) {
    running.value = false
    ElMessage.error("加群失败：" + (e as Error).message)
  }
}

function startPoll() {
  stopPoll()
  timer = window.setInterval(async () => {
    if (!job.value) return
    try {
      const j = await api.getJoinJob(job.value.id)
      job.value = j
      if (j.state === "done") {
        stopPoll()
        running.value = false
        const joined = j.accounts.reduce(
          (n, a) => n + a.items.filter((it) => it.status === "joined").length,
          0
        )
        ElMessage.success(`批量加群完成，新加入 ${joined} 个`)
        emit("done")
      }
    } catch (e) {
      stopPoll()
      running.value = false
      ElMessage.error("查询进度失败：" + (e as Error).message)
    }
  }, 1500)
}

function stopPoll() {
  if (timer) {
    window.clearInterval(timer)
    timer = undefined
  }
}

function close() {
  if (running.value) return
  visible.value = false
}

const pct = computed(() => {
  const j = job.value
  if (!j || !j.total) return 0
  return Math.round((j.done / j.total) * 100)
})

const JOIN_STATUS: Record<string, { label: string; type: "success" | "info" | "danger" }> = {
  joined: { label: "已加入", type: "success" },
  already: { label: "已在群中", type: "info" },
  invalid: { label: "无效", type: "danger" },
  failed: { label: "失败", type: "danger" },
}
function statusLabel(s: string) {
  return JOIN_STATUS[s]?.label || s
}
function statusType(s: string) {
  return JOIN_STATUS[s]?.type || "info"
}
</script>

<template>
  <el-dialog
    v-model="visible"
    title="批量加群"
    width="720px"
    :close-on-click-modal="!running"
    :close-on-press-escape="!running"
    :show-close="!running"
  >
    <el-form label-position="top" :disabled="running">
      <el-form-item label="选择账号">
        <el-select
          v-model="form.account_ids"
          multiple
          filterable
          placeholder="选择要加群的账号"
          style="width: 100%"
        >
          <el-option
            v-for="a in accountOptions"
            :key="a.id"
            :label="a.label"
            :value="a.id"
          />
        </el-select>
      </el-form-item>
      <el-form-item
        label="群链接 / 用户名（每行一个，支持 @用户名、t.me/xxx、t.me/+邀请码）"
      >
        <el-input
          v-model="form.text"
          type="textarea"
          :rows="8"
          placeholder="每行一个：&#10;@groupname&#10;https://t.me/groupname&#10;https://t.me/+AbCdEfGh"
        />
      </el-form-item>
      <el-form-item label="每个账号内的加入间隔（秒，越大越安全）">
        <el-input-number v-model="form.delay" :min="1" :max="10" :step="0.5" />
      </el-form-item>
    </el-form>

    <div v-if="job" class="join-result">
      <div class="join-progress">
        <el-progress
          :percentage="pct"
          :status="job.state === 'done' ? 'success' : undefined"
        />
        <span class="join-progress-text">{{ job.done }} / {{ job.total }}</span>
      </div>
      <div v-for="a in job.accounts" :key="a.account_id" class="join-acc">
        <div class="join-acc-head">
          <span class="join-acc-name">{{ a.account_name }}</span>
          <el-tag v-if="a.status === 'error'" type="danger" size="small">
            {{ a.error || "出错" }}
          </el-tag>
          <el-tag v-else-if="a.status === 'done'" type="success" size="small">
            完成
          </el-tag>
          <el-tag v-else size="small">进行中</el-tag>
        </div>
        <div v-for="it in a.items" :key="it.raw" class="join-item">
          <el-tag :type="statusType(it.status)" size="small">
            {{ statusLabel(it.status) }}
          </el-tag>
          <span class="join-target">{{ it.raw }}</span>
          <span class="join-title">{{ it.title || "" }}</span>
          <span class="join-error">{{ it.error }}</span>
        </div>
      </div>
    </div>

    <template #footer>
      <el-button :disabled="running" @click="close">关闭</el-button>
      <el-button type="primary" :loading="running" :disabled="running" @click="start">
        开始加群
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.join-result {
  margin-top: 8px;
  max-height: 320px;
  overflow-y: auto;
  border-top: 1px dashed var(--el-border-color);
  padding-top: 12px;
}

.join-progress {
  display: flex;
  align-items: center;
  gap: 12px;
}

.join-progress :deep(.el-progress) {
  flex: 1;
}

.join-progress-text {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.join-acc {
  margin-top: 12px;
}

.join-acc-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.join-acc-name {
  font-size: 13px;
  font-weight: 600;
}

.join-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  font-size: 12px;
  border-bottom: 1px solid var(--el-fill-color-lighter);
}

.join-target {
  color: var(--el-text-color-regular);
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.join-title {
  color: var(--el-text-color-secondary);
}

.join-error {
  color: var(--el-color-danger);
  margin-left: auto;
}
</style>

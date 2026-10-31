<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { Delete, Plus, Refresh, Download, MagicStick } from "@element-plus/icons-vue"

import { api } from "@/api"
import PageHeader from "@/components/PageHeader.vue"

// doc_id 为 19 位整数，超 JS Number 精度上限，全链路用字符串（后端入参兼容字符串）
interface EmojiItem {
  doc_id: string
  character: string
  native_emoji: string | null
  note: string | null
  source: string
  created_at: string
  updated_at: string
}

interface SetEmoji {
  doc_id: string
  alt: string
  thumb_b64: string
  character: string
}

const list = ref<EmojiItem[]>([])
const loading = ref(true)
const submitting = ref(false)

// ── 方式一：从 emoji 包链接导入 ──
const setUrl = ref("")
const setLoading = ref(false)
const setEmojis = ref<SetEmoji[]>([])

// AI 识别期望类型：自动 / 数字 / 字母（明确类型能显著提升识别准确率）
const recognizeType = ref<"auto" | "digit" | "letter">("auto")
const recognizing = ref(false)

function wantDigitParam(): boolean | null {
  if (recognizeType.value === "digit") return true
  if (recognizeType.value === "letter") return false
  return null
}

/** 分片识别：每片 30 个，单请求十秒级返回，避免移动端长请求被系统/浏览器中断。 */
async function recognizeInChunks(docIds: string[], save: boolean) {
  const out: Array<{ doc_id: string; character: string }> = []
  for (let i = 0; i < docIds.length; i += 30) {
    const res = await api.recognizeEmoji({
      doc_ids: docIds.slice(i, i + 30),
      want_digit: wantDigitParam(),
      save,
      concurrency: 8,
    })
    out.push(...res.items)
  }
  return out
}

/** AI 识别整包并直接入库（无需人工填字符）。 */
async function aiRecognizeImport() {
  if (!setUrl.value.trim()) {
    ElMessage.warning("请先填写 emoji 包链接或名称")
    return
  }
  recognizing.value = true
  try {
    // 先拉包（缩略图并发下载，几秒返回），再分片识别
    if (!setEmojis.value.length) {
      const data = await api.fetchEmojiSet(setUrl.value.trim())
      setEmojis.value = data.map((d) => ({ ...d, character: d.alt || "" }))
    }
    const ids = setEmojis.value.map((e) => e.doc_id)
    if (!ids.length) {
      ElMessage.warning("该 emoji 包为空或未找到")
      return
    }
    const items = await recognizeInChunks(ids, true)
    if (!items.length) {
      ElMessage.warning(`AI 未能识别出字符（共 ${ids.length} 个），请手动填写`)
      return
    }
    ElMessage.success(
      `AI 识别并入库 ${items.length}/${ids.length} 个` +
        (items.length < ids.length ? "，未识别的可手动补" : "")
    )
    setEmojis.value = []
    setUrl.value = ""
    await load()
  } catch (e) {
    ElMessage.error("AI 识别失败：" + (e as Error).message)
  } finally {
    recognizing.value = false
  }
}

/** AI 识别已拉取的列表，回填到输入框供人工核对后再导入。 */
async function aiRecognizeFill() {
  if (!setEmojis.value.length) {
    ElMessage.warning("请先拉取 emoji 包")
    return
  }
  recognizing.value = true
  try {
    const ids = setEmojis.value.map((e) => e.doc_id)
    const items = await recognizeInChunks(ids, false)
    const map = new Map(items.map((i) => [i.doc_id, i.character]))
    setEmojis.value.forEach((e) => {
      const ch = map.get(e.doc_id)
      if (ch) e.character = ch
    })
    ElMessage.success(`AI 识别出 ${items.length}/${ids.length} 个，请核对后导入`)
  } catch (e) {
    ElMessage.error("AI 识别失败：" + (e as Error).message)
  } finally {
    recognizing.value = false
  }
}

async function fetchSet() {
  if (!setUrl.value.trim()) {
    ElMessage.warning("请输入 emoji 包链接或名称")
    return
  }
  setLoading.value = true
  try {
    const data = await api.fetchEmojiSet(setUrl.value.trim())
    setEmojis.value = data.map((d) => ({ ...d, character: d.alt || "" }))
    if (!setEmojis.value.length) {
      ElMessage.warning("该 emoji 包为空或未找到")
    } else {
      ElMessage.success(`已拉取 ${setEmojis.value.length} 个 emoji，请在右侧填入对应字符`)
    }
  } catch (e) {
    ElMessage.error("拉取失败：" + (e as Error).message)
  } finally {
    setLoading.value = false
  }
}

const setFilledCount = computed(() =>
  setEmojis.value.filter((e) => e.character.trim()).length
)

async function submitSet() {
  const items = setEmojis.value
    .filter((e) => e.character.trim())
    .map((e) => ({
      doc_id: e.doc_id,
      character: e.character.trim(),
      native_emoji: e.alt || null,
    }))
  if (!items.length) {
    ElMessage.warning("请先在 emoji 右侧填入对应字符")
    return
  }
  submitting.value = true
  try {
    const res = await api.importEmojiManual(items)
    ElMessage.success(`已导入 ${res.imported} 条映射`)
    setEmojis.value = []
    setUrl.value = ""
    await load()
  } catch (e) {
    ElMessage.error("导入失败：" + (e as Error).message)
  } finally {
    submitting.value = false
  }
}

// ── 方式二：A/B 框手动输入 ──
const boxA = ref("")
const boxB = ref("")

const pairs = computed(() => {
  const aLines = boxA.value.split(/[\s]+/).map((s) => s.trim()).filter((s) => s)
  const bLines = boxB.value.split(/[\s]+/).map((s) => s.trim()).filter((s) => s)
  const n = Math.min(aLines.length, bLines.length)
  const out: Array<{ doc_id: string; character: string; ok: boolean }> = []
  for (let i = 0; i < n; i++) {
    // 保持字符串：Number() 会把 19 位 doc_id 丢精度
    const docId = aLines[i]
    const ok = /^\d+$/.test(docId)
    out.push({ doc_id: docId, character: bLines[i], ok })
  }
  return out
})

const validCount = computed(() => pairs.value.filter((p) => p.ok).length)

async function submitManual() {
  const items = pairs.value.filter((p) => p.ok)
  if (!items.length) {
    ElMessage.warning("请先在 A/B 框填入有效的 doc_id 和字符")
    return
  }
  submitting.value = true
  try {
    const res = await api.importEmojiManual(
      items.map((p) => ({ doc_id: p.doc_id, character: p.character }))
    )
    ElMessage.success(`已导入 ${res.imported} 条映射`)
    boxA.value = ""
    boxB.value = ""
    await load()
  } catch (e) {
    ElMessage.error("导入失败：" + (e as Error).message)
  } finally {
    submitting.value = false
  }
}

async function load() {
  loading.value = true
  try {
    list.value = await api.listEmojiManual()
  } catch (e) {
    ElMessage.error("加载映射库失败：" + (e as Error).message)
  } finally {
    loading.value = false
  }
}

async function remove(docId: string) {
  try {
    await api.deleteEmojiManual(docId)
    list.value = list.value.filter((i) => i.doc_id !== docId)
    ElMessage.success("已删除")
  } catch (e) {
    ElMessage.error("删除失败：" + (e as Error).message)
  }
}

onMounted(load)
</script>

<template>
  <div class="emoji-lib">
    <PageHeader title="Emoji 映射库" desc="会员符号 doc_id → 字符。解码时优先命中此库，不走 AI。" />

    <!-- 方式一：从 emoji 包链接导入 -->
    <el-card class="card-set" shadow="never">
      <template #header>
        <div class="card-title">
          <el-icon><Download /></el-icon>
          <span>从 emoji 包导入（推荐）</span>
          <span class="hint">粘贴 t.me/addemoji/XXX 链接，可用 AI 自动识别入库</span>
        </div>
      </template>

      <div class="set-input">
        <el-input
          v-model="setUrl"
          placeholder="例如：https://t.me/addemoji/FlowersFontEmoji 或 FlowersFontEmoji"
          clearable
          @keyup.enter="fetchSet"
        />
        <el-select v-model="recognizeType" class="type-select" title="AI 识别类型">
          <el-option label="自动" value="auto" />
          <el-option label="纯数字" value="digit" />
          <el-option label="纯字母" value="letter" />
        </el-select>
        <el-button type="primary" :icon="Download" :loading="setLoading" @click="fetchSet">
          拉取
        </el-button>
        <el-button
          type="success"
          :icon="MagicStick"
          :loading="recognizing"
          @click="aiRecognizeImport"
        >
          AI 识别并入库
        </el-button>
      </div>

      <div class="ai-hint">
        「AI 识别并入库」直接识别整包并写入映射库，无需手动填字符；也可先「拉取」后点下方
        「AI 识别填充」核对再导入。
      </div>

      <div v-if="setEmojis.length" class="set-grid">
        <div v-for="em in setEmojis" :key="em.doc_id" class="emoji-card">
          <div class="emoji-thumb">
            <img
              v-if="em.thumb_b64"
              :src="`data:image/png;base64,${em.thumb_b64}`"
              alt="emoji"
            />
            <span v-else class="alt-fallback">{{ em.alt || "?" }}</span>
          </div>
          <div class="emoji-meta">
            <div class="emoji-alt" :title="em.alt">{{ em.alt || "—" }}</div>
            <div class="emoji-doc">{{ em.doc_id }}</div>
          </div>
          <el-input
            v-model="em.character"
            class="char-input"
            placeholder="字符"
            size="small"
            maxlength="4"
          />
        </div>
      </div>

      <div v-if="setEmojis.length" class="actions">
        <el-button :icon="MagicStick" :loading="recognizing" @click="aiRecognizeFill">
          AI 识别填充
        </el-button>
        <el-button type="primary" :icon="Plus" :loading="submitting" @click="submitSet">
          导入已填字符的 {{ setFilledCount }} 个
        </el-button>
      </div>
    </el-card>

    <!-- 方式二：A/B 框手动输入 -->
    <el-card class="card-import" shadow="never">
      <template #header>
        <div class="card-title">
          <el-icon><Plus /></el-icon>
          <span>手动输入 doc_id</span>
          <span class="hint">A 框填 doc_id，B 框填字符，按顺序一一对应（空格或换行分隔）</span>
        </div>
      </template>

      <div class="boxes">
        <div class="box">
          <div class="box-label">A 框 · 会员符号 doc_id</div>
          <el-input
            v-model="boxA"
            type="textarea"
            :rows="6"
            placeholder="用空格或换行分隔&#10;例如：6152014286098009010 6150197523521734773"
          />
        </div>
        <div class="box-arrow">=</div>
        <div class="box">
          <div class="box-label">B 框 · 对应字符</div>
          <el-input
            v-model="boxB"
            type="textarea"
            :rows="6"
            placeholder="用空格或换行分隔&#10;例如：0 2"
          />
        </div>
      </div>

      <div class="pair-preview" v-if="pairs.length">
        <div class="preview-title">即将导入（{{ validCount }} 条有效）：</div>
        <div class="preview-list">
          <span
            v-for="(p, i) in pairs"
            :key="i"
            class="pair-chip"
            :class="{ invalid: !p.ok }"
          >
            {{ p.doc_id }} → <b>{{ p.character }}</b>
          </span>
        </div>
      </div>

      <div class="actions">
        <el-button type="primary" :icon="Plus" :loading="submitting" @click="submitManual">
          添加到库
        </el-button>
      </div>
    </el-card>

    <!-- 已有映射列表 -->
    <el-card class="card-list" shadow="never">
      <template #header>
        <div class="card-title">
          <el-icon><Refresh /></el-icon>
          <span>映射库（{{ list.length }}）</span>
          <el-button text size="small" @click="load">刷新</el-button>
        </div>
      </template>

      <el-table :data="list" v-loading="loading" stripe>
        <el-table-column prop="doc_id" label="会员符号 doc_id" min-width="200" />
        <el-table-column prop="character" label="字符" width="100">
          <template #default="{ row }">
            <el-tag size="large">{{ row.character }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="native_emoji" label="原生 emoji" width="120">
          <template #default="{ row }">{{ row.native_emoji ?? "—" }}</template>
        </el-table-column>
        <el-table-column prop="note" label="备注" min-width="160">
          <template #default="{ row }">{{ row.note ?? "—" }}</template>
        </el-table-column>
        <el-table-column label="操作" width="100" fixed="right">
          <template #default="{ row }">
            <el-button type="danger" :icon="Delete" size="small" link @click="remove(row.doc_id)">
              删除
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<style scoped>
.emoji-lib {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.card-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 700;
}

.hint {
  font-size: 12px;
  font-weight: 400;
  color: var(--el-text-color-secondary);
  margin-left: 8px;
}

.set-input {
  display: flex;
  gap: 10px;
  margin-bottom: 8px;
  align-items: center;
}

.type-select {
  width: 110px;
  flex: 0 0 auto;
}

.ai-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-bottom: 12px;
}

.set-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 12px;
  max-height: 520px;
  overflow-y: auto;
  padding: 4px;
}

.emoji-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 12px 8px;
  border: 2px solid #000;
  border-radius: 10px;
  background: #fff;
}

.emoji-thumb {
  width: 64px;
  height: 64px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.emoji-thumb img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
}

.alt-fallback {
  font-size: 32px;
}

.emoji-meta {
  text-align: center;
  width: 100%;
}

.emoji-alt {
  font-size: 14px;
  font-weight: 600;
  word-break: break-all;
}

.emoji-doc {
  font-size: 10px;
  color: var(--el-text-color-secondary);
  font-family: monospace;
  word-break: break-all;
}

.char-input {
  width: 100%;
}

.boxes {
  display: grid;
  grid-template-columns: 1fr 40px 1fr;
  gap: 12px;
  align-items: center;
}

.box-label {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 6px;
  color: var(--el-text-color-primary);
}

.box-arrow {
  text-align: center;
  font-size: 24px;
  font-weight: 800;
  color: var(--memphis-orange);
}

.pair-preview {
  margin-top: 16px;
  padding: 12px;
  background: var(--el-fill-color-light);
  border-radius: 8px;
}

.preview-title {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
}

.preview-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.pair-chip {
  display: inline-flex;
  align-items: center;
  padding: 4px 10px;
  background: #fff;
  border: 2px solid #000;
  border-radius: 6px;
  font-size: 13px;
  font-weight: 500;
}

.pair-chip b {
  color: var(--memphis-orange);
  font-weight: 700;
}

.pair-chip.invalid {
  border-color: var(--el-color-danger);
  opacity: 0.6;
}

.actions {
  margin-top: 16px;
}
</style>

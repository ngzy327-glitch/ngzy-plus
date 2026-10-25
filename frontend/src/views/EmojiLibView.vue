<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { Delete, Plus, Refresh } from "@element-plus/icons-vue"

import { api } from "@/api"
import PageHeader from "@/components/PageHeader.vue"

interface EmojiItem {
  doc_id: number
  character: string
  native_emoji: string | null
  note: string | null
  source: string
  created_at: string
  updated_at: string
}

const list = ref<EmojiItem[]>([])
const loading = ref(true)
const submitting = ref(false)

// A 框：会员 emoji 的 doc_id（用空格或换行分隔）
// B 框：对应的字符（用空格或换行分隔）
const boxA = ref("")
const boxB = ref("")

const pairs = computed(() => {
  const aLines = boxA.value.split(/[\s]+/).map((s) => s.trim()).filter((s) => s)
  const bLines = boxB.value.split(/[\s]+/).map((s) => s.trim()).filter((s) => s)
  const n = Math.min(aLines.length, bLines.length)
  const out: Array<{ doc_id: number; character: string; ok: boolean }> = []
  for (let i = 0; i < n; i++) {
    const docId = Number(aLines[i])
    const ok = Number.isInteger(docId) && docId > 0
    out.push({ doc_id: docId, character: bLines[i], ok })
  }
  return out
})

const validCount = computed(() => pairs.value.filter((p) => p.ok).length)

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

async function submit() {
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

async function remove(docId: number) {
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

    <!-- 输入区：A 框 + B 框 -->
    <el-card class="card-import" shadow="never">
      <template #header>
        <div class="card-title">
          <el-icon><Plus /></el-icon>
          <span>添加映射</span>
          <span class="hint">A 框填会员 emoji 的 doc_id，B 框填对应字符，按顺序一一对应（空格或换行分隔）</span>
        </div>
      </template>

      <div class="boxes">
        <div class="box">
          <div class="box-label">A 框 · 会员符号 doc_id</div>
          <el-input
            v-model="boxA"
            type="textarea"
            :rows="10"
            placeholder="用空格或换行分隔&#10;例如：&#10;6152014286098009010 6150197523521734773"
          />
        </div>
        <div class="box-arrow">=</div>
        <div class="box">
          <div class="box-label">B 框 · 对应字符</div>
          <el-input
            v-model="boxB"
            type="textarea"
            :rows="10"
            placeholder="用空格或换行分隔&#10;例如：&#10;0 2"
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
        <el-button type="primary" :icon="Plus" :loading="submitting" @click="submit">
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

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue"
import { Delete, Plus } from "@element-plus/icons-vue"

import { api } from "@/api"
import { getUser } from "@/lib/auth"
import type { Settings } from "@/types"

const isAdmin = computed(() => getUser()?.is_admin ?? false)

// —— 基础配置 ——
const form = reactive<Pick<Settings, "max_attempts" | "notify_bot_token" | "notify_primary_id">>({
  max_attempts: "4",
  notify_bot_token: "",
  notify_primary_id: "",
})

const queryForm = reactive({ token: "", admins: "", enabled: "0" })
const savingQuery = ref(false)
const queryStatus = ref({ state: "disabled", username: "" })
const queryStatusText = computed(() => ({
  disabled: "等待配置或尚未启用", running: "已连接", token_conflict: "Token 与其他机器人冲突",
  webhook_conflict: "机器人已配置其他 Webhook", connection_error: "连接失败，请核对 Token 和网络",
}[queryStatus.value.state] || queryStatus.value.state))
async function refreshQueryStatus() {
  if (isAdmin.value) queryStatus.value = await api.getChatLogBotStatus()
}
const speakForm = reactive({ token: "", admins: "", enabled: "0", groups: "" })
const savingSpeak = ref(false)
const speakStatus = ref({ state: "disabled", username: "", group_count: 0 })
const speakStatusText = computed(() => ({
  disabled: "等待配置或尚未启用", running: "已连接", token_conflict: "Token 与其他机器人冲突",
  webhook_conflict: "机器人已配置其他 Webhook", connection_error: "连接失败，请核对 Token 和网络",
}[speakStatus.value.state] || speakStatus.value.state))
async function refreshSpeakStatus() {
  if (isAdmin.value) speakStatus.value = await api.getSpeakBotStatus()
}
async function saveSpeakBot() {
  savingSpeak.value = true
  try {
    applySettings(await api.updateSettings({ speak_bot_token: speakForm.token,
      speak_bot_admin_ids: speakForm.admins, speak_bot_enabled: speakForm.enabled,
      speak_bot_group_ids: speakForm.groups }))
    await refreshSpeakStatus()
    ElMessage.success("已保存，发言机器人会在约10秒内更新配置")
  } catch (e) { ElMessage.error("保存失败：" + (e as Error).message) }
  finally { savingSpeak.value = false }
}

async function saveQueryBot() {
  savingQuery.value = true
  try {
    applySettings(await api.updateSettings({ chat_log_bot_token: queryForm.token,
      chat_log_bot_admin_ids: queryForm.admins, chat_log_bot_enabled: queryForm.enabled }))
    await refreshQueryStatus()
    await refreshSpeakStatus()
    ElMessage.success("已保存，查询机器人会在约10秒内更新配置")
  } catch (e) { ElMessage.error("保存失败：" + (e as Error).message) }
  finally { savingQuery.value = false }
}

// —— 领取策略过滤 ——
interface MinRule {
  currency: string
  min: string
}

const filterKeywords = ref("")
const currencyMode = ref<"off" | "white" | "black">("off")
const currencies = ref<string[]>([])
const minRules = ref<MinRule[]>([])
const skipConditions = ref<string[]>([])
const blockWallets = ref<string[]>([])
const blockTokens = ref("")

// —— 钱包白名单（识别放行；屏蔽策略/过滤仍然至上）——
const walletWhitelist = ref("")

// —— 超链验证红包：只对白名单里的 bot 生效 ——
const linkVerifyBotIds = ref("")

// —— 游牧群轮询（不加入群也能抢的公开群）——
const pollGroups = ref("")

const CURRENCY_SUGGESTIONS = ["USDT", "CNY", "KKCOIN", "WLCOIN", "JIBA", "TRX"]
// 钱包黑名单可选项（与 core/detector.py WALLET_LABELS 对齐）
const WALLET_OPTIONS = [
  { value: "kkpay", label: "KKPay钱包" },
  { value: "dlqb", label: "达利钱包" },
  { value: "tcqb", label: "汤臣钱包" },
  { value: "okpay", label: "OKPay钱包" },
  { value: "wlqb", label: "未来钱包" },
  { value: "fllqb", label: "福利来钱包" },
  { value: "snapex", label: "SnapEX红包" },
  { value: "kk7", label: "7C红包" },
]
// 与 core/detector.py CONDITION_LABELS 对齐（locked 是状态不是条件，不在此列）
const CONDITION_OPTIONS = [
  { value: "premium", label: "Premium会员" },
  { value: "group", label: "指定群组" },
  { value: "user", label: "指定用户" },
  { value: "turnover", label: "流水要求" },
  { value: "winloss", label: "输赢要求" },
]

const loading = ref(true)
const saving = ref(false)
const savingFilters = ref(false)
const savingWhitelist = ref(false)
const savingLinkVerify = ref(false)
const savingPoll = ref(false)

function applySettings(s: Settings) {
  speakForm.token = s.speak_bot_token || ""
  speakForm.admins = s.speak_bot_admin_ids || ""
  speakForm.enabled = s.speak_bot_enabled || "0"
  speakForm.groups = s.speak_bot_group_ids || ""
  queryForm.token = s.chat_log_bot_token || ""
  queryForm.admins = s.chat_log_bot_admin_ids || ""
  queryForm.enabled = s.chat_log_bot_enabled || "0"
  form.max_attempts = s.max_attempts || "4"
  form.notify_bot_token = s.notify_bot_token || ""
  form.notify_primary_id = s.notify_primary_id || ""

  filterKeywords.value = s.filter_keywords || ""
  const mode = s.filter_currency_mode
  currencyMode.value = mode === "white" || mode === "black" ? mode : "off"
  currencies.value = (s.filter_currencies || "")
    .split(",")
    .map((c) => c.trim())
    .filter(Boolean)
  skipConditions.value = (s.filter_skip_conditions || "")
    .split(",")
    .map((c) => c.trim())
    .filter(Boolean)

  blockWallets.value = (s.filter_block_wallets || "")
    .split(",")
    .map((c) => c.trim())
    .filter(Boolean)
  blockTokens.value = s.filter_block_tokens || ""
  walletWhitelist.value = s.wallet_whitelist || ""
  pollGroups.value = s.poll_groups || ""
  linkVerifyBotIds.value = s.link_verify_bot_ids || ""

  minRules.value = []
  if (s.filter_min_amounts) {
    try {
      const obj = JSON.parse(s.filter_min_amounts) as Record<string, unknown>
      for (const [cur, v] of Object.entries(obj)) {
        minRules.value.push({ currency: cur, min: String(v) })
      }
    } catch {
      // 历史坏数据按空规则处理，保存时会覆盖
    }
  }
}

async function load() {
  try {
    applySettings(await api.getSettings())
    await refreshQueryStatus()
  } catch (e) {
    ElMessage.error("加载配置失败：" + (e as Error).message)
  } finally {
    loading.value = false
  }
}

async function save() {
  saving.value = true
  try {
    const payload: Partial<Settings> = {
      max_attempts: String(parseInt(form.max_attempts || "4", 10) || 4),
      notify_bot_token: form.notify_bot_token,
      notify_primary_id: form.notify_primary_id.trim(),
    }
    applySettings(await api.updateSettings(payload))
    ElMessage.success("配置已保存")
  } catch (e) {
    ElMessage.error("保存失败：" + (e as Error).message)
  } finally {
    saving.value = false
  }
}

function addMinRule() {
  minRules.value.push({ currency: "", min: "" })
}

function removeMinRule(idx: number) {
  minRules.value.splice(idx, 1)
}

/** 金额规则 → JSON 字符串；校验失败返回 null（已弹错误提示）。 */
function serializeMinRules(): string | null {
  const obj: Record<string, number> = {}
  for (let i = 0; i < minRules.value.length; i++) {
    const cur = minRules.value[i].currency.trim().toUpperCase()
    const minStr = minRules.value[i].min.trim()
    if (!cur && !minStr) continue // 整行空 → 忽略
    if (!cur) {
      ElMessage.error(`金额下限第 ${i + 1} 行未填币种（可用 * 表示任意币种）`)
      return null
    }
    const n = Number(minStr)
    if (!minStr || !Number.isFinite(n) || n < 0) {
      ElMessage.error(`金额下限第 ${i + 1} 行（${cur}）的金额无效`)
      return null
    }
    obj[cur] = n
  }
  return Object.keys(obj).length ? JSON.stringify(obj) : ""
}

async function saveFilters() {
  const minAmounts = serializeMinRules()
  if (minAmounts === null) return
  savingFilters.value = true
  try {
    const payload: Partial<Settings> = {
      filter_keywords: filterKeywords.value,
      filter_currency_mode: currencyMode.value,
      filter_currencies: currencies.value
        .map((c) => c.trim().toUpperCase())
        .filter(Boolean)
        .join(","),
      filter_min_amounts: minAmounts,
      filter_skip_conditions: skipConditions.value.join(","),
      filter_block_wallets: blockWallets.value.join(","),
      filter_block_tokens: blockTokens.value,
    }
    applySettings(await api.updateSettings(payload))
    ElMessage.success("领取策略已保存，对运行中账号实时生效")
  } catch (e) {
    ElMessage.error("保存失败：" + (e as Error).message)
  } finally {
    savingFilters.value = false
  }
}

async function saveWhitelist() {
  savingWhitelist.value = true
  try {
    // 归一化：换行/逗号分隔 → 去空格/去@/去重 → 逗号拼接
    const list = walletWhitelist.value
      .split(/[\n,]/)
      .map((u) => u.trim().replace(/^@+/, ""))
      .filter(Boolean)
    const normalized = Array.from(new Set(list)).join(",")
    const payload: Partial<Settings> = { wallet_whitelist: normalized }
    applySettings(await api.updateSettings(payload))
    ElMessage.success("钱包白名单已保存，对运行中账号实时生效")
  } catch (e) {
    ElMessage.error("保存失败：" + (e as Error).message)
  } finally {
    savingWhitelist.value = false
  }
}

async function saveLinkVerify() {
  // 归一化：逗号/换行/分号/空格分隔 → 去 @ → 去重 → 逗号拼接（保留大小写 username）
  const list = linkVerifyBotIds.value
    .split(/[\n,;，、\s]+/)
    .map((u) => u.trim().replace(/^@+/, ""))
    .filter(Boolean)
  const normalized = Array.from(new Set(list)).join(",")
  savingLinkVerify.value = true
  try {
    const payload: Partial<Settings> = { link_verify_bot_ids: normalized }
    applySettings(await api.updateSettings(payload))
    linkVerifyBotIds.value = normalized
    ElMessage.success("已保存，约 2 秒内生效，无需重启")
  } catch (e) {
    ElMessage.error("保存失败：" + (e as Error).message)
  } finally {
    savingLinkVerify.value = false
  }
}

async function savePollGroups() {
  savingPoll.value = true
  try {
    const payload: Partial<Settings> = { poll_groups: pollGroups.value.trim() }
    applySettings(await api.updateSettings(payload))
    ElMessage.success("游牧群轮询已保存，重启对应账号监听后生效")
  } catch (e) {
    ElMessage.error("保存失败：" + (e as Error).message)
  } finally {
    savingPoll.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="settings-page">
    <el-card shadow="never">
      <template #header>
        <div class="card-title">系统配置</div>
        <div class="card-desc">全局重试次数与通知机器人。各模块的 AI / 密钥配置请在「红包模块」中按模块单独设置。</div>
      </template>

      <el-skeleton v-if="loading" :rows="3" animated />

      <el-form v-else label-position="top" class="settings-form">
        <el-form-item label="最大重试次数">
          <el-input v-model="form.max_attempts" inputmode="numeric" />
          <div class="hint">单个红包未抢到时的重试上限。</div>
        </el-form-item>

        <el-form-item v-if="isAdmin" label="通知机器人 Token">
          <el-input v-model="form.notify_bot_token" type="password" show-password />
          <div class="hint">领取结果由该 bot 私聊推送给账号本人。子账户使用全局默认机器人。</div>
        </el-form-item>
        <el-form-item label="首要通知账号">
          <el-input v-model="form.notify_primary_id" placeholder="Telegram 用户 ID（数字）" />
          <div class="hint">填写后该归属下所有账号的领取通知统一发到此号，留空则通知账号本人。</div>
        </el-form-item>

        <div class="form-footer">
          <el-button type="primary" :loading="saving" @click="save">
            保存配置
          </el-button>
        </div>
      </el-form>
    </el-card>

    <el-card v-if="isAdmin" shadow="never">
      <template #header>
        <div class="card-title">私聊日志查询机器人</div>
        <div class="card-desc">使用独立机器人查看管理员所属已登录账号的 bot 或个人私聊。仅允许指定 Telegram 用户在私聊中查询。</div>
      </template>
      <el-form label-position="top" class="settings-form">
        <el-form-item label="查询机器人 Token">
          <el-input v-model="queryForm.token" type="password" placeholder="填写从官方 @BotFather 新建机器人的 Token" autocomplete="off" />
          <div class="hint">请使用独立新机器人，不与通知机器人或营销机器人共用。已保存的 Token 显示为 ***，不回传原值。</div>
        </el-form-item>
        <el-form-item label="允许查询的 Telegram 用户 ID">
          <el-input v-model="queryForm.admins" placeholder="你的 Telegram 数字 ID；多个 ID 用逗号分隔" />
          <div class="hint">不是用户名。可通过 @userinfobot 获取自己的数字 ID。只有这些用户能查询，不允许在群里查询。</div>
        </el-form-item>
        <el-form-item label="启用查询机器人">
          <el-switch v-model="queryForm.enabled" active-value="1" inactive-value="0" />
        </el-form-item>
        <div class="hint">保存启用后，私聊新机器人发送 /logs，选择账号和联系人。也可发送 /logs 账号编号 @联系人 关键词。不会给被查询的人发消息。</div>
        <div class="hint">状态：{{ queryStatusText }} <span v-if="queryStatus.username">@{{ queryStatus.username }}</span></div>
        <div class="form-footer">
          <el-button type="primary" :loading="savingQuery" @click="saveQueryBot">保存查询机器人</el-button>
          <el-button @click="refreshQueryStatus">刷新状态</el-button>
        </div>
      </el-form>
    </el-card>

    <el-card v-if="isAdmin" shadow="never">
      <template #header>
        <div class="card-title">发言 / 加群 控制机器人</div>
        <div class="card-desc">在 Telegram 私聊或授权群里远程操作账号：群里 @机器人 发言 / 加入 / 退出 / 重领，私聊走逐步向导。发出后弹确认卡片，可改选账号、改间隔。仅允许指定用户在指定群内使用。</div>
      </template>
      <el-form label-position="top" class="settings-form">
        <el-form-item label="控制机器人 Token">
          <el-input v-model="speakForm.token" type="password" placeholder="填写从官方 @BotFather 新建机器人的 Token" autocomplete="off" />
          <div class="hint">请使用独立新机器人，不与通知/营销/查询机器人共用。已保存的 Token 显示为 ***，不回传原值。</div>
        </el-form-item>
        <el-form-item label="允许操作的 Telegram 用户 ID">
          <el-input v-model="speakForm.admins" placeholder="你的 Telegram 数字 ID；多个 ID 用逗号分隔" />
          <div class="hint">不是用户名。可通过 @userinfobot 获取自己的数字 ID。只有这些用户能操作；群里还要同时满足下方群白名单。</div>
        </el-form-item>
        <el-form-item label="允许下达指令的群 ID">
          <el-input v-model="speakForm.groups" placeholder="例如 -1001234567890；多个用逗号分隔" />
          <div class="hint">把机器人拉进群后，在群里发 /id 即可查看本群 ID。只有这里登记的群、且由上方管理员发出的指令才生效；留空则群内指令一律不生效（私聊不受影响）。</div>
        </el-form-item>
        <el-form-item label="启用控制机器人">
          <el-switch v-model="speakForm.enabled" active-value="1" inactive-value="0" />
        </el-form-item>
        <div class="hint"><b>私聊</b>：发 /start 看菜单。/speak 批量发言（勾选账号 → 群链接/数字 ID → 内容 → 间隔 → 确认）；/join 批量加群（勾选账号 → 群链接，每行一个，支持 @用户名、t.me 公开链接、t.me/+邀请码 → 间隔 → 确认），也可直接 /join 群链接 预填；确认卡片上可切换「加入后静音」，开启后成功加入的群自动设为免打扰。/cancel 随时取消。/leave 批量退群、/reclaim 重领红包也可在私聊直接一次给全参数使用。</div>
        <div class="hint"><b>群里</b>：@机器人 发言 &lt;群ID/群链接&gt; &lt;内容&gt;（例：@机器人 发言 @group_a 大家好，内容可换行）、@机器人 加入 &lt;群链接&gt;（可多行多个）、/id 查本群 ID、/start 看说明、/cancel 取消。发出后机器人回一张确认卡片，可改选账号、改间隔，再点「确认执行」。旧写法 /speak、/join 仍然可用；群内只有 @ 本机器人或明确的 / 指令才会有回复，普通聊天一律静默、不会打扰群。加群指令可加一行「静音：开」，或在确认卡片上切换「加入后静音」，成功加入的群会在对应账号里设为永久免打扰（不影响机器人收消息、抢红包）。加入成功的群自动进入监控列表。</div>
        <div class="hint"><b>退群 / 重领</b>：@机器人 退出 &lt;群&gt;（可多行多个，支持 -100 群 ID、@用户名、t.me 链接）批量退群，确认卡片可改选账号 / 改间隔，成功后把该账号从监控列表来源中移除。@机器人 重领 &lt;群&gt; 重领该群最近 1 个红包（补完 Emoji 映射后用），可加一行「数量：3」重领最近 3 个（1~5）；会清掉去重记录并对全部在线账号重新识别领取，回报算式 / 答案 / 逐账号结果。旧写法 /leave、/reclaim 同样可用。</div>
        <div class="hint">状态：{{ speakStatusText }} <span v-if="speakStatus.username">@{{ speakStatus.username }}</span> <span v-if="speakStatus.group_count">· 已授权 {{ speakStatus.group_count }} 个群</span></div>
        <div class="form-footer">
          <el-button type="primary" :loading="savingSpeak" @click="saveSpeakBot">保存机器人配置</el-button>
          <el-button @click="refreshSpeakStatus">刷新状态</el-button>
        </div>
      </el-form>
    </el-card>

    <el-card shadow="never">
      <template #header>
        <div class="card-title">钱包白名单</div>
        <div class="card-desc">
          白名单内钱包按已知钱包识别，其链接/小程序红包才进入领取流程（未知钱包的
          URL/WebView 一律不动作，防广告）。保存后对运行中账号实时生效，无需重启。
        </div>
      </template>

      <el-skeleton v-if="loading" :rows="4" animated />

      <el-form v-else label-position="top" class="settings-form">
        <el-form-item label="钱包 bot 用户名">
          <el-input
            v-model="walletWhitelist"
            type="textarea"
            :rows="6"
            placeholder="每行一个 bot 用户名（@ 可带可不带），例如：&#10;hongbao_hb_fs_bot&#10;chyl&#10;xcyl&#10;xingli"
          />
          <div class="hint">
            逗号或换行分隔，保存时自动去重/去 @/转小写。白名单<b>只负责识别放行</b>：
            屏蔽策略（群/频道/用户/机器人/私信开关）、钱包黑名单、币种与份数过滤
            仍然至上，白名单内的钱包一样会被拦截。
          </div>
        </el-form-item>

        <div class="form-footer">
          <el-button type="primary" :loading="savingWhitelist" @click="saveWhitelist">
            保存钱包白名单
          </el-button>
        </div>
      </el-form>
    </el-card>

    <el-card shadow="never">
      <template #header>
        <div class="card-title">超链验证红包 · Bot 白名单</div>
        <div class="card-desc">
          群里把「点击领取红包」做成<b>蓝色文字超链</b>，点进去 bot 私聊出
          「请选择正确的验证码 7216」的按钮题。只有这里填写的 bot 会走这条链路，
          脚本自动发 /start、读出验证码并点对应按钮。保存后约 2 秒生效，无需重启。
        </div>
      </template>

      <el-skeleton v-if="loading" :rows="3" animated />

      <el-form v-else label-position="top" class="settings-form">
        <el-form-item label="生效的 Bot 数字 ID">
          <el-input
            v-model="linkVerifyBotIds"
            type="textarea"
            :rows="4"
            :disabled="!isAdmin"
            placeholder="每行一个，例如：&#10;7123456789&#10;7987654321&#10;也可直接填 @xhft"
          />
          <div class="hint">
            <b>仅管理员可配置</b>，对所有在线账号统一生效。填
            <b>Telegram bot 的数字 ID</b>（推荐，最精确），也兼容 <code>@用户名</code>；
            逗号、空格或换行分隔均可。<b>留空 = 整条链路完全关闭</b>，不会给任何陌生 bot 发 /start。
            不知道数字 ID 时，先填 <code>@用户名</code> 启用，日志会打印解析出的数字 ID，再复制回来即可。
          </div>
        </el-form-item>

        <div class="form-footer">
          <el-button type="primary" :disabled="!isAdmin" :loading="savingLinkVerify" @click="saveLinkVerify">
            保存 Bot 白名单
          </el-button>
        </div>
      </el-form>
    </el-card>

    <el-card shadow="never">
      <template #header>
        <div class="card-title">游牧群轮询</div>
        <div class="card-desc">
          未加入的公开群收不到推送，用轮询主动拉取新消息。实测这类群即使不是成员，
          <b>也能点红包按钮领取</b>（是否放行由对方红包 bot 决定）。保存后需重启对应账号监听才生效。
        </div>
      </template>

      <el-skeleton v-if="loading" :rows="4" animated />

      <el-form v-else label-position="top" class="settings-form">
        <el-form-item label="轮询群（每行：群,账号ID,间隔秒）">
          <el-input
            v-model="pollGroups"
            type="textarea"
            :rows="5"
            placeholder="dwgq,1,4&#10;https://t.me/xxx,1+2,5"
          />
          <div class="hint">
            群可填用户名或 t.me 链接；账号 ID 见「账号管理」，多个用 <code>+</code> 连接；
            间隔默认 4 秒（1.5~30）。<b>账号 ID 留空 = 所有启用账号都参与轮询</b>，
            各号起始时间自动错开，等效全局均匀采样，不会同时拉取触发限流。
            留空示例：<code>dwgq,,6</code>
          </div>
        </el-form-item>

        <div class="form-footer">
          <el-button type="primary" :loading="savingPoll" @click="savePollGroups">
            保存轮询配置
          </el-button>
        </div>
      </el-form>
    </el-card>

    <el-card shadow="never">
      <template #header>
        <div class="card-title">领取策略过滤</div>
        <div class="card-desc">
          不满足策略的红包直接跳过：不分发领取、不进广播频道、不消耗重试次数。
          四项均为可选、默认不启用；保存后对运行中账号实时生效，无需重启。
        </div>
      </template>

      <el-skeleton v-if="loading" :rows="6" animated />

      <el-form v-else label-position="top" class="settings-form">
        <el-form-item label="关键词黑名单">
          <el-input
            v-model="filterKeywords"
            type="textarea"
            :rows="5"
            placeholder="每行一个关键词，例如：&#10;练习用&#10;仅演示&#10;无效红包"
          />
          <div class="hint">红包消息文本命中任意关键词即跳过；匹配时自动忽略零宽字符等反爬干扰。</div>
        </el-form-item>

        <el-form-item label="币种过滤">
          <el-radio-group v-model="currencyMode">
            <el-radio-button value="off">不过滤</el-radio-button>
            <el-radio-button value="white">白名单</el-radio-button>
            <el-radio-button value="black">黑名单</el-radio-button>
          </el-radio-group>
          <el-select
            v-model="currencies"
            multiple
            filterable
            allow-create
            default-first-option
            :disabled="currencyMode === 'off'"
            placeholder="输入或选择币种，回车添加"
            class="currency-select"
          >
            <el-option v-for="c in CURRENCY_SUGGESTIONS" :key="c" :label="c" :value="c" />
          </el-select>
          <div class="hint">白名单 = 只抢所列币种；黑名单 = 跳过所列币种。未识别出币种的红包不受此项限制。</div>
        </el-form-item>

        <el-form-item label="金额下限（按币种）">
          <div class="min-rules">
            <div v-for="(row, i) in minRules" :key="i" class="min-rule-row">
              <el-input
                v-model="row.currency"
                placeholder="币种，如 KKCOIN（* = 任意币种）"
                class="rule-currency"
              />
              <el-input v-model="row.min" placeholder="最低总金额" inputmode="decimal" class="rule-min" />
              <el-button :icon="Delete" plain type="danger" @click="removeMinRule(i)" />
            </div>
            <el-button :icon="Plus" plain @click="addMinRule">添加规则</el-button>
          </div>
          <div class="hint">
            红包总金额低于下限时跳过，如 KKCOIN 填 100000 表示只抢十万以上的 KKCOIN 包；
            币种填 * 可对未单独设置的币种兜底。未识别出金额的红包不受影响。
          </div>
        </el-form-item>

        <el-form-item label="钱包黑名单（强屏蔽）">
          <el-checkbox-group v-model="blockWallets">
            <el-checkbox v-for="w in WALLET_OPTIONS" :key="w.value" :value="w.value">
              {{ w.label }}
            </el-checkbox>
          </el-checkbox-group>
          <div class="hint">
            命中钱包的红包直接跳过，不依赖文案/金额解析，最稳妥。例如勾上 KKPay钱包、达利钱包 即可彻底屏蔽这两家所有红包。
          </div>
        </el-form-item>

        <el-form-item label="币种/代币关键词黑名单">
          <el-input
            v-model="blockTokens"
            placeholder="逗号分隔，例如：kkcoin,kk币,jbcoin,jiba币"
          />
          <div class="hint">
            扫描红包整条消息文本（含备注），命中任一关键词即跳过，大小写不敏感。
            例如填 <b>kkcoin,kk币,jbcoin,jiba币</b> 可屏蔽 kkpay 的 kk 系列币和 dlqb 的鸡巴币，
            不受红包备注里其它金额（如 10000u）干扰。
          </div>
        </el-form-item>

        <el-form-item label="条件红包过滤">
          <el-checkbox-group v-model="skipConditions">
            <el-checkbox v-for="o in CONDITION_OPTIONS" :key="o.value" :value="o.value">
              {{ o.label }}
            </el-checkbox>
          </el-checkbox-group>
          <div class="hint">红包带有勾选的领取条件时跳过（如不满足「流水要求」时领取必然失败，提前跳过可减少无效请求与账号暴露）。</div>
        </el-form-item>

        <div class="form-footer">
          <el-button type="primary" :loading="savingFilters" @click="saveFilters">
            保存领取策略
          </el-button>
        </div>
      </el-form>
    </el-card>
  </div>
</template>

<style scoped>
.settings-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.card-title {
  font-size: 16px;
  font-weight: 600;
}

.card-desc {
  margin-top: 4px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.settings-form {
  max-width: 560px;
}

.hint {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

.form-footer {
  display: flex;
  justify-content: flex-end;
}

.currency-select {
  width: 100%;
  margin-top: 8px;
}

.min-rules {
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 100%;
}

.min-rule-row {
  display: flex;
  gap: 8px;
  align-items: center;
}

.rule-currency {
  flex: 1.4;
}

.rule-min {
  flex: 1;
}
</style>

// 后端 API 客户端（开发态经 Vite 代理到 FastAPI）。
import axios, { AxiosError } from "axios"

import { clearAuth, getToken, setToken, setUser, type WebUser } from "@/lib/auth"
import { thinkpacketApi } from "./thinkpacket"

import type {
  Account,
  BlockList,
  BlockRule,
  BlockType,
  CaptchaStatus,
  FulilaiPoolStatus,
  ImportResult,
  ModuleConfigField,
  ModuleToggle,
  MonitoredGroup,
  Overview,
  QRPoll,
  QRStart,
  RecordPage,
  RecordStats,
  Settings,
  WebappLogPage,
} from "@/types"

const http = axios.create({
  baseURL: (import.meta.env.VITE_API_BASE ?? "") + "/api",
  headers: { "Content-Type": "application/json" },
})

// 请求拦截：自动带上 Authorization: Bearer <token>
http.interceptors.request.use((config) => {
  const token = getToken()
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

// 响应拦截：401 时清空登录态并跳转到登录页；其余把 {detail} 展开为 Error.message
http.interceptors.response.use(
  (res) => res,
  (err: AxiosError<{ detail?: string }>) => {
    if (err.response?.status === 401) {
      clearAuth()
      // 避免在登录页重复跳转
      if (!location.pathname.startsWith("/login")) {
        location.href = "/login"
      }
      return Promise.reject(new Error("登录已过期，请重新登录"))
    }
    const detail =
      err.response?.data?.detail ??
      (err.response ? `HTTP ${err.response.status}` : err.message)
    return Promise.reject(new Error(detail))
  }
)

export interface JoinJobItem {
  raw: string
  status: string
  title?: string | null
  error?: string
  muted?: string        // ok / failed / skipped，未开启静音时为空
  mute_error?: string
}

export interface JoinJobAccount {
  account_id: number
  account_name: string
  status: string
  error?: string
  items: JoinJobItem[]
}

export interface JoinJob {
  id: string
  state: string
  total: number
  done: number
  accounts: JoinJobAccount[]
  targets: string[]
  mute?: boolean
}

export interface SpeakJobAccount {
  account_id: number
  account_name: string
  status: string
  title?: string | null
  error?: string
}

export interface SpeakJob {
  id: string
  state: string
  total: number
  done: number
  group: string
  text: string
  accounts: SpeakJobAccount[]
}

export const api = {  // —— 账号 ——
  listAccounts: () => http.get<Account[]>("/accounts").then((r) => r.data),
  loginStart: (phone: string) =>
    http
      .post<{
        phone: string
        needs_code: boolean
        code_type?: string
        already_added?: { id: number; name: string; enabled: boolean } | null
      }>("/accounts/login/start", {
        phone,
      })
      .then((r) => r.data),
  loginResend: (phone: string, forceSms: boolean) =>
    http
      .post<{ resent: boolean; code_type?: string; force_sms: boolean }>(
        "/accounts/login/resend",
        { phone, force_sms: forceSms }
      )
      .then((r) => r.data),
  joinBatch: (accountIds: number[], text: string, delay: number, mute = false) =>
    http
      .post<{ job_id: string; total: number }>("/join/batch", {
        account_ids: accountIds,
        text,
        delay,
        mute,
      })
      .then((r) => r.data),
  joinJob: (jobId: string) =>
    http.get<JoinJob>(`/join/jobs/${jobId}`).then((r) => r.data),
  speakBatch: (accountIds: number[], group: string, text: string, delay: number) =>
    http
      .post<{ job_id: string; total: number }>("/speak/send", {
        account_ids: accountIds,
        group,
        text,
        delay,
      })
      .then((r) => r.data),
  speakJob: (jobId: string) =>
    http.get<SpeakJob>(`/speak/jobs/${jobId}`).then((r) => r.data),
  loginCode: (phone: string, code: string) =>
    http
      .post<{ needs_password?: boolean; done?: boolean; account?: Account }>(
        "/accounts/login/code",
        { phone, code }
      )
      .then((r) => r.data),
  loginPassword: (phone: string, password: string) =>
    http
      .post<{ done?: boolean; account?: Account }>("/accounts/login/password", {
        phone,
        password,
      })
      .then((r) => r.data),
  setEnabled: (id: number, enabled: boolean) =>
    http
      .post<{ ok: boolean; enabled: boolean }>(
        `/accounts/${id}/enable?enabled=${enabled}`
      )
      .then((r) => r.data),
  startAccount: (id: number) =>
    http
      .post<{ ok: boolean; running: boolean }>(`/accounts/${id}/start`)
      .then((r) => r.data),
  stopAccount: (id: number) =>
    http
      .post<{ ok: boolean; running: boolean }>(`/accounts/${id}/stop`)
      .then((r) => r.data),
  setMonitor: (id: number, enabled: boolean) =>
    http
      .post<{ ok: boolean; monitor_enabled: boolean }>(
        `/accounts/${id}/monitor?enabled=${enabled}`
      )
      .then((r) => r.data),
  setClaim: (id: number, enabled: boolean) =>
    http
      .post<{ ok: boolean; claim_enabled: boolean }>(
        `/accounts/${id}/claim?enabled=${enabled}`
      )
      .then((r) => r.data),
  setProxy: (id: number, proxy: string | null) =>
    http
      .post<{ ok: boolean; proxy: string | null; restarted: boolean }>(
        `/accounts/${id}/proxy`,
        { proxy }
      )
      .then((r) => r.data),
  deleteAccount: (id: number) =>
    http.delete<{ ok: boolean }>(`/accounts/${id}`).then((r) => r.data),

  // —— QR 扫码登录 ——
  qrStart: () =>
    http.post<QRStart>("/accounts/login/qr/start").then((r) => r.data),
  qrPoll: (bind_id: string) =>
    http
      .post<QRPoll>("/accounts/login/qr/poll", { bind_id })
      .then((r) => r.data),
  qrPassword: (bind_id: string, password: string) =>
    http
      .post<{ done?: boolean; account?: Account }>(
        "/accounts/login/qr/password",
        { bind_id, password }
      )
      .then((r) => r.data),

  // —— Session 批量导入 ——
  importSessions: (sessions: string[]) =>
    http
      .post<ImportResult>("/accounts/import-sessions", { sessions })
      .then((r) => r.data),

  // —— 模块开关 ——
  getModules: () => http.get<ModuleToggle[]>("/modules").then((r) => r.data),
  toggleModule: (key: string, enabled: boolean) =>
    http
      .put<ModuleToggle>(`/modules/${key}`, { enabled })
      .then((r) => r.data),
  batchToggleModules: (enabled: boolean) =>
    http
      .post<{ ok: boolean; count: number; enabled: boolean }>("/modules/batch", {
        enabled,
      })
      .then((r) => r.data),
  getModuleConfig: (key: string) =>
    http
      .get<ModuleConfigField[]>(`/modules/${key}/config`)
      .then((r) => r.data),
  updateModuleConfig: (key: string, data: Record<string, string>) =>
    http
      .put<ModuleConfigField[]>(`/modules/${key}/config`, data)
      .then((r) => r.data),
  getModuleStatus: <T = FulilaiPoolStatus | CaptchaStatus>(key: string) =>
    http.get<T>(`/modules/${key}/status`).then((r) => r.data),

  // —— 系统配置 ——
  getChatLogBotStatus: async () => (await http.get<{state:string;username:string}>("/settings/chat-log-bot-status")).data,
  getSpeakBotStatus: async () => (await http.get<{state:string;username:string;group_count:number}>("/settings/speak-bot-status")).data,
  getSettings: () => http.get<Settings>("/settings").then((r) => r.data),
  updateSettings: (data: Partial<Settings>) =>
    http.put<Settings>("/settings", data).then((r) => r.data),

  // —— 秒包记录 ——
  getRecords: (page = 1, size = 20, okOnly = false, failOnly = true) =>
    http
      .get<RecordPage>("/records", { params: { page, size, ok_only: okOnly, fail_only: failOnly } })
      .then((r) => r.data),
  getRecordStats: () =>
    http.get<RecordStats>("/records/stats").then((r) => r.data),

  // —— WebApp 领取日志 ——
  getWebappLogs: (page = 1, size = 20, result = "") =>
    http
      .get<WebappLogPage>("/webapp-logs", { params: { page, size, result } })
      .then((r) => r.data),
  clearWebappLogs: () =>
    http.delete<{ ok: boolean; deleted: number }>("/webapp-logs").then((r) => r.data),

  // —— 秒包群组 ——
  listGroups: () =>
    http.get<MonitoredGroup[]>("/groups").then((r) => r.data),
  scanGroups: () =>
    http.post<MonitoredGroup[]>("/groups/scan").then((r) => r.data),
  toggleGroup: (id: number, enabled: boolean) =>
    http
      .put<MonitoredGroup>(`/groups/${id}/toggle`, { enabled })
      .then((r) => r.data),
  pinGroup: (id: number, pinned: boolean) =>
    http
      .put<MonitoredGroup>(`/groups/${id}/pin`, { pinned })
      .then((r) => r.data),
  batchToggleGroups: (enabled: boolean) =>
    http
      .post<{ ok: boolean; count: number }>("/groups/batch", { enabled })
      .then((r) => r.data),
  removeGroup: (id: number) =>
    http.delete<{ ok: boolean }>(`/groups/${id}`).then((r) => r.data),

  // —— 总览 ——
  getOverview: () => http.get<Overview>("/overview").then((r) => r.data),

  // —— 屏蔽规则 ——
  getBlocklist: () => http.get<BlockList>("/blocklist").then((r) => r.data),
  addBlockRule: (rule: {
    target_type: BlockType
    target_id: number | string
    target_name?: string | null
    note?: string | null
  }) => http.post<BlockRule>("/blocklist", rule).then((r) => r.data),
  removeBlockRule: (id: number) =>
    http.delete<{ ok: boolean }>(`/blocklist/${id}`).then((r) => r.data),
  setBlockPrivate: (enabled: boolean) =>
    http
      .put<{ ok: boolean; block_private: boolean }>("/blocklist/private", {
        enabled,
      })
      .then((r) => r.data),
  getUseAdminBlocklist: () =>
    http.get<{ use_admin: boolean; is_admin: boolean }>("/blocklist/use-admin").then((r) => r.data),
  setUseAdminBlocklist: (enabled: boolean) =>
    http
      .put<{ ok: boolean; use_admin: boolean }>("/blocklist/use-admin", {
        enabled,
      })
      .then((r) => r.data),

  // —— Web 用户认证 ——
  login: (username: string, password: string) =>
    http
      .post<{ token: string; user: WebUser }>("/auth/login", { username, password })
      .then((r) => {
        setToken(r.data.token)
        setUser(r.data.user)
        return r.data.user
      }),
  me: () =>
    http.get<WebUser>("/auth/me").then((r) => r.data),
  listUsers: () =>
    http.get<Array<{ id: number; username: string; is_admin: boolean; created_at: string }>>(
      "/auth/users"
    ).then((r) => r.data),
  createUser: (username: string, password: string, is_admin = false) =>
    http
      .post<{ ok: boolean; id: number; username: string }>("/auth/users", {
        username,
        password,
        is_admin,
      })
      .then((r) => r.data),
  deleteUser: (id: number) =>
    http.delete<{ ok: boolean }>(`/auth/users/${id}`).then((r) => r.data),
  // doc_id 为 19 位整数，超 JS Number 精度上限，全链路用字符串传输
  listEmojiManual: () =>
    http.get<Array<{ doc_id: string; character: string; native_emoji: string | null; note: string | null; source: string; created_at: string; updated_at: string }>>(
      "/emoji/manual"
    ).then((r) => r.data),
  importEmojiManual: (items: Array<{ doc_id: string; character: string; native_emoji?: string | null; note?: string | null }>) =>
    http.post<{ imported: number }>("/emoji/manual", { items }).then((r) => r.data),
  deleteEmojiManual: (doc_id: string) =>
    http.delete<{ deleted: number }>(`/emoji/manual/${doc_id}`).then((r) => r.data),
  fetchEmojiSet: (short_name: string) =>
    http.post<Array<{ doc_id: string; alt: string; thumb_b64: string }>>(
      "/emoji/set", { short_name }
    ).then((r) => r.data),
}


export const thinkpacket = thinkpacketApi(http)


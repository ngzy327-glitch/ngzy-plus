import type { AxiosInstance } from "axios"

export interface DeviceTemplate {
  device_model: string
  system_version: string
  app_version: string
  lang_code: string
  system_lang_code: string
}

export interface FingerprintLog {
  id: number
  chat_title: string | null
  kind: string | null
  wallet: string | null
  amount: string | null
  ok: boolean
  result_msg: string | null
  path: string | null          // FAST / AI
  fingerprint_used: DeviceTemplate | null
  proxy_used: string | null
  created_at: string
}

export interface FingerprintAccount {
  id: number
  phone: string
  name?: string
  username?: string
  enabled: boolean
  status: string
  monitor_enabled: boolean
  claim_enabled: boolean
  running: boolean
  connected: boolean
  proxy?: string | null
  device_json?: DeviceTemplate | null
  fingerprint_enabled: boolean
  web_profile?: string | null
  ai_enabled: boolean
}

export function fingerprintApi(http: AxiosInstance) {
  return {
    templates: () => http.get<Record<string, DeviceTemplate>>("/fingerprint/templates").then((r) => r.data),
    accounts: () => http.get<FingerprintAccount[]>("/fingerprint/accounts").then((r) => r.data),
    update: (id: number, data: Partial<FingerprintAccount>) =>
      http.put<FingerprintAccount>(`/fingerprint/${id}`, data).then((r) => r.data),
    toggle: (id: number, enabled: boolean) =>
      http.post<{ account_id: number; fingerprint_enabled: boolean }>(
        `/fingerprint/${id}/toggle?enabled=${enabled}`
      ).then((r) => r.data),
    ip: (id: number) =>
      http.get<{ ip: string | null; proxy: string | null; ok: boolean; error?: string }>(
        `/fingerprint/${id}/ip`
      ).then((r) => r.data),
    test: (id: number) =>
      http.get<{ account_id: number; running: boolean; note: string }>(
        `/fingerprint/${id}/test`
      ).then((r) => r.data),
    logs: (id: number, limit = 50) =>
      http.get<FingerprintLog[]>(`/fingerprint/${id}/logs`, { params: { limit } }).then((r) => r.data),
  }
}

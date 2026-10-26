import type { AxiosInstance } from "axios"

export interface ThinkpacketTrigger {
  id: number
  account_name?: string | null
  chat_title?: string | null
  kind?: string | null
  original_text?: string | null
  ai_reasoning?: string | null
  ai_decision?: { mode: string; button_index: number } | null
  status: string
  result_msg?: string | null
  created_at: string
}

export interface ThinkConfig {
  enabled: boolean
  wallet_whitelist: string
  min_per_packet: string
  qa_bank: string
}

export function thinkpacketApi(http: AxiosInstance) {
  return {
    triggers: (limit = 50, status?: string) =>
      http.get<ThinkpacketTrigger[]>("/thinkpacket/triggers", { params: { limit, status } }).then((r) => r.data),
    get: (id: number) =>
      http.get<ThinkpacketTrigger & { buttons_json?: any[] }>(`/thinkpacket/${id}`).then((r) => r.data),
    retry: (id: number) =>
      http.post(`/thinkpacket/${id}/retry`).then((r) => r.data),
    config: () =>
      http.get<ThinkConfig>("/thinkpacket/config").then((r) => r.data),
    saveConfig: (body: ThinkConfig) =>
      http.put("/thinkpacket/config", body).then((r) => r.data),
  }
}

"""API 请求/响应模型。"""
from datetime import datetime

from pydantic import BaseModel, field_serializer


# ---- 账号 ----
class AccountOut(BaseModel):
    id: int
    phone: str
    owner_id: int | None = None      # 归属 web 用户（管理员区分自己/子账户的号）
    owner_name: str | None = None    # 归属用户名（仅管理员列表返回）
    user_id: int | None = None
    name: str | None = None
    username: str | None = None
    enabled: bool
    status: str
    monitor_enabled: bool = True
    claim_enabled: bool = True
    running: bool = False
    connected: bool = False          # telethon 实际连接态
    has_session: bool = False
    groups_count: int = 0
    proxy: str | None = None
    ai_enabled: bool = True
    avatar_url: str | None = None    # 头像端点 URL（懒加载，404=无头像）
    uptime_s: float | None = None    # 本次运行时长（秒），未运行=None
    detected: int = 0                # 本次运行累计：检测/成功/失败
    success: int = 0
    failed: int = 0
    created_at: datetime | None = None

    model_config = {"from_attributes": True}


class ProxyUpdate(BaseModel):
    proxy: str | None = None


class LoginResend(BaseModel):
    phone: str
    force_sms: bool = False


class LoginStart(BaseModel):
    phone: str


class LoginCode(BaseModel):
    phone: str
    code: str


class LoginPassword(BaseModel):
    phone: str
    password: str


# ---- QR 扫码登录 ----
class QRLoginPoll(BaseModel):
    bind_id: str


class QRLoginPassword(BaseModel):
    bind_id: str
    password: str


# ---- Session 批量导入 ----
class ImportSessions(BaseModel):
    sessions: list[str]


# ---- 系统配置 ----
class SettingsUpdate(BaseModel):
    speak_bot_token: str | None = None
    speak_bot_admin_ids: str | None = None
    speak_bot_enabled: str | None = None
    speak_bot_group_ids: str | None = None   # 允许下达指令的群 ID 白名单（-100 开头，逗号分隔）
    chat_log_bot_token: str | None = None
    chat_log_bot_admin_ids: str | None = None
    chat_log_bot_enabled: str | None = None
    vision_api_key: str | None = None
    vision_base_url: str | None = None
    vision_model: str | None = None
    vision_models: str | None = None
    vision_providers_json: str | None = None   # 多厂商并发配置（JSON 数组）
    max_attempts: int | str | None = None
    notify_bot_token: str | None = None
    notify_primary_id: str | None = None        # 首要通知账号（Telegram 数字 ID，留空=通知本人）
    direct_keywords: str | None = None
    capmonster_key: str | None = None
    # 领取策略过滤（均为字符串形态，解析见 settings_store.parse_filter_settings）
    filter_keywords: str | None = None        # 换行分隔关键词黑名单
    filter_currency_mode: str | None = None   # off|white|black
    filter_currencies: str | None = None      # 逗号分隔币种
    filter_min_amounts: str | None = None     # JSON {"USDT":1,"*":0.5}
    filter_skip_conditions: str | None = None  # 逗号分隔条件类型
    filter_block_wallets: str | None = None    # 逗号分隔钱包标识 kkpay,dlqb,...
    filter_block_tokens: str | None = None     # 逗号分隔币种/代币关键词 kkcoin,kk币,jbcoin,...
    wallet_whitelist: str | None = None         # 逗号/换行分隔 bot username（钱包白名单）
    poll_groups: str | None = None              # 游牧群轮询（每行 群,账号ID,间隔秒）
    link_verify_bot_ids: str | None = None     # 超链验证红包 bot 白名单（数字 ID / @username）


# ---- 秒包群组 ----
class GroupOut(BaseModel):
    id: int
    chat_id: int
    title: str | None = None
    username: str | None = None
    members_count: int | None = None
    chat_type: str = "group"       # 'group' | 'channel'
    avatar_url: str | None = None
    enabled: bool = True
    pinned: bool = False
    source_count: int = 0          # 几个账号在这个群里
    source_account_ids: list[int] = []  # 哪些账号在这个群里
    updated_at: datetime | None = None


class GroupToggle(BaseModel):
    enabled: bool


class GroupBatchToggle(BaseModel):
    enabled: bool


class GroupPin(BaseModel):
    pinned: bool


class SpeakBatch(BaseModel):
    """批量发言请求：账号 + 目标群（@用户名/公开链接）+ 文本 + 账号间间隔（秒）。"""
    account_ids: list[int]
    group: str
    text: str
    delay: float = 3.0


class JoinBatch(BaseModel):
    """批量加群请求：账号 + 多行群链接 + 间隔 + 加入后是否静音（免打扰）。"""
    account_ids: list[int]
    text: str
    delay: float = 2.0
    mute: bool = False


# ---- 模块开关 ----
class ModuleOut(BaseModel):
    key: str
    label: str
    enabled: bool
    description: str
    sort: int

    model_config = {"from_attributes": True}


class ModuleUpdate(BaseModel):
    enabled: bool


class ModuleBatchToggle(BaseModel):
    enabled: bool


# ---- 屏蔽规则 ----
class BlockRuleIn(BaseModel):
    target_type: str          # group | channel | user | bot
    # 所有类型均支持 @用户名（后端解析为数字 ID 后存储）；也可直接填数字 ID（群/频道为负数）
    target_id: int | str
    target_name: str | None = None
    note: str | None = None


class BlockRuleOut(BaseModel):
    id: int
    target_type: str
    target_id: int
    target_name: str | None = None
    note: str | None = None
    created_at: datetime | None = None

    model_config = {"from_attributes": True}


class BlockPrivateUpdate(BaseModel):
    enabled: bool


class EmojiManualItem(BaseModel):
    """单条手动映射：会员符号 doc_id → 字符。"""
    doc_id: int
    character: str
    native_emoji: str | None = None
    note: str | None = None


class EmojiManualImport(BaseModel):
    """批量导入手动映射。"""
    items: list[EmojiManualItem]


class EmojiManualOut(BaseModel):
    # doc_id 是 19 位整数，超 JS Number 精度上限；出参序列化为字符串防前端丢精度
    doc_id: int
    character: str
    native_emoji: str | None = None
    note: str | None = None
    source: str
    created_at: datetime
    updated_at: datetime

    @field_serializer("doc_id")
    def _ser_doc_id(self, v: int) -> str:
        return str(v)

    model_config = {"from_attributes": True}


class EmojiSetFetch(BaseModel):
    """从 emoji 包链接拉取所有 custom emoji。"""
    short_name: str  # 来自 t.me/addemoji/<short_name>


class EmojiSetItem(BaseModel):
    """emoji 包中的单个 custom emoji。"""
    # 同 EmojiManualOut：出参字符串化，避免前端 JSON.parse 丢精度
    doc_id: int
    alt: str  # 原生 emoji（如 💦）
    thumb_b64: str  # 缩略图 base64（方便前端展示）

    @field_serializer("doc_id")
    def _ser_doc_id(self, v: int) -> str:
        return str(v)


class EmojiRecognize(BaseModel):
    """AI 批量识别 emoji 包的字符（整包 short_name 或指定 doc_ids）。"""
    short_name: str | None = None
    doc_ids: list[int] | None = None
    want_digit: bool | None = None   # 期望类型：True 数字 / False 字母 / None 自动
    save: bool = True                # 识别成功后直接写入映射库
    concurrency: int = 8             # AI 并发数（1-8）


class EmojiRecognizedItem(BaseModel):
    doc_id: int
    character: str

    @field_serializer("doc_id")
    def _ser_doc_id(self, v: int) -> str:
        return str(v)


class EmojiRecognizeOut(BaseModel):
    total: int
    recognized: int
    items: list[EmojiRecognizedItem]

"""数据库表模型。"""
from datetime import datetime

from sqlalchemy import (JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class User(Base):
    """Web 控制台用户（多租户隔离：每个用户只能看到自己的 Telegram 账号）。"""
    __tablename__ = "web_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # 到期时间（NULL = 永久，管理员手动开通的子账户不受期限制约）
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    # 来源：manual（管理员手动）/ payment（营销 bot 自动开通）
    source: Mapped[str] = mapped_column(String(16), default="manual")
    # 套餐版本：pro（加强）/ std（普通），管理员手动开通的为空
    tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 可登录的 TG 账号数量上限（pro=5, std=3），管理员/NULL=不限
    max_accounts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 付款买家的 Telegram user_id（便于 bot 回访）
    buyer_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Account(Base):
    """Telegram 账号（含 StringSession 登录态）。"""
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="SET NULL"), nullable=True, index=True)
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_string: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    monitor_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    claim_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 账号代理（socks5://user:pass@host:port），空=直连
    proxy: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Telegram 头像缩略图（data:image/jpeg;base64,...），登录/启动时同步
    avatar_b64: Mapped[str | None] = mapped_column(Text, nullable=True)
    # new(未登录) / authorized(已登录) / running(监听中) / stopped / error
    status: Mapped[str] = mapped_column(String(16), default="new")
    last_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Setting(Base):
    """系统配置（key-value，如 AI 模型/key）。"""
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ModuleToggle(Base):
    """红包模块开关（direct / webapp ...）。"""
    __tablename__ = "module_toggles"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    label: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[str] = mapped_column(String(255), default="")
    sort: Mapped[int] = mapped_column(Integer, default=0)


class EmojiMapping(Base):
    """Custom Emoji 映射缓存。

    KKPay 等会生成无限多的 emoji 包（doc_id/set_id 都不重复），但相同字符的
    缩略图字节完全一致。因此以缩略图 MD5（thumb_hash）为稳定缓存键，doc_id 仅作参考。
    """
    __tablename__ = "emoji_mappings"

    id: Mapped[int] = mapped_column(primary_key=True)
    thumb_hash: Mapped[str | None] = mapped_column(String(32), index=True, unique=True)
    set_id: Mapped[int] = mapped_column(BigInteger, index=True)
    set_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    doc_id: Mapped[int] = mapped_column(BigInteger, index=True)
    character: Mapped[str] = mapped_column(String(4))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class EmojiManualMapping(Base):
    """手动校准的 Custom Emoji 映射库（以 doc_id 为主键，用户喂入）。

    用户提供「会员符号 doc_id → 字母/数字」的准确映射，解码时优先命中此表，
    不再依赖 AI 识别，从根本上避免认错。键必须是 custom emoji 的 document_id
    （会员符号），而非原生 Unicode emoji，因为同一原生符号在不同 emoji 包中
    可能映射到不同字符。
    """
    __tablename__ = "emoji_manual_mappings"

    doc_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    character: Mapped[str] = mapped_column(String(4))
    native_emoji: Mapped[str | None] = mapped_column(String(16), nullable=True)
    note: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="manual")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MonitoredGroup(Base):
    """秒包群组：所有账号窗口汇总去重，每群独立开关（默认开启）。"""
    __tablename__ = "monitored_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    members_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chat_type: Mapped[str] = mapped_column(String(16), default="group")  # 'group' | 'channel'
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    avatar_b64: Mapped[str | None] = mapped_column(Text, nullable=True)  # 头像缩略图 base64（含 data URI）
    source_accounts: Mapped[str | None] = mapped_column(String(255), nullable=True)  # 逗号分隔 account_id
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BlockRule(Base):
    """屏蔽规则：命中的红包来源直接忽略（不检测 / 不领取 / 不通知 / 不广播）。

    target_type:
      - group   : 群组 chat_id
      - channel : 频道 chat_id
      - user    : 发红包的用户 user_id
      - bot     : 红包来源 bot id（via_bot 或发送 bot）
    「屏蔽所有私信」是开关，单独存 settings.block_private（不在此表）。

    owner_id 为 NULL 表示管理员全局策略（新子账户首次启动时复制一份作为初始策略）；
    非 NULL 表示该子账户自己的策略，只作用于他自己的账号，可自由增删。
    """
    __tablename__ = "block_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=True, index=True)
    target_type: Mapped[str] = mapped_column(String(16), index=True)  # group|channel|user|bot
    target_id: Mapped[int] = mapped_column(BigInteger, index=True)
    target_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WebappLog(Base):
    """WebApp 网页验证领取日志：一次领取一行，只保留关键节点。

    step 表示最终到达的阶段（用于定位卡在哪步）：
      start   已发 /start，但没收到验证 WebView
      webview 验证页已打开，但没有任何线路提交成功
      submit  验证码已提交，bot 未在超时内回执
      done    bot 已回执（成功/失败文本）
    ms_* 为各阶段耗时（毫秒）。
    """
    __tablename__ = "webapp_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True, index=True)
    account_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    chat: Mapped[str | None] = mapped_column(String(128), nullable=True)
    bot: Mapped[str | None] = mapped_column(String(64), nullable=True)
    step: Mapped[str] = mapped_column(String(16), default="start")
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    fail_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    amount: Mapped[str | None] = mapped_column(String(32), nullable=True)
    winner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    output: Mapped[str | None] = mapped_column(Text, nullable=True)  # bot 回执原文
    # 阶段耗时（毫秒）：点击网页 / 执行操作(识别+提交) / 等待回执 / 总计
    ms_webview: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ms_submit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ms_result: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON 各模型线路明细
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True)


class GrabRecord(Base):
    """抢包记录（供 Web 端可视化）。"""
    __tablename__ = "grab_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    account_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    chat: Mapped[str | None] = mapped_column(String(128), nullable=True)
    target_bot: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    wallet: Mapped[str | None] = mapped_column(String(16), nullable=True)  # 来源钱包
    conditions: Mapped[str | None] = mapped_column(String(255), nullable=True)  # 逗号分隔条件
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    amount: Mapped[str | None] = mapped_column(String(32), nullable=True)
    winner: Mapped[str | None] = mapped_column(String(16), nullable=True)
    total_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    report: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ThinkpacketTrigger(Base):
    """fasi AI 触发过的 captcha 红包记录（分流器存，前端展示）。"""
    __tablename__ = "thinkpacket_triggers"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    account_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    chat_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    msg_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    original_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    buttons_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    ai_reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_decision: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Product(Base):
    """营销商品：售卖控制台子账号的时长套餐。"""
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))           # 如「月卡」
    price: Mapped[float] = mapped_column(Float, default=0)  # 法币售价（元）
    stars: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 固定 Stars 数，覆盖汇率换算
    days: Mapped[int] = mapped_column(Integer, default=30)  # 开通后的有效期天数
    tier: Mapped[str] = mapped_column(String(16), default="pro")  # pro(加强) / std(普通)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Order(Base):
    """支付订单：营销 bot 下单 → 支付回调 → 开通子账号。"""
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_no: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    product_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    buyer_tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    buyer_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount: Mapped[float] = mapped_column(Float, default=0)
    days: Mapped[int] = mapped_column(Integer, default=0)
    # pending / paid / delivered / expired / failed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    pay_channel: Mapped[str | None] = mapped_column(String(16), nullable=True)   # okpay / kkpay
    pay_order_no: Mapped[str | None] = mapped_column(String(128), nullable=True)  # 第三方订单号
    pay_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_callback: Mapped[str | None] = mapped_column(Text, nullable=True)
    web_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Telegram 内置支付的 charge id（便于对账）
    telegram_charge_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider_charge_id: Mapped[str | None] = mapped_column(String(128), nullable=True)


class RedPacket(Base):
    """时长红包：管理员发放，用户点击领取免费控制台时长。

    - 每个红包有固定的 days / tier / max_claims
    - 每个买家只能领一次（按 buyer_tg_id 去重，见 RedPacketClaim）
    - 领完或过期后按钮置灰
    """
    __tablename__ = "red_packets"

    id: Mapped[int] = mapped_column(primary_key=True)
    creator_tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    days: Mapped[int] = mapped_column(Integer, default=1)
    tier: Mapped[str] = mapped_column(String(16), default="pro")  # pro / std
    max_claims: Mapped[int] = mapped_column(Integer, default=10)
    claimed_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active / finished
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TwitterWatch(Base):
    """推特账号监控列表：轮询 RSSHub 获取新推文并推送到监控频道。

    - last_tweet_id：已推送的最新推文 ID（数字字符串），用于增量推送
    - 新加账号首轮只记录基线不推送，避免刷屏历史推文
    """
    __tablename__ = "twitter_watches"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    last_tweet_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 基线是否已建立（False → 首轮只记录 last_tweet_id，不推送）
    initialized: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RedPacketClaim(Base):
    """红包领取记录（用于一人一包去重）。"""
    __tablename__ = "red_packet_claims"

    id: Mapped[int] = mapped_column(primary_key=True)
    packet_id: Mapped[int] = mapped_column(
        ForeignKey("red_packets.id", ondelete="CASCADE"), index=True)
    claimant_tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    claimant_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

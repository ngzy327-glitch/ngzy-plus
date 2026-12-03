"""配置/模块存储：缺省播种、读取、更新，并组装每账号的 RunConfig。"""
import asyncio
import json
import logging
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core.config import RunConfig, _parse_models, config
from core.crypto import decrypt_session

from .db import SessionLocal
from .models import BlockRule, ModuleToggle, MonitoredGroup, Setting, User

log = logging.getLogger("backend.settings")

# 全局设置（系统配置页）
SETTING_KEYS = ["speak_bot_token", "speak_bot_admin_ids", "speak_bot_enabled",
                "speak_bot_group_ids", "chat_log_bot_token", "chat_log_bot_admin_ids", "chat_log_bot_enabled", "vision_api_key", "vision_base_url", "vision_model",
                "vision_models", "vision_providers_json", "max_attempts", "notify_bot_token",
                # 首要通知账号（Telegram 数字用户 ID）：填写后该归属下所有账号的领取通知
                # 统一发给它，而不是各账号通知本人
                "notify_primary_id",
                "direct_keywords", "capmonster_key",
                # 领取策略过滤（core/filters.py）
                "filter_keywords", "filter_currency_mode", "filter_currencies",
                "filter_min_amounts", "filter_skip_conditions",
                "filter_block_wallets", "filter_block_tokens",
                # 钱包白名单（识别放行；屏蔽策略/过滤仍然至上）
                "wallet_whitelist",
                # 游牧群轮询（不加入群也能抢的公开群）
                "poll_groups",
                # 思考红包独立策略（命中白名单钱包绕过主过滤，只判单包金额）
                "think_filter_enabled", "think_wallet_whitelist", "think_min_per_packet",
                # 答题库（captcha 题库：问题关键词=答案，命中直接点按钮，不走 AI）
                "captcha_qa_bank",
                # 屏蔽：私信总开关（群/频道/用户/机器人走 block_rules 表）
                "block_private",
                # 子账户是否使用管理员屏蔽策略（"1" 开）
                "use_admin_blocklist", "vbipay_accounts", "vbipay_min_amount",
                # 超链验证红包：只对这些 bot 生效（数字 ID / @username，逗号或换行分隔）
                "link_verify_bot_ids"
]


def _safe_float(v) -> float:
    try:
        return float(str(v or "").strip() or 0)
    except (TypeError, ValueError):
        return 0.0

# 钱包白名单默认值：bot username（小写不带@，逗号分隔）。控制台可改，保存即热更新。
_DEFAULT_WALLET_WHITELIST = ("hongbao_hb_fs_bot,chyl,xcyl,xingli,okpay,kkpay,"
                             "dlqb,ftpay,hbfasongkbot,kpay,yhzfb,fllqb,ppay")

# 领取条件的合法类型（与 detector.CONDITION_LABELS 对齐，locked 是状态不是条件）
_VALID_CONDITIONS = {"premium", "group", "user", "turnover", "winloss"}

# 各模块独立配置（模块页弹窗编辑）
MODULE_CONFIG_FIELDS: dict[str, list[dict]] = {
    "captcha": [
        {"key": "vision_api_key", "label": "AI API Key", "type": "password",
         "hint": "Custom Emoji 识别密钥（阿里云百炼 DashScope sk- 开头）"},
        {"key": "vision_base_url", "label": "API Base URL", "type": "text",
         "hint": "OpenAI 兼容端点"},
        {"key": "vision_model", "label": "识别模型", "type": "text",
         "hint": "如 qwen3.8-flash"},
    ],
    "webapp": [
        {"key": "vision_api_key", "label": "AI API Key", "type": "password",
         "hint": "网页验证码识别密钥（阿里云百炼 DashScope sk- 开头）"},
        {"key": "vision_base_url", "label": "API Base URL", "type": "text",
         "hint": "OpenAI 兼容端点"},
        {"key": "vision_model", "label": "主模型", "type": "text",
         "hint": "单次识别默认模型，如 qwen3.8-flash"},
        {"key": "vision_models", "label": "并发模型列表（单厂商）", "type": "text",
         "hint": "多模型并发，格式 model:tag 逗号分隔。如 qwen3.8-flash:flash,qwen3.7-plus:plus"},
        {"key": "vision_providers_json", "label": "多厂商并发配置（JSON）", "type": "textarea",
         "hint": "JSON 数组，每项 {model,tag,api_key,base_url}。填写后覆盖上面的单厂商配置。"
                 "示例见仓库 README 或 vision_providers.json.example。留空则用单厂商配置。"},
    ],
    "fulilai": [
        {"key": "capmonster_key", "label": "打码服务 API Key", "type": "password",
         "hint": "福利来红包 hCaptcha 打码密钥。CapMonster 已不支持 hCaptcha，"
                 "请用 YesCaptcha / Capsolver / 2Captcha 的 key（不填则模块不生效）"},
        {"key": "provider", "label": "打码服务商", "type": "text",
         "hint": "yescaptcha / capsolver / 2captcha / capmonster，留空自动按 key 识别"},
        {"key": "pool_size", "label": "候选 Token 数量", "type": "text",
         "hint": "后台维持的 hCaptcha token 数量（默认 1，越多响应越快但越费钱）"},
        {"key": "pool_enabled", "label": "打码池开关", "type": "switch",
         "hint": "关闭后停止后台打码，节省费用"},
    ],
}

# (key, label, description, sort, enabled)
MODULE_DEFAULTS = [
    ("direct", "关键词领取", "群内 callback 按钮一步到账，无验证码（最快）", 1, True),
    ("captcha", "窗口验证码", "群内算式验证码，自动解题点击（答案跨账号共享）", 2, True),
    ("dm_captcha", "私信验证码", "群内跳转 bot 私聊解算式验证码（wlqb 等）", 3, True),
    ("webapp", "网页验证", "URL 网页图片验证码，AI 多模型并发识别（okpay/kkpay）", 4, True),
    ("fulilai", "福利来红包", "hCaptcha token 池 + HTTP 领取（需打码 Key，未充值请保持关闭）", 5, False),
    ("vbipay", "VBiPay红包", "群链接跳转 VbiPayBot 私聊 → 网页点领取（无验证码，需开浏览器）", 6, True),
    ("link_verify", "超链验证", "蓝色文字超链 → bot 私聊验证码按钮题（仅对控制台 Bot 白名单内生效）", 8, True),
    ("tz", "天子娱乐0597", "蓝色文字超链 → Mini App 悬浮红包 → 点「开」（页面驱动，需开浏览器）", 9, True),
    ("ucg", "UCG幸运箱", "群消息领取红包卡片 → MainWebView 主小程序 → 点中央幸运箱（页面驱动，需开浏览器）", 10, True),
]


def _models_to_str(models) -> str:
    return ",".join(f"{m}:{t}" for m, t in models)


def _defaults() -> dict:
    return {
        "chat_log_bot_token": "",
        "chat_log_bot_admin_ids": str(config.marketing_admin_id) if config.marketing_admin_id else "",
        "speak_bot_token": "",
        "speak_bot_admin_ids": str(config.marketing_admin_id) if config.marketing_admin_id else "",
        "speak_bot_enabled": "0",
        "speak_bot_group_ids": "",       # 允许下达指令的群 ID；留空=群里一律不生效
        "chat_log_bot_enabled": "0",
        "vision_api_key": config.vision_api_key,
        "vision_base_url": config.vision_base_url,
        "vision_model": config.vision_model,
        "vision_models": _models_to_str(config.vision_models),
        "vision_providers_json": "",   # 留空=用 vision_models 单厂商；填 JSON=多厂商并发
        "max_attempts": str(config.max_attempts),
        "notify_bot_token": config.notify_bot_token,
        "notify_primary_id": "",      # 留空=各账号通知本人；填写=统一通知该数字 ID
        "direct_keywords": "领取",
        "capmonster_key": "",
        # 领取策略过滤：默认全部不启用
        "filter_keywords": "",        # 换行分隔
        "filter_currency_mode": "off",  # off|white|black
        "filter_currencies": "",      # 逗号分隔，大写
        "filter_min_amounts": '{"CNY":200,"USDT":70,"TRX":333}',  # JSON 对象，各币种最低领取金额
        "filter_skip_conditions": "",  # 逗号分隔 premium,turnover,...
        "filter_block_wallets": "",   # 逗号分隔钱包标识 kkpay,dlqb,...
        "filter_block_tokens": "kkcoin,jbcoin,wlcoin",    # 逗号分隔币种/代币关键词
        "wallet_whitelist": _DEFAULT_WALLET_WHITELIST,  # 钱包白名单（逗号分隔 bot username）
        # 超链验证红包：留空 = 整条链路不动作；填 bot 数字 ID（或 @username）后生效
        "link_verify_bot_ids": "",
        # 游牧群轮询：每行 `群,账号ID,间隔秒`（账号ID 可多个用 + 连接；留空=交给 id 最小的启用账号）
        "poll_groups": "",
        # 思考红包独立策略：命中白名单钱包完全绕过主过滤，只判单个红包金额
        "think_filter_enabled": "0",   # "1" 开
        "think_wallet_whitelist": "kpay",   # 逗号分隔，小写
        "think_min_per_packet": "kpay:10",  # 钱包:单包最低金额，逗号分隔
        # 答题库：每行 `问题关键词=答案1/答案2`，命中直接用答案匹配按钮文字（不走 AI）
        "captcha_qa_bank": ("频道官方用户名=NG99/ng99\n"
                            "合集机器人用户名=heji/nn28\n"
                            "电子=nn88/ng66/ngyx_bot"),
        "block_private": "0",         # 屏蔽所有私信红包（"1" 开）
        "use_admin_blocklist": "0",   # 子账户是否使用管理员屏蔽策略（"1" 开）
    }


# —— 系统配置按归属分离 ——
# 管理员 = 全局原始 key（owner_id=None）；子账户 = 前缀 `u{uid}:` 的独立 key。
# 子账户首次使用配置时复制管理员当前值作为初始策略，之后互不影响。
_OWNER_KEY_RE = re.compile(r"u\d+:")


def setting_key(key: str, owner_id: int | None) -> str:
    """配置 key 的归属命名空间：管理员原样，子账户加 `u{uid}:` 前缀。"""
    return key if owner_id is None else f"u{owner_id}:{key}"


def _is_owner_scoped(key: str) -> bool:
    """是否属于某个账号的私有 key（含屏蔽策略/种子标记），不应混入管理员视图。"""
    return bool(_OWNER_KEY_RE.match(key)) or key.startswith("block_private:") \
        or key.startswith("use_admin_blocklist:") \
        or key.startswith("block_seed_done:") or key.startswith("settings_seed_done:")


# 个人类配置：不继承管理员的值，子账户一律从空开始（避免通知串到别人账号）
_PERSONAL_SETTING_KEYS = {"notify_primary_id"}


async def _ensure_personal_settings(session, uid: int) -> bool:
    """补齐个人类配置的自有隔离值（空），避免回退到管理员的个人设置。"""
    changed = False
    for k in _PERSONAL_SETTING_KEYS:
        own = f"u{uid}:{k}"
        if await session.get(Setting, own) is None:
            session.add(Setting(key=own, value=""))
            changed = True
    return changed


async def ensure_settings_seed(session, user: User) -> None:
    """子账户首次使用系统配置时，复制管理员当前全局配置作为自己的初始值。

    只复制一次（settings marker 记录）；已存在的自有 key 不覆盖。
    个人类配置（首要通知账号）不继承管理员值，固定从空开始，保证通知隔离。
    之后子账户怎么改都只影响自己的账号，管理员也一样。"""
    if user.is_admin:
        return
    marker = f"settings_seed_done:{user.id}"
    if await session.get(Setting, marker):
        # 老种子补齐个人类隔离值（新增配置项时也走这里）
        if await _ensure_personal_settings(session, user.id):
            await session.commit()
        return
    raw = {r.key: r.value
           for r in (await session.execute(select(Setting))).scalars().all()}
    prefix = f"u{user.id}:"
    for k, v in raw.items():
        if k.startswith("chat_log_bot_") or k.startswith("speak_bot_"):
            continue
        # 私信开关由屏蔽策略自己的种子维护（block_private:{uid}），避免双写
        if _is_owner_scoped(k) or k == "block_private":
            continue
        own = f"{prefix}{k}"
        if own not in raw:
            session.add(Setting(key=own, value="" if k in _PERSONAL_SETTING_KEYS else v))
    session.add(Setting(key=marker, value="1"))
    try:
        await session.commit()
    except IntegrityError:
        # 并发首次请求撞主键：另一个请求已完成播种，直接使用其结果
        await session.rollback()


# 屏蔽规则：群/频道 → 按 chat_id 拦；用户/机器人 → 按发送者/via_bot id 拦
_BLOCK_CHAT_TYPES = {"group", "channel"}
_BLOCK_SENDER_TYPES = {"user", "bot"}


async def load_blocklist(session, owner_id: int | None = None) -> tuple[set[int], set[int]]:
    """读取屏蔽规则 → (blocked_chat_ids, blocked_sender_ids)。

    owner_id 为 None 读管理员全局策略，否则读该子账户自己的策略。"""
    q = select(BlockRule)
    q = q.where(BlockRule.owner_id.is_(None)) if owner_id is None \
        else q.where(BlockRule.owner_id == owner_id)
    rows = (await session.execute(q)).scalars().all()
    chats = {r.target_id for r in rows if r.target_type in _BLOCK_CHAT_TYPES}
    senders = {r.target_id for r in rows if r.target_type in _BLOCK_SENDER_TYPES}
    return chats, senders


def block_private_key(owner_id: int | None) -> str:
    """「屏蔽所有私信」开关的 settings key：管理员全局 / 子账户独立。"""
    return "block_private" if owner_id is None else f"block_private:{owner_id}"


_SEED_MARKER = "block_seed_done:"


async def ensure_block_seed(session, user: User) -> None:
    """子账户首次启用屏蔽策略时，把管理员当前策略复制一份作为自己的初始策略。

    只复制一次（用 settings marker 记录）；之后子账户怎么改都只影响自己的账号。
    管理员账户不参与（直接使用全局策略）。
    付费购买的子账号（source=payment）不继承管理员的群组/用户/bot 屏蔽规则，
    但仍继承「屏蔽所有私信」开关；金额过滤由 ensure_settings_seed 单独处理。"""
    if user.is_admin:
        return
    marker = f"{_SEED_MARKER}{user.id}"
    if await session.get(Setting, marker):
        return
    own = (await session.execute(
        select(BlockRule.id).where(BlockRule.owner_id == user.id).limit(1))).first()
    if not own:
        # 付费用户不继承管理员的群组/用户/bot/频道屏蔽规则，从零开始
        if getattr(user, "source", None) != "payment":
            rows = (await session.execute(
                select(BlockRule).where(BlockRule.owner_id.is_(None)))).scalars().all()
            for r in rows:
                session.add(BlockRule(owner_id=user.id, target_type=r.target_type,
                                      target_id=r.target_id, target_name=r.target_name,
                                      note=r.note))
        # 所有子账号都继承「屏蔽所有私信」开关
        gs = await get_settings(session)
        session.add(Setting(key=block_private_key(user.id),
                            value=gs.get("block_private", "0")))
    session.add(Setting(key=marker, value="1"))
    await session.commit()


async def resolve_block_owner(session, owner_id: int | None) -> int | None:
    """账号归属 → 策略/配置 owner：管理员（或无人属）用全局 None，子账户用其 user id。

    首次解析子账户时同时播种屏蔽策略与系统配置（复制管理员当前值）。"""
    if not owner_id:
        return None
    user = await session.get(User, owner_id)
    if user is None or user.is_admin:
        return None
    await ensure_block_seed(session, user)
    await ensure_settings_seed(session, user)
    return owner_id


def parse_filter_settings(s: dict) -> dict:
    """把 DB 字符串形态的过滤配置解析成 RunConfig 字段（list/set/dict）。
    settings 路由热推送与 build_runconfig 共用，保证两处口径一致；坏数据一律忽略。"""
    keywords = [k.strip() for k in (s.get("filter_keywords") or "")
                .replace("\r", "").split("\n") if k.strip()]

    mode = (s.get("filter_currency_mode") or "off").strip()
    if mode not in ("off", "white", "black"):
        mode = "off"

    currencies = {c.strip().upper() for c in (s.get("filter_currencies") or "").split(",")
                  if c.strip()}

    mins: dict[str, float] = {}
    raw_mins = (s.get("filter_min_amounts") or "").strip()
    if raw_mins:
        try:
            obj = json.loads(raw_mins)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    cur = str(k).strip().upper()
                    if not cur:
                        continue
                    try:
                        mins[cur] = float(v)
                    except (TypeError, ValueError):
                        continue
        except (ValueError, TypeError):
            log.warning("filter_min_amounts 不是合法 JSON，已忽略: %r", raw_mins)

    skip_conds = {c.strip() for c in (s.get("filter_skip_conditions") or "").split(",")
                  if c.strip()} & _VALID_CONDITIONS

    block_wallets = {w.strip().lstrip("@").lower()
                     for w in (s.get("filter_block_wallets") or "").split(",")
                     if w.strip()}
    block_tokens = {t.strip() for t in (s.get("filter_block_tokens") or "").split(",")
                    if t.strip()}

    return {
        "filter_keywords": keywords,
        "filter_currency_mode": mode,
        "filter_currencies": currencies,
        "filter_min_amounts": mins,
        "filter_skip_conditions": skip_conds,
        "filter_block_wallets": block_wallets,
        "filter_block_tokens": block_tokens,
    }


def parse_wallet_whitelist(s: dict) -> set:
    """把 DB 字符串形态的钱包白名单解析成 username 集合（小写不带@）。
    settings 路由热推送与 build_runconfig 共用，保证口径一致。"""
    return {u.strip().lstrip("@").lower()
            for u in (s.get("wallet_whitelist") or "").replace("\n", ",").split(",")
            if u.strip()}


def parse_notify_primary_id(s: dict) -> int | None:
    """首要通知账号：解析 Telegram 数字用户 ID；空/非法返回 None（通知账号本人）。

    settings 路由热推送与 build_runconfig 共用，保证口径一致。"""
    digits = re.sub(r"[^0-9]", "", (s.get("notify_primary_id") or "").strip())
    if not digits:
        return None
    try:
        uid = int(digits)
    except ValueError:
        return None
    return uid if uid > 0 else None


def parse_poll_groups(s: dict, account_id: int) -> list[dict]:
    """解析游牧群轮询配置，返回「本账号应轮询」的群列表。

    存储格式：每行 ``群,账号ID,间隔秒``
      - 群：username 或 t.me 链接（dwgq / https://t.me/dwgq）
      - 账号ID：可多个用 ``+`` 连接（``1+2``）；**留空 = 所有启用账号都参与**
      - 间隔秒：每个账号的轮询周期，默认 4，夹在 1.5~30 之间

    非成员账号收不到 NewMessage 推送，只能靠 getHistory 轮询发现新红包。
    多点轮询靠「相位错开」分摊请求：同一群的 N 个账号各自间隔 interval，
    但起始相位按 account_id 均匀分布，等效于全局每秒 N/interval 次均匀采样。"""
    raw = (s.get("poll_groups") or "").strip()
    if not raw:
        return []
    out: list[dict] = []
    for line in re.split(r"[\n;；]", raw):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[,，]", line)]
        name = parts[0].lstrip("@").strip()
        if "t.me/" in name:
            name = name.rsplit("t.me/", 1)[-1].strip("/")
        if not name:
            continue
        accs: list[int] = []
        if len(parts) > 1 and parts[1]:
            accs = [int(x) for x in re.split(r"[+/\s]+", parts[1]) if x.isdigit()]
        interval = 4.0
        if len(parts) > 2 and parts[2]:
            try:
                interval = max(1.5, min(float(parts[2]), 30.0))
            except ValueError:
                pass
        if accs and account_id not in accs:
            continue
        out.append({"username": name, "interval": interval})
    return out


def parse_think_settings(s: dict) -> dict:
    """思考红包独立策略：开关 / 接管钱包白名单 / 单包最低金额。

    think_min_per_packet 格式：``kpay:10,okpay:5``（钱包:单个红包最低金额）。
    坏数据一律忽略，不影响其余配置生效。"""
    enabled = (s.get("think_filter_enabled") or "0").strip().lower() in (
        "1", "true", "on", "yes")

    wallets = {w.strip().lstrip("@").lower()
               for w in (s.get("think_wallet_whitelist") or "kpay")
               .replace("\n", ",").split(",") if w.strip()}

    mins: dict[str, float] = {}
    for part in (s.get("think_min_per_packet") or "").replace("\n", ",").split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        w, _, v = part.partition(":")
        w = w.strip().lstrip("@").lower()
        if not w:
            continue
        try:
            mins[w] = float(v.strip())
        except (TypeError, ValueError):
            log.warning("think_min_per_packet 项非法，已忽略: %r", part)

    return {
        "think_filter_enabled": enabled,
        "think_wallet_whitelist": wallets,
        "think_min_per_packet": mins,
    }


def parse_qa_bank(s: dict) -> dict[str, list[str]]:
    """答题库：每行 ``问题关键词=答案1/答案2`` → {关键词: [答案...]}。

    命中逻辑在 core.dispatcher：红包问题文本包含关键词时，
    直接用答案去匹配按钮文字（忽略大小写/空格/装饰符），不走 AI。坏行忽略。"""
    bank: dict[str, list[str]] = {}
    for line in (s.get("captcha_qa_bank") or "").replace("\r", "").split("\n"):
        line = line.strip()
        if not line or "=" not in line:
            continue
        q, _, a = line.partition("=")
        q = q.strip()
        answers = [x.strip() for x in re.split(r"[/、,，|]", a) if x.strip()]
        if q and answers:
            bank[q] = answers
    return bank


async def seed_defaults(session):
    """首次启动把 .env 当前值播种到 DB（已存在的设置不覆盖）。
    模块的 label/description/sort 始终对齐 MODULE_DEFAULTS（仅 enabled 保留用户选择）。"""
    existing = set((await session.execute(select(Setting.key))).scalars().all())
    for k, v in _defaults().items():
        if k not in existing:
            session.add(Setting(key=k, value=v or ""))
    ex_mod = {m.key: m for m in (await session.execute(select(ModuleToggle))).scalars().all()}
    for key, label, desc, sort, enabled in MODULE_DEFAULTS:
        row = ex_mod.get(key)
        if row is None:
            session.add(ModuleToggle(key=key, label=label, description=desc,
                                     sort=sort, enabled=enabled))
        else:
            # 名称/描述/排序对齐最新定义，enabled 保留用户开关状态
            row.label = label
            row.description = desc
            row.sort = sort
    await session.commit()
    await _migrate_to_module_configs(session)


async def _migrate_to_module_configs(session):
    """一次性迁移：把全局视觉/密钥配置复制到各模块独立配置（已存在的不覆盖）。"""
    existing = set((await session.execute(select(Setting.key))).scalars().all())
    gs = await get_settings(session)
    migrations = {
        "mod.webapp.vision_api_key": gs.get("vision_api_key", ""),
        "mod.webapp.vision_base_url": gs.get("vision_base_url", ""),
        "mod.webapp.vision_model": gs.get("vision_model", ""),
        "mod.webapp.vision_models": gs.get("vision_models", ""),
        "mod.captcha.vision_api_key": gs.get("vision_api_key", ""),
        "mod.captcha.vision_base_url": gs.get("vision_base_url", ""),
        "mod.captcha.vision_model": gs.get("vision_model", ""),
        "mod.fulilai.capmonster_key": (gs.get("capmonster_key", "")
                                       or gs.get("twocaptcha_key", "")),
    }
    added = False
    for k, v in migrations.items():
        if k not in existing and v:
            session.add(Setting(key=k, value=v))
            added = True
    if added:
        await session.commit()


async def get_settings(session, owner_id: int | None = None) -> dict:
    """读取指定归属的有效系统配置。

    owner_id=None = 管理员全局配置；int = 该子账户自己的配置（缺失项回退全局/默认）。
    子账户的私有 key 不会混入管理员视图。"""
    rows = (await session.execute(select(Setting))).scalars().all()
    raw = {r.key: r.value for r in rows}
    d = {k: v for k, v in raw.items() if not _is_owner_scoped(k)}
    if owner_id is not None:
        prefix = f"u{owner_id}:"
        d.update({k[len(prefix):]: v for k, v in raw.items() if k.startswith(prefix)})
        # 私信开关沿用屏蔽策略的独立 key
        bp = f"block_private:{owner_id}"
        if bp in raw:
            d["block_private"] = raw[bp]
    for k, v in _defaults().items():
        d.setdefault(k, v or "")
    return d


async def update_settings(session, data: dict, owner_id: int | None = None):
    """写入指定归属的系统配置（管理员全局 / 子账户私有命名空间）。"""
    rows = {r.key: r for r in (await session.execute(select(Setting))).scalars().all()}
    for k, v in data.items():
        if k not in SETTING_KEYS and not k.startswith("block_private:"):
            continue
        # block_private 由 blocklist 路由写入（管理员写 "block_private"，
        # 子账户写 "block_private:{uid}"）；SettingsUpdate 不含此字段，
        # 系统配置页不会覆盖，无需在此跳过。
        db_key = setting_key(k, owner_id)
        val = "" if v is None else str(v)
        if db_key in rows:
            rows[db_key].value = val
        else:
            session.add(Setting(key=db_key, value=val))
    await session.commit()


async def get_modules(session):
    return (await session.execute(
        select(ModuleToggle).order_by(ModuleToggle.sort))).scalars().all()


async def update_module(session, key: str, enabled: bool):
    m = await session.get(ModuleToggle, key)
    if m:
        m.enabled = enabled
        await session.commit()
    return m


async def modules_dict(session) -> dict:
    return {m.key: m.enabled for m in await get_modules(session)}


async def get_module_config(session, module_key: str) -> list[dict]:
    """返回模块配置字段列表（含当前值），供前端渲染表单。"""
    fields = MODULE_CONFIG_FIELDS.get(module_key)
    if not fields:
        return []
    db_keys = [f"mod.{module_key}.{f['key']}" for f in fields]
    rows = (await session.execute(
        select(Setting).where(Setting.key.in_(db_keys)))).scalars().all()
    db_map = {r.key: r.value for r in rows}
    return [{**f, "value": db_map.get(f"mod.{module_key}.{f['key']}", "")} for f in fields]


async def get_module_config_values(session, module_key: str) -> dict:
    """返回模块配置 key→value 字典（用于 build_runconfig）。"""
    fields = MODULE_CONFIG_FIELDS.get(module_key)
    if not fields:
        return {}
    db_keys = [f"mod.{module_key}.{f['key']}" for f in fields]
    rows = (await session.execute(
        select(Setting).where(Setting.key.in_(db_keys)))).scalars().all()
    db_map = {r.key: r.value for r in rows}
    return {f["key"]: db_map.get(f"mod.{module_key}.{f['key']}", "") for f in fields}


async def update_module_config(session, module_key: str, data: dict):
    """更新模块配置。"""
    fields = MODULE_CONFIG_FIELDS.get(module_key)
    if not fields:
        return
    valid_keys = {f["key"] for f in fields}
    existing = {r.key: r for r in (await session.execute(
        select(Setting).where(Setting.key.like(f"mod.{module_key}.%"))
    )).scalars().all()}
    for k, v in data.items():
        if k not in valid_keys:
            continue
        db_key = f"mod.{module_key}.{k}"
        val = "" if v is None else str(v)
        if db_key in existing:
            existing[db_key].value = val
        else:
            session.add(Setting(key=db_key, value=val))
    await session.commit()


def _module_cfg_from_settings(s: dict, module_key: str) -> dict:
    """从已拉取的全量 settings dict 中解析模块独立配置（mod.{key}.{field}），
    避免为每个模块再单独查一次 DB（原先 3 次冗余跨境往返）。"""
    fields = MODULE_CONFIG_FIELDS.get(module_key)
    if not fields:
        return {}
    return {f["key"]: s.get(f"mod.{module_key}.{f['key']}", "") for f in fields}


def parse_vision_providers(raw: str, fallback: list[dict]) -> list[dict]:
    """解析多厂商视觉并发配置（JSON 数组 [{model,tag,api_key,base_url}]）。

    空/非法/无有效条目时回退 fallback（vision_providers.json 文件或单厂商）。"""
    providers: list[dict] = []
    if raw and raw.strip():
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and (item.get("model") or "").strip():
                        providers.append({
                            "model": item["model"].strip(),
                            "tag": (item.get("tag") or item["model"]).strip(),
                            "api_key": (item.get("api_key") or "").strip(),
                            "base_url": (item.get("base_url") or "").strip(),
                        })
        except json.JSONDecodeError as e:
            log.warning(f"vision_providers_json 解析失败，回退默认: {e}")
    return providers or list(fallback)


async def build_runconfig(session, account) -> RunConfig:
    """为单个账号组装有效运行配置（DB 设置 + 模块 + 账号 StringSession）。

    DB 往返优化：原先 6 次顺序查询 → 现 2 次。
    ① get_settings 一次拉全量 settings（已含 mod.* 键，模块配置直接解析，省 3 次）；
    ② modules_dict 与 disabled groups 用独立 session 并行（gather）。"""
    # 策略/配置按 owner 分离：管理员账号走全局，子账户走自己的配置（首次自动复制管理员值）
    block_owner = await resolve_block_owner(session, getattr(account, "owner_id", None))
    s = await get_settings(session, block_owner)
    # 管理员全局“首要通知账号”：子账户的领取通知额外汇总一份给管理员
    global_s = s if block_owner is None else await get_settings(session, None)
    # 子账户开启「使用管理员屏蔽策略」→ 屏蔽规则与私信开关跟随管理员全局
    eff_block_owner = block_owner
    if block_owner is not None and (s.get("use_admin_blocklist") or "0") == "1":
        eff_block_owner = None

    # 模块独立配置：从 settings dict 解析，零额外查询
    webapp_cfg = _module_cfg_from_settings(s, "webapp")
    captcha_cfg = _module_cfg_from_settings(s, "captcha")
    fulilai_cfg = _module_cfg_from_settings(s, "fulilai")

    # 模块开关 + 关闭秒包的群：彼此独立 → 并行查询（各自独立 session，避免同 session 并发）
    async def _load_mods() -> dict:
        async with SessionLocal() as ms:
            return await modules_dict(ms)

    async def _load_disabled() -> set:
        async with SessionLocal() as ds:
            rows = (await ds.execute(
                select(MonitoredGroup.chat_id).where(
                    MonitoredGroup.enabled.is_(False)))).scalars().all()
            return {cid for cid in rows if cid}

    async def _load_block() -> tuple[set, set]:
        async with SessionLocal() as bs:
            return await load_blocklist(bs, eff_block_owner)

    mods, disabled_ids, block = await asyncio.gather(
        _load_mods(), _load_disabled(), _load_block())
    blocked_chats, blocked_senders = block

    # webapp 视觉配置（模块级 → 全局 → .env）
    vision_key = (webapp_cfg.get("vision_api_key")
                  or s.get("vision_api_key", "") or config.vision_api_key)
    vision_base = (webapp_cfg.get("vision_base_url")
                   or s.get("vision_base_url", "") or config.vision_base_url)
    vision_model = (webapp_cfg.get("vision_model")
                    or s.get("vision_model", "") or config.vision_model)
    vision_models_raw = webapp_cfg.get("vision_models") or s.get("vision_models", "")
    # 多厂商并发配置（JSON）：模块级 → 全局 → vision_providers.json 文件 → 回退单厂商
    vision_providers_raw = (webapp_cfg.get("vision_providers_json")
                            or s.get("vision_providers_json", ""))
    vision_providers = parse_vision_providers(vision_providers_raw, config.vision_providers)

    # fulilai capmonster key（模块级 → 全局；兼容旧存储名 twocaptcha_key）
    capmonster = (fulilai_cfg.get("capmonster_key")
                  or fulilai_cfg.get("twocaptcha_key")
                  or s.get("capmonster_key") or s.get("twocaptcha_key", ""))

    try:
        max_att = int(s.get("max_attempts") or config.max_attempts)
    except (TypeError, ValueError):
        max_att = config.max_attempts
    raw_kw = s.get("direct_keywords", "领取")
    direct_kw = [k.strip() for k in raw_kw.split(",") if k.strip()]
    # disabled_ids 已在上方与 modules 并行取得
    return RunConfig(
        api_id=config.api_id,
        api_hash=config.api_hash,
        session=decrypt_session(account.session_string),
        vision_api_key=vision_key,
        vision_base_url=vision_base,
        vision_model=vision_model,
        vision_models=_parse_models(vision_models_raw),
        vision_providers=vision_providers,
        max_attempts=max_att,
        notify_bot_token=s.get("notify_bot_token", ""),
        notify_primary_id=parse_notify_primary_id(s),
        monitor_bot_token=config.monitor_bot_token,
        monitor_usernames=set(config.monitor_usernames),
        monitor_chat_id=config.monitor_chat_id,
        chrome_path=config.chrome_path,
        modules={
            "direct": mods.get("direct", True),
            "captcha": mods.get("captcha", True),
            "dm_captcha": mods.get("dm_captcha", True),
            "webapp": mods.get("webapp", True),
            "fulilai": mods.get("fulilai", True),
            "vbipay": mods.get("vbipay", True),
            "kk7": mods.get("kk7", True),   # 7C 红包（账号范围另由 kk7.json 控制）
            "link_verify": mods.get("link_verify", True),  # 超链验证（bot 白名单由系统配置控制）
            "tz": mods.get("tz", True),     # 天子娱乐 0597 TZ Mini App（页面驱动）
            "ucg": mods.get("ucg", True),   # UCG 幸运箱（MainWebView 页面驱动）
        },
        capmonster_key=capmonster,
        direct_keywords=direct_kw,
        wallet_whitelist=parse_wallet_whitelist(s),
        poll_groups=parse_poll_groups(s, account.id),
        account_id=account.id,
        # 7C 红包账号范围由 core/kk7_policy.py 的 4 个会员号硬门槛决定
        owner_id=int(getattr(account, "owner_id", 0) or 0),
        disabled_chat_ids=disabled_ids,
        monitor_enabled=getattr(account, "monitor_enabled", True),
        claim_enabled=getattr(account, "claim_enabled", True),
        vbipay_accounts=frozenset(int(x) for x in (s.get("vbipay_accounts") or "").split(",") if x.strip().isdigit()),
        vbipay_min_amount=_safe_float(s.get("vbipay_min_amount")),
        module_configs={
            "captcha": captcha_cfg,
            "webapp": webapp_cfg,
            "fulilai": fulilai_cfg,
        },
        proxy=getattr(account, "proxy", None) or None,
        ai_enabled=getattr(account, "ai_enabled", True),
        blocked_chat_ids=blocked_chats,
        blocked_sender_ids=blocked_senders,
        block_owner_id=block_owner,
        settings_owner_id=block_owner,
        block_private=((global_s if eff_block_owner is None else s).get("block_private") or "0") == "1",
        **parse_filter_settings(s),
        **parse_think_settings(s),
        qa_bank=parse_qa_bank(s),
    )

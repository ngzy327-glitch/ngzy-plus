"""7C(PC7C) 红包接入策略：账号范围 / 配置 / Premium 校验（server-local，热读）。

配置文件 /opt/ngzy-plus-config/kk7.json，缺项用 DEFAULTS 兜底，改完无需重启。

账号范围（用户定）：只开放「管理员自己名下、在线的 TG 会员号」：
  - owner_id 命中 admin_owner_ids（默认 [1]，即 web_users 里 is_admin=1 的 admin）
  - run.claim_enabled 为真、账号在线（runner 只分发 running 的 grabber）
  - 领到 initData 后校验 user.is_premium（7C 硬门槛），非会员自动跳过
  - 子账户（owner_id != 1）一律不参与；沈行之 id=10 已 expired/enabled=0，天然排除
  - 也可用 account_ids 显式白名单覆盖（按 DB account id，优先级更高）
"""
import json
import os
import time
from pathlib import Path

CONFIG_PATH = "/opt/ngzy-plus-config/kk7.json"

DEFAULTS = {
    "enabled": True,
    # 管理员归属；None/空 = 不限制 owner（配合 account_ids 使用）
    "admin_owner_ids": [1],
    # 显式账号白名单（DB accounts.id），非空时优先于 admin_owner_ids
    "account_ids": [],
    "require_premium": True,
    "channel": "pc7c",
    "bot": "KK7Chbbot",
    "miniapp_base": "https://kk7ch.top",
    "device_id": "a1b2c3d4e5f678901234567890abcdef12345678",
    "platform": "android",
    "user_agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
                   "Mobile/15E148 Safari/604.1"),
    "headless": True,
    "turnstile_workers": 4,
    "whisper_model": "tiny",
    "token_timeout": 25,
    "page_timeout": 10,
    "claim_timeout": 60,
    # 实时推送前提：账号必须在 @pc7c 频道内；缺失时自动加入（幂等）
    "auto_join_channel": True,
}

_cache: dict = {}
_cache_mtime: float = -1.0
_cache_ts: float = 0.0
_RELOAD_INTERVAL = 2.0


def load_config() -> dict:
    """热读配置（2s 节流 + mtime 判定），坏数据一律回退默认值。"""
    global _cache, _cache_mtime, _cache_ts
    now = time.time()
    if now - _cache_ts < _RELOAD_INTERVAL and _cache:
        return _cache
    _cache_ts = now
    cfg = dict(DEFAULTS)
    try:
        p = Path(CONFIG_PATH)
        m = p.stat().st_mtime
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in DEFAULTS:
                    cfg[k] = v
        _cache_mtime = m
    except (OSError, ValueError, TypeError):
        pass
    _cache = cfg
    return cfg


def is_enabled() -> bool:
    return bool(load_config().get("enabled", True))


def _owner_of(run) -> int:
    """管理员账号判定：优先 owner_id；老 RunConfig 无该字段时回退配置归属。"""
    oid = getattr(run, "owner_id", 0) or 0
    if oid:
        return int(oid)
    # settings_owner_id: 管理员账号为 None（全局配置），子账户为其 user id。
    # None 视为「管理员」，归到 admin_owner_ids 的第一项（默认 1）。
    sid = getattr(run, "settings_owner_id", None)
    if sid is None:
        owners = load_config().get("admin_owner_ids") or [1]
        try:
            return int(owners[0])
        except (TypeError, ValueError, IndexError):
            return 1
    return int(sid)


def account_allowed(run) -> bool:
    """该账号是否允许参与 7C 抢包（不含 Premium，Premium 在领到 initData 后校验）。"""
    cfg = load_config()
    if not cfg.get("enabled", True):
        return False
    if not getattr(run, "claim_enabled", True):
        return False

    ids = cfg.get("account_ids") or []
    if ids:
        try:
            allow = {int(x) for x in ids}
        except (TypeError, ValueError):
            allow = set()
        return int(getattr(run, "account_id", 0) or 0) in allow

    owners = cfg.get("admin_owner_ids") or []
    if owners:
        try:
            allow_owners = {int(x) for x in owners}
        except (TypeError, ValueError):
            allow_owners = {1}
        return _owner_of(run) in allow_owners
    return True


def premium_ok(user: dict) -> bool:
    """initData 里的 user 对象是否带 Premium 标识。

    Telegram WebApp initData 的 user 字段为 is_premium；兼容 premium / 字符串 "true"。
    """
    if not isinstance(user, dict):
        return False
    for k in ("is_premium", "premium"):
        v = user.get(k)
        if v is True or v == 1 or (isinstance(v, str) and v.lower() == "true"):
            return True
    return False


def runner_key() -> tuple:
    """浏览器常驻 runner 的配置指纹（配置变化则重建）。"""
    c = load_config()
    return (c.get("user_agent"), bool(c.get("headless")),
            int(c.get("turnstile_workers", 2)), c.get("whisper_model"))

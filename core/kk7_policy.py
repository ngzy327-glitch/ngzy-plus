"""7C(PC7C) 红包接入策略：账号范围 / 配置 / Premium 校验（server-local，热读）。

配置文件 /opt/ngzy-plus-config/kk7.json，缺项用 DEFAULTS 兜底，改完无需重启。

账号范围（用户 2026-11-30 确认，代码级硬门槛）：只有 4 个 TG 会员号可参与 7C，
其它账号（含管理员名下其它在线号、全部子账户）一律不分发、不启动页面：

    DB id  名称        username
      1    小蒲        jbyI444
      8    水下888米   aaalmsn
      9    无极        clvvvbl
     68    wudie       AAAngzy

  - MEMBER_ACCOUNT_IDS 是硬门槛：配置里写错 / 清空 / 丢失都不会放行非会员号
  - account_ids 只用于在这 4 个会员号内做子集开关（热更新），为空 = 4 个全开
  - 还需 run.claim_enabled、模块开关 kk7、以及 initData 的 user.is_premium
  - 非会员号即使误加入 @pc7c 频道，也只会被 runner / grabber 过滤，不会领取
"""
import json
import time
from pathlib import Path

CONFIG_PATH = "/opt/ngzy-plus-config/kk7.json"

# 用户确认的 4 个 TG 会员号（DB accounts.id）。以后新增 / 更换会员，
# 必须同步改这里和 /opt/ngzy-plus-config/kk7.json 的 account_ids。
MEMBER_ACCOUNT_IDS = frozenset({1, 8, 9, 68})

DEFAULTS = {
    "enabled": True,
    # 会员号白名单（DB accounts.id）；只允许是 MEMBER_ACCOUNT_IDS 的子集，空 = 4 个全开
    "account_ids": [1, 8, 9, 68],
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


def account_allowed(run) -> bool:
    """该账号是否允许参与 7C 抢包（不含 Premium，Premium 在领到 initData 后校验）。

    判定顺序：总开关 → claim_enabled → 会员号硬门槛 → 配置子集白名单。
    """
    cfg = load_config()
    if not cfg.get("enabled", True):
        return False
    if not getattr(run, "claim_enabled", True):
        return False

    # 硬门槛：只认 4 个会员号。owner_id / settings_owner_id 不再参与判定，
    # 配置写错、清空、丢失都不会放行其它账号。
    aid = int(getattr(run, "account_id", 0) or 0)
    if aid not in MEMBER_ACCOUNT_IDS:
        return False

    ids = cfg.get("account_ids") or []
    if not ids:
        return True
    try:
        return aid in {int(x) for x in ids}
    except (TypeError, ValueError):
        return False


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

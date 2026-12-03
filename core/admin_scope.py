"""「管理员账户」范围判定（策略级账号硬门槛，热配置，无需重启）。

适用场景：某些高价值策略只对管理员账户开放领取，其它账号（子账户名下、
无人属之外的号）一律不分发、不启动页面、不发 /start。当前接入：天子 TZ。

系统里「管理员账户」的既有语义（见 backend/chat_logs.py::admin_account_scope
与 backend/speak_bot.py::list_accounts）：

    accounts.owner_id IS NULL  OR  accounts.owner_id IN (web_users.is_admin=1)

对应 RunConfig 上两个字段：
  - owner_id           账号归属 web_users.id（0 = 无人属）
  - settings_owner_id  策略归属；管理员全局为 None，子账户为自己的 uid

判定用**双重硬门槛**（取交集，任何一条不满足都不放行），配置写错、
字段缺失都不会误放行子账户：

  ① settings_owner_id 必须是 None
  ② owner_id 必须是 0（无人属）或在 web_users.is_admin=1 的 uid 集合内

管理员 uid 集合直接从 hongbao.db 热读（30s 缓存，只读 WAL 连接），
新增/撤销管理员无需改代码；DB 不可用时回退配置里的 admin_owner_ids。

配置文件 /opt/ngzy-plus-config/admin_scope.json：

    {"enabled": true, "admin_owner_ids": [1], "account_ids": []}

  - enabled         总开关；false = 不限制（回滚用，等于旧行为）
  - admin_owner_ids DB 不可用时的管理员 uid 兜底，默认 [1]
  - account_ids     可选，进一步收窄到指定 accounts.id；空 = 全体管理员账户。
                    例如填 [1, 8, 9, 68] 就只留 4 个 TG 会员号
  - apply_to        哪些策略受此账号范围约束，默认 ["tz", "ucg"]。
                    想单独放开某个策略，把它从数组里去掉即可（热更新）

改完即时生效（2s 节流 + mtime 判定），不需要重启服务。
"""
import json
import sqlite3
import time
from pathlib import Path

CONFIG_PATH = "/opt/ngzy-plus-config/admin_scope.json"

# 与 RunConfig.owner_id / settings_owner_id 的语义保持一致
DB_PATH = Path(__file__).resolve().parent.parent / "hongbao.db"

DEFAULTS = {
    "enabled": True,
    "admin_owner_ids": [1],
    "account_ids": [],
    "apply_to": ["tz", "ucg"],
}

_RELOAD_INTERVAL = 2.0
_ADMIN_CACHE_TTL = 30.0
_cache: dict = {}
_cache_mtime: float = -1.0
_cache_ts: float = 0.0
_admin_cache: frozenset = frozenset()
_admin_ts: float = 0.0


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


def _int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _admin_owner_ids(cfg: dict) -> frozenset:
    """web_users.is_admin=1 的 uid 集合；DB 不可用时回退显式配置。"""
    global _admin_cache, _admin_ts
    now = time.time()
    if _admin_cache and now - _admin_ts < _ADMIN_CACHE_TTL:
        return _admin_cache
    ids: set[int] = set()
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        try:
            ids = {int(r[0]) for r in con.execute(
                "SELECT id FROM web_users WHERE is_admin = 1")}
        finally:
            con.close()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        ids = set()
    if not ids:
        try:
            ids = {int(x) for x in (cfg.get("admin_owner_ids") or [])}
        except (TypeError, ValueError):
            ids = {1}
    _admin_cache = frozenset(ids)
    _admin_ts = now
    return _admin_cache


def invalidate_cache() -> None:
    """测试/运维用：立即作废配置与管理员集合缓存。"""
    global _cache_ts, _admin_ts, _admin_cache
    _cache_ts = 0.0
    _admin_ts = 0.0
    _admin_cache = frozenset()


def account_allowed(run, strategy: str | None = None) -> bool:
    """该账号是否允许使用「仅管理员账户」的策略。

    strategy 传入策略 key 时，只有列在配置 apply_to 里的策略才受约束；
    未列入的策略直接放行（便于单独放开某个策略，热更新）。
    不含模块开关（由调用方用 run.modules 判断）。返回 False 表示调用方
    应直接跳过，不进入领取链路。
    """
    cfg = load_config()
    if not cfg.get("enabled", True):
        return True  # 关闭限制 = 回滚到不按账号过滤的旧行为
    if strategy is not None:
        apply_to = cfg.get("apply_to") or []
        if strategy not in apply_to:
            return True
    if not getattr(run, "claim_enabled", True):
        return False

    # 硬门槛①：策略归属必须是管理员全局；子账户为 int，直接挡掉
    if getattr(run, "settings_owner_id", None) is not None:
        return False

    # 硬门槛②：账号归属必须无人属，或属于 is_admin=1 的 web 用户
    owner = _int(getattr(run, "owner_id", 0))
    if owner and owner not in _admin_owner_ids(cfg):
        return False

    # 可选收窄：只放行指定 accounts.id（例如 4 个 TG 会员号）
    ids = cfg.get("account_ids") or []
    if ids:
        allowed = set()
        for x in ids:
            try:
                allowed.add(int(x))
            except (TypeError, ValueError):
                continue
        if not allowed:
            return False
        return _int(getattr(run, "account_id", 0)) in allowed
    return True

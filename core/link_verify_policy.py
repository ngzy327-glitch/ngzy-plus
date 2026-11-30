"""超链验证红包：bot 白名单（控制台配置，热读，无需重启）。

群里把「点击领取流水红包」做成蓝色文字超链（t.me/<bot>?start=<param>），
点进去 bot 私聊出一道「请选择正确的验证码 7216」的按钮题。这种模式只有
少数几个 bot 有，因此只对控制台里配置的 bot 生效。

配置存放：hongbao.db 的 settings 表，管理员全局 key = `link_verify_bot_ids`。
    值：逗号 / 空格 / 换行分隔的 **bot 数字 ID**（也兼容 @username）。
    识别是进程级全局开关（detector.classify 一次判定、所有账号共用），
    因此只读管理员全局配置，不合并子账户 `u{uid}:` 的私有值，避免子账户
    误开白名单导致管理员账号去抢陌生 bot。
留空 = 整条链路完全不动作（不会给任何陌生 bot 发 /start，防风控）。

热读：2s 节流，控制台保存后无需重启服务；bot 数字 ID 不匹配时会打印
日志（含解析出的 ID），可直接复制填入控制台。
"""
import os
import re
import sqlite3
import time

from .config import config

KEY = "link_verify_bot_ids"
_FALLBACK_DB = "/opt/deepseek-bot/hongbao.db"
_RELOAD_INTERVAL = 2.0

# (数字 ID 集合, username 小写集合)
_EMPTY: tuple[frozenset, frozenset] = (frozenset(), frozenset())
_cache: tuple[frozenset, frozenset] | None = None
_cache_ts: float = 0.0


def db_path() -> str:
    url = getattr(config, "database_url", "") or ""
    if "///" in url:
        path = url.split("///", 1)[1].split("?", 1)[0]
        if path.startswith("/"):
            return path
        # 相对路径一律按项目根目录解析，避免依赖进程 cwd
        return os.path.normpath(os.path.join(_FALLBACK_DB.rsplit("/", 1)[0], path))
    return _FALLBACK_DB


def parse_whitelist(raw: str) -> tuple[frozenset, frozenset]:
    """从控制台文本提取 (数字 ID 集合, username 集合)。

    容忍逗号/换行/空格/中文逗号/@；数字串（≥4 位）当 ID，其余当 username。
    """
    if not raw:
        return _EMPTY
    ids: set[int] = set()
    names: set[str] = set()
    for part in re.split(r"[,\s;，、；]+", str(raw)):
        part = part.strip().lstrip("@")
        if not part:
            continue
        if part.isdigit() and len(part) >= 4:
            ids.add(int(part))
        else:
            names.add(part.lower())
    return frozenset(ids), frozenset(names)


def load_whitelist() -> tuple[frozenset, frozenset]:
    """热读白名单（2s 节流）；DB 异常时沿用上次结果，坏数据一律不放行。"""
    global _cache, _cache_ts
    now = time.time()
    if _cache is not None and now - _cache_ts < _RELOAD_INTERVAL:
        return _cache
    _cache_ts = now
    ids: set[int] = set()
    names: set[str] = set()
    try:
        con = sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "SELECT value FROM settings WHERE key = ?", (KEY,)
            ).fetchall()
        finally:
            con.close()
        for (val,) in rows:
            a, b = parse_whitelist(val or "")
            ids |= set(a)
            names |= set(b)
    except Exception:
        return _cache if _cache is not None else _EMPTY
    _cache = (frozenset(ids), frozenset(names))
    return _cache


def has_any() -> bool:
    """是否配置了白名单（未配置时整条链路静默跳过）。"""
    ids, names = load_whitelist()
    return bool(ids or names)


def bot_allowed(bot_id: int | str | None, username: str | None = None) -> bool:
    """该 bot 是否在控制台白名单内（数字 ID 优先，username 兜底）。"""
    ids, names = load_whitelist()
    if bot_id is not None:
        try:
            if int(bot_id) in ids:
                return True
        except (TypeError, ValueError):
            pass
    if username:
        u = str(username).strip().lstrip("@").lower()
        if u and u in names:
            return True
    return False

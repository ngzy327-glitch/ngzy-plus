"""Redis 缓存层：统一连接 + key 前缀。

本地 Redis，前缀 hongbao:；所有需要缓存的模块通过本模块读写。
所有操作在 Redis 不可用时降级（读返回空、写忽略、setnx 视为抢到），
避免缓存故障直接中断红包领取；降级日志每 30 秒最多告警一次。
"""
import logging
import os
import time

import redis.asyncio as aioredis

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/10")
KEY_PREFIX = "hongbao:"

log = logging.getLogger("core.cache")
_pool: aioredis.Redis | None = None
_last_warn = 0.0


def _get_redis() -> aioredis.Redis:
    global _pool
    if _pool is None:
        _pool = aioredis.from_url(REDIS_URL, decode_responses=True)
    return _pool


def _degraded(e: Exception):
    global _last_warn
    now = time.time()
    if now - _last_warn > 30:
        _last_warn = now
        log.warning("Redis 不可用，缓存已降级: %s", e)


def key(suffix: str) -> str:
    return f"{KEY_PREFIX}{suffix}"


async def get(suffix: str) -> str | None:
    try:
        return await _get_redis().get(key(suffix))
    except Exception as e:
        _degraded(e)
        return None


async def set(suffix: str, value: str, ex: int | None = None):
    try:
        await _get_redis().set(key(suffix), value, ex=ex)
    except Exception as e:
        _degraded(e)


async def setnx(suffix: str, value: str, ex: int | None = None) -> bool:
    """原子 SET NX：键不存在才写入。返回 True 表示本次是首次写入（抢到）。
    Redis 故障时返回 True（宁可重复领取，也不整单丢弃）。"""
    try:
        return bool(await _get_redis().set(key(suffix), value, nx=True, ex=ex))
    except Exception as e:
        _degraded(e)
        return True


async def hget(suffix: str, field: str) -> str | None:
    try:
        return await _get_redis().hget(key(suffix), field)
    except Exception as e:
        _degraded(e)
        return None


async def hset(suffix: str, field: str, value: str):
    try:
        await _get_redis().hset(key(suffix), field, value)
    except Exception as e:
        _degraded(e)


async def hgetall(suffix: str) -> dict[str, str]:
    try:
        return await _get_redis().hgetall(key(suffix))
    except Exception as e:
        _degraded(e)
        return {}


async def hmset(suffix: str, mapping: dict[str, str]):
    if not mapping:
        return
    try:
        await _get_redis().hset(key(suffix), mapping=mapping)
    except Exception as e:
        _degraded(e)


async def mget(suffixes: list[str]) -> list[str | None]:
    """批量 GET，返回与 suffixes 等长的列表。"""
    if not suffixes:
        return []
    try:
        keys = [key(s) for s in suffixes]
        return await _get_redis().mget(keys)
    except Exception as e:
        _degraded(e)
        return [None] * len(suffixes)


async def mset(mapping: dict[str, str]):
    """批量 SET。"""
    if not mapping:
        return
    try:
        kv = {key(s): v for s, v in mapping.items()}
        await _get_redis().mset(kv)
    except Exception as e:
        _degraded(e)


async def delete(suffix: str):
    try:
        await _get_redis().delete(key(suffix))
    except Exception as e:
        _degraded(e)


async def close():
    global _pool
    if _pool:
        try:
            await _pool.aclose()
        except Exception as e:
            _degraded(e)
        _pool = None

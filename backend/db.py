"""数据库连接与会话（PostgreSQL / SQLite 兼容）。"""
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from core.config import config

_is_sqlite = config.database_url.startswith("sqlite")

# SQLite 用 StaticPool（内存库需单连接），PostgreSQL 用连接池参数。
if _is_sqlite:
    from sqlalchemy.pool import StaticPool
    engine = create_async_engine(
        config.database_url,
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
else:
    # 远程 RDS 连接池：扩大常驻连接、定期回收避免被服务端空闲断连后首查卡顿。
    engine = create_async_engine(
        config.database_url,
        echo=False,
        pool_pre_ping=True,     # 取连接前 ping，避开失效连接
        pool_size=10,           # 常驻连接（默认 5）
        max_overflow=20,        # 峰值额外连接（默认 10）
        pool_recycle=1800,      # 30 分钟回收，规避 RDS 空闲超时
        pool_timeout=10,        # 取连接最多等 10s（默认 30s），快速失败
    )
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def utc_iso(dt: datetime | None) -> str:
    """DB 读出的时间补 UTC 时区再序列化。

    SQLite 的 DateTime 不保存时区，server_default=func.now() 存的是 naive UTC；
    直接 isoformat() 没有时区后缀，前端 `new Date(iso)` 会按本地时区解析，
    导致北京时间显示比实际早 8 小时（日志看起来「停在 15 点」）。"""
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


class Base(DeclarativeBase):
    pass


# 轻量列迁移：create_all 只建缺失的表，不补缺失的列。新增列在此声明（幂等）。
_COLUMN_MIGRATIONS = [
    "ALTER TABLE monitored_groups ADD COLUMN IF NOT EXISTS chat_type VARCHAR(16) DEFAULT 'group'",
    "ALTER TABLE monitored_groups ADD COLUMN IF NOT EXISTS pinned BOOLEAN DEFAULT FALSE",
    "ALTER TABLE monitored_groups ADD COLUMN IF NOT EXISTS avatar_b64 TEXT",
    "ALTER TABLE grab_records ADD COLUMN IF NOT EXISTS wallet VARCHAR(16)",
    "ALTER TABLE grab_records ADD COLUMN IF NOT EXISTS conditions VARCHAR(255)",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS proxy VARCHAR(255)",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS avatar_b64 TEXT",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS owner_id INTEGER",
    "ALTER TABLE block_rules ADD COLUMN IF NOT EXISTS owner_id INTEGER",
    # 屏蔽策略按 owner 分离后，旧的 (target_type,target_id) 唯一约束会阻止子账户与
    # 管理员策略同时存在同一个目标，因此移除。
    "ALTER TABLE block_rules DROP CONSTRAINT IF EXISTS uq_block_target",
    # 营销模块：web_users 到期/来源字段
    "ALTER TABLE web_users ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP WITH TIME ZONE",
    "ALTER TABLE web_users ADD COLUMN IF NOT EXISTS source VARCHAR(16) DEFAULT 'manual'",
    "ALTER TABLE web_users ADD COLUMN IF NOT EXISTS buyer_tg_id BIGINT",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS telegram_charge_id VARCHAR(128)",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS provider_charge_id VARCHAR(128)",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS stars INTEGER",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS last_started_at TIMESTAMP WITH TIME ZONE",
    # 套餐分档：pro(加强)/std(普通) + 账号数量上限
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS tier VARCHAR(16) DEFAULT 'pro'",
    "ALTER TABLE web_users ADD COLUMN IF NOT EXISTS tier VARCHAR(16)",
    "ALTER TABLE web_users ADD COLUMN IF NOT EXISTS max_accounts INTEGER",
]


async def _migrate_block_rules_sqlite(conn):
    """SQLite 专用：补 owner_id 列，并重建表以移除旧唯一约束（唯一约束无法原地删除）。"""
    row = (await conn.execute(text(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='block_rules'"))).first()
    if not row:
        return
    ddl = row[0] or ""
    has_owner = "owner_id" in ddl
    has_unique = "UNIQUE" in ddl.upper()
    if has_owner and not has_unique:
        return
    if not has_owner:
        await conn.execute(text("ALTER TABLE block_rules ADD COLUMN owner_id INTEGER"))
    if not has_unique:
        return
    await conn.execute(text("""
        CREATE TABLE block_rules_new (
            id INTEGER PRIMARY KEY,
            owner_id INTEGER,
            target_type VARCHAR(16) NOT NULL,
            target_id BIGINT NOT NULL,
            target_name VARCHAR(128),
            note VARCHAR(255),
            created_at DATETIME
        )""" ))
    await conn.execute(text("""
        INSERT INTO block_rules_new
            (id, owner_id, target_type, target_id, target_name, note, created_at)
        SELECT id, owner_id, target_type, target_id, target_name, note, created_at
        FROM block_rules""" ))
    await conn.execute(text("DROP TABLE block_rules"))
    await conn.execute(text("ALTER TABLE block_rules_new RENAME TO block_rules"))
    await conn.execute(text("CREATE INDEX ix_block_rules_owner_id ON block_rules (owner_id)"))
    await conn.execute(text("CREATE INDEX ix_block_rules_target_type ON block_rules (target_type)"))
    await conn.execute(text("CREATE INDEX ix_block_rules_target_id ON block_rules (target_id)"))


async def _add_col_sqlite(conn, table: str, col: str, ddl: str):
    """SQLite 专用：列不存在时才 ADD COLUMN（SQLite 不支持 IF NOT EXISTS）。"""
    cols = [r[1] for r in (await conn.execute(text(f"PRAGMA table_info({table})"))).all()]
    if col not in cols:
        await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))


async def init_db():
    """建表（首次启动自动创建）+ 增量列迁移（SQLite 不支持 IF NOT EXISTS，单独处理）。"""
    from . import models  # noqa: F401  注册映射
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if _is_sqlite:
            await _migrate_block_rules_sqlite(conn)
            await _add_col_sqlite(conn, "web_users", "expires_at", "DATETIME")
            await _add_col_sqlite(conn, "web_users", "source", "VARCHAR(16) DEFAULT 'manual'")
            await _add_col_sqlite(conn, "web_users", "buyer_tg_id", "BIGINT")
            await _add_col_sqlite(conn, "orders", "telegram_charge_id", "VARCHAR(128)")
            await _add_col_sqlite(conn, "orders", "provider_charge_id", "VARCHAR(128)")
            await _add_col_sqlite(conn, "accounts", "last_started_at", "DATETIME")
            await _add_col_sqlite(conn, "products", "tier", "VARCHAR(16) DEFAULT 'pro'")
            await _add_col_sqlite(conn, "web_users", "tier", "VARCHAR(16)")
            await _add_col_sqlite(conn, "web_users", "max_accounts", "INTEGER")
        else:
            for stmt in _COLUMN_MIGRATIONS:
                await conn.execute(text(stmt))


async def get_session():
    async with SessionLocal() as session:
        yield session

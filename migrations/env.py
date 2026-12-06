"""Alembic 迁移入口。

数据库地址优先级：

1. 调用方显式传入的 sqlalchemy.url（测试与脚本用）
2. 环境变量 PERSONAL_LEDGER_DATABASE_URL
3. 应用默认值（instance/personal_ledger.db）
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

import app.models  # noqa: F401  导入以注册全部模型
from app.config import database_url
from app.db import Base

config = context.config

if config.config_file_name is not None:
    try:
        fileConfig(config.config_file_name)
    except Exception:  # pytest 内调用时日志配置可能不适用，忽略即可
        pass

target_metadata = Base.metadata


def _resolved_url() -> str:
    explicit = (config.get_main_option("sqlalchemy.url") or "").strip()
    if explicit:
        return explicit
    return (
        os.environ.get("PERSONAL_LEDGER_DATABASE_URL", "").strip() or database_url()
    )


def _is_sqlite(url: str) -> bool:
    return url.startswith("sqlite")


def _migration_connect_args(url: str) -> dict[str, object]:
    """SQLite 迁移连接参数。

    pysqlite 默认只在 DML 前隐式开启事务，DDL 会立即提交，失败的迁移因此
    留下半张新表。Python 3.12+ 的 ``autocommit=False`` 让驱动按 PEP 249
    管理事务，DDL 也进入同一事务；配合 ``transactional_ddl=True``，回填
    校验失败时建表/索引/触发器整笔回滚，alembic_version 留在旧 revision。
    """
    return {"autocommit": False} if _is_sqlite(url) else {}


def run_migrations_offline() -> None:
    context.configure(
        url=_resolved_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        transactional_ddl=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # SQLite 不支持大部分 ALTER TABLE，统一用 batch 模式渲染迁移。
    url = _resolved_url()
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=_migration_connect_args(url),
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            compare_type=True,
            # SQLite 的 DDL 在显式事务内可回滚，失败迁移不能残留新表。
            transactional_ddl=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

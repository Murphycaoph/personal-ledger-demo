"""数据库连接与会话。

约定：

- SQLite 每个连接都必须开启外键约束，否则"父子科目""分录必须挂凭证"这类约束形同虚设。
- 金额一律整数分（INTEGER），本文件不承担金额转换职责，见 app.money。
- 事务边界由服务层控制：一个业务动作一次 commit，出错整笔回滚，不留半笔凭证。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from flask import Flask, current_app, g
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


def build_engine(url: str) -> Engine:
    is_sqlite = url.startswith("sqlite")
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False} if is_sqlite else {},
    )
    if is_sqlite:
        event.listen(engine, "connect", _sqlite_on_connect)
        event.listen(engine, "begin", _sqlite_begin_immediate)
    return engine


def _sqlite_on_connect(dbapi_connection, _connection_record) -> None:
    # 事务由 SQLAlchemy 显式发 BEGIN（见 _sqlite_begin_immediate），
    # 关掉 pysqlite 的隐式延迟事务，否则"检查"与"写入"会落在不同事务里。
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


def _sqlite_begin_immediate(connection) -> None:
    """每个事务一开始就申请写锁（BEGIN IMMEDIATE）。

    过账必须在同一个写事务内完成「检查期间开放 → 写入凭证」。默认的延迟事务
    允许另一个连接在检查之后、写入之前提交关账，形成 TOCTOU（复核 R-01）。
    IMMEDIATE 让检查阶段就持锁，关账只能等在途过账结束；同理给了报表一致的
    读取快照（复核 S-03）。
    """
    connection.exec_driver_sql("BEGIN IMMEDIATE")


def init_app(app: Flask) -> None:
    engine = build_engine(app.config["DATABASE_URL"])
    factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    app.extensions["db_engine"] = engine
    app.extensions["db_session_factory"] = factory
    app.teardown_appcontext(close_session)


def get_engine() -> Engine:
    return current_app.extensions["db_engine"]


def get_session() -> Session:
    """取当前应用上下文内的会话；同一上下文内复用同一个会话。"""
    if "db_session" not in g:
        g.db_session = current_app.extensions["db_session_factory"]()
    return g.db_session


def close_session(_exc: BaseException | None = None) -> None:
    session = g.pop("db_session", None)
    if session is not None:
        session.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """业务动作的事务边界：正常退出提交，异常回滚并继续抛出。"""
    session = get_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise

"""数据库访问层：SQLite / MySQL 双后端，一份模型一套 SQL。

## 后端怎么选

`MEMORY_DB_BACKEND`：

- 空 / `sqlite`（默认）：沿用改造前的两个 SQLite 文件
  - `main` → `memory_store.db`（`t_*` 埋点表、探活、运行时配置）
  - `chat` → `chat_history.db`（对话历史，先于其它表独立落盘）
- `mysql` / `mariadb`：两个 kind 都落 `MEMORY_STORE_URL_MYSQL` 指向的同一个库
  （表名不冲突：`chat_messages` vs `t_*`）

**不回退**：选了 mysql 但连接串空着会直接抛 `RuntimeError`，而不是悄悄回退
SQLite。运维切换后端时最怕的就是「以为切了其实没切」，日志里堆了一堆
写进本地文件的样本才发现。

## 为什么 SQLite 连接要挂 PRAGMA

同一个 `memory_store.db` 上有对话历史、四张埋点表、探活、配置好几路写入。
全部走 WAL + `busy_timeout` 才能避免并发写互相打架（混用 DELETE 模式曾经
把 `-shm` 写坏，表现为 `database disk image is malformed`）。

## 时间边界

`ts` 列存的是本地时间字符串 `YYYY-MM-DD HH:MM:SS`，所以「今天」「近 7 分钟」
这类边界统一在这里用 Python 算好，再当参数传进 SQL。
不写 `date('now','localtime')` / `NOW()`：那是方言函数，换库就得改写。
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Iterator
from urllib.parse import urlparse

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

BACKEND_SQLITE = "sqlite"
BACKEND_MYSQL = "mysql"

KIND_MAIN = "main"
KIND_CHAT = "chat"

# 项目根目录（本文件在 <root>/db/ 下）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CHAT_DB_PATH = os.path.join(_ROOT, "chat_history.db")

_engines: dict[str, Engine] = {}
_sessions: dict[str, sessionmaker] = {}
_lock = threading.Lock()


# ============================================================
# 时间边界（替代 SQLite 的 datetime('now','localtime', ...)）
# ============================================================

_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


def now_str() -> str:
    """当前本地时间的 `YYYY-MM-DD HH:MM:SS`。"""
    return datetime.now().strftime(_TS_FORMAT)


def cutoff_str(*, seconds: int = 0, minutes: int = 0, days: int = 0) -> str:
    """往前推 N 秒/分钟/天的边界时间字符串，用于 `ts >= :cutoff`。"""
    delta = timedelta(seconds=seconds, minutes=minutes, days=days)
    return (datetime.now() - delta).strftime(_TS_FORMAT)


def day_start_str(days_back: int = 0) -> str:
    """今天（或前 N 天）0 点的边界字符串。

    等价于改造前的 `date(ts) = date('now','localtime')`：
    `ts` 是定长时间字符串，字典序比较与时间比较一致。
    """
    base = datetime.now() - timedelta(days=max(0, int(days_back)))
    return base.strftime("%Y-%m-%d") + " 00:00:00"


# ============================================================
# 后端与 URL
# ============================================================


def _env(name: str) -> str:
    """读环境变量并去空白；空串视为未设置（compose 的 `${VAR:-}` 会传空串）。"""
    return (os.getenv(name) or "").strip()


def backend() -> str:
    """当前后端：`sqlite` 或 `mysql`。"""
    raw = _env("MEMORY_DB_BACKEND").lower()
    if raw in ("mysql", "mariadb"):
        return BACKEND_MYSQL
    if raw and raw != BACKEND_SQLITE:
        logger.warning(
            "[db] MEMORY_DB_BACKEND=%r 不认识，按 sqlite 处理（可选 sqlite / mysql）", raw
        )
    return BACKEND_SQLITE


def is_mysql() -> bool:
    return backend() == BACKEND_MYSQL


def _mask_url(url: str) -> str:
    """日志里隐去密码。"""
    try:
        parsed = urlparse(url)
        if parsed.password:
            netloc = f"{parsed.username}:***@{parsed.hostname}"
            if parsed.port:
                netloc += f":{parsed.port}"
            return parsed._replace(netloc=netloc).geturl()
    except Exception:  # 解析失败就整体打码，宁可不打也不要漏密码
        return "<unparsable url>"
    return url


def resolve_sqlite_path(kind: str = KIND_MAIN) -> str:
    """SQLite 文件路径：`main` 用 memory_store.db，`chat` 用 CHAT_DB_PATH。"""
    if kind == KIND_CHAT:
        return _env("CHAT_DB_PATH") or DEFAULT_CHAT_DB_PATH
    return MEMORY_STORE_PATH_SQLITE


def _mysql_url() -> str:
    url = _env("MEMORY_STORE_URL_MYSQL")
    if not url:
        raise RuntimeError(
            "MEMORY_DB_BACKEND=mysql 但 MEMORY_STORE_URL_MYSQL 为空"
            "（形如 mysql+pymysql://user:pass@host:3306/dbname?charset=utf8mb4）"
        )
    return url


def _build_sqlite_engine(path: str) -> Engine:
    url = "sqlite:///:memory:" if path == ":memory:" else f"sqlite:///{os.path.abspath(path)}"
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False, "timeout": 5},
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _record):  # pragma: no cover - 由连接池触发
        cursor = dbapi_connection.cursor()
        try:
            # WAL 是库级设置，重复执行无副作用；:memory: 下会返回 memory，无妨
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()

    return engine


def _build_mysql_engine(url: str) -> Engine:
    """MySQL 连接池。

    参数与原 `db/database.py` 一致：几十人量级，池子不用更大。
    字符集不在引擎上设（`pool_charset` 不是 create_engine 的参数），
    必须写在连接串里：`...?charset=utf8mb4`。
    """
    if "charset=" not in url:
        logger.warning(
            "[db] MEMORY_STORE_URL_MYSQL 没带 charset 参数，中文可能按 latin1 存取；"
            "建议写成 ...?charset=utf8mb4"
        )
    return create_engine(
        url,
        pool_size=10,
        max_overflow=20,
        pool_pre_ping=True,
        pool_recycle=3600,
        echo=False,
    )


def get_engine(kind: str = KIND_MAIN, path: str | None = None) -> Engine:
    """懒加载 engine。

    缓存键分两种：

    - **MySQL**：固定 `"mysql"`，两个 kind 共用一个 engine（同库），
      否则一个进程会建两套连接池。
    - **SQLite**：按**文件绝对路径**缓存。测试会反复把 `CHAT_DB_PATH` /
      `MEMORY_STORE_PATH_SQLITE` 指到临时文件，按路径缓存才天然隔离；
      固定键的话第二个测试会接着写第一个测试的库。
    """
    if is_mysql():
        key = BACKEND_MYSQL
    else:
        key = os.path.abspath(path or resolve_sqlite_path(kind))
    engine = _engines.get(key)
    if engine is not None:
        return engine
    with _lock:
        engine = _engines.get(key)
        if engine is not None:
            return engine
        if is_mysql():
            url = _mysql_url()
            engine = _build_mysql_engine(url)
            logger.info("[db] 后端 MySQL: %s", _mask_url(url))
        else:
            engine = _build_sqlite_engine(key)
            logger.debug("[db] 后端 SQLite: %s", key)
        _engines[key] = engine
        _sessions[key] = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        return engine


def get_sessionmaker(kind: str = KIND_MAIN, path: str | None = None) -> sessionmaker:
    get_engine(kind, path)
    key = BACKEND_MYSQL if is_mysql() else os.path.abspath(path or resolve_sqlite_path(kind))
    return _sessions[key]


@contextmanager
def session_scope(kind: str = KIND_MAIN, path: str | None = None) -> Iterator[Session]:
    """事务上下文：正常退出 commit，异常回滚。调用方不用自己 close。"""
    session = get_sessionmaker(kind, path)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def init_schema(kind: str = KIND_MAIN, path: str | None = None) -> None:
    """建表（幂等）。只建本 kind 该管的表，不碰另一个库/另一个 kind 的表。"""
    from db import models  # 延迟导入：models 依赖本模块的 now_str

    if kind == KIND_CHAT:
        tables = [models.ChatMessage.__table__, models.ChatSession.__table__]
    else:
        tables = [
            models.ChatEvent.__table__,
            models.IntentCall.__table__,
            models.TokenUsage.__table__,
            models.ConnSample.__table__,
            models.RuntimeConfig.__table__,
            models.RuntimeConfigLog.__table__,
            models.SmartBotSkill.__table__,
        ]
    engine = get_engine(kind, path)
    models.Base.metadata.create_all(bind=engine, tables=tables)
    if kind == KIND_CHAT:
        _ensure_chat_columns(engine)


def _ensure_chat_columns(engine: Engine) -> None:
    """老库补列（`create_all` 不会给已存在的表加列）。

    目前只有一处：`chat_sessions.title`（会话标题，2026-12-14 加）。
    DDL 用两方言通用写法：`VARCHAR(64) NOT NULL DEFAULT ''`（`TEXT` 在 MySQL
    上不能带默认值）。
    """
    from sqlalchemy import inspect, text

    try:
        columns = {c["name"] for c in inspect(engine).get_columns("chat_sessions")}
    except Exception as exc:  # 表都还没有（理论上 create_all 刚建过）
        logger.warning("[db] 读 chat_sessions 结构失败，跳过补列: %s", exc)
        return
    if "title" in columns:
        return
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE chat_sessions "
                    "ADD COLUMN title VARCHAR(64) NOT NULL DEFAULT ''"
                )
            )
        logger.info("[db] chat_sessions 已补列 title（老库升级）")
    except Exception as exc:
        logger.warning("[db] chat_sessions 补列 title 失败: %s", exc)


def reset_for_tests() -> None:
    """测试钩子：丢掉缓存的 engine / session 工厂，下次按新环境变量重建。"""
    global _engines, _sessions
    with _lock:
        for engine in _engines.values():
            try:
                engine.dispose()
            except Exception:  # 已关闭的 engine 不该让测试失败
                pass
        _engines = {}
        _sessions = {}

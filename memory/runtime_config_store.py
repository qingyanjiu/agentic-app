"""运行时配置的持久化层（SQLite）。

本分支（`feature/loop-only`）没有 `db/` 目录 —— 那是 real-agent 分支的
SQLAlchemy + MySQL 一套。运行时配置只需要一张两列的表，不值得为此引入
ORM 和连接池，所以这里直接复用对话历史/探活采样所在的 `memory_store.db`，
每次操作新建连接，写法与 `memory/topology_store.py` 保持一致。

本模块只负责「怎么存」，不负责「哪些项允许改」：白名单与校验属于
`runtime_config.py`，那层才是唯一入口。

`value` 统一按字符串存取，int / float / bool 的转换交给读取端 ——
配置项会持续新增，宽字符串列下加一项只改代码里的白名单，不用动表结构。
"""
from __future__ import annotations

import logging
import sqlite3
import threading

from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS t_runtime_config (
    name TEXT PRIMARY KEY,      -- 配置项名，与 runtime_config.SPECS 的 name 一致
    value TEXT NOT NULL,        -- 覆盖值，空串是合法值（表示显式置空）
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
"""

_table_ready = False
_ready_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    """独立连接。

    `busy_timeout` + WAL 必须显式设：同一个 `memory_store.db` 上还有对话历史、
    探活采样、token 统计几路连接，全部走 WAL 才不会在并发写时互相打架。
    """
    conn = sqlite3.connect(MEMORY_STORE_PATH_SQLITE, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_table() -> None:
    """建表（幂等）。只建配置表，不碰同一个库里的其它表。"""
    global _table_ready
    if _table_ready:
        return
    with _ready_lock:
        if _table_ready:
            return
        conn = _connect()
        try:
            conn.executescript(_CREATE_SQL)
            conn.commit()
        finally:
            conn.close()
        _table_ready = True
        logger.info("[runtime-config] 表 t_runtime_config 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


def reset_for_tests() -> None:
    """测试钩子：丢掉建表标记，下次调用重新建。"""
    global _table_ready
    with _ready_lock:
        _table_ready = False


def load_all() -> dict[str, str]:
    """读出全部配置项：`{name: value}`。"""
    ensure_table()
    conn = _connect()
    try:
        rows = conn.execute("SELECT name, value FROM t_runtime_config").fetchall()
    finally:
        conn.close()
    return {str(name): str(value) for name, value in rows}


def upsert(name: str, value: str) -> None:
    """写入或覆盖一项。调用方负责校验，这里只保证落库。"""
    ensure_table()
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO t_runtime_config (name, value, updated_at)"
            " VALUES (?, ?, datetime('now','localtime'))"
            " ON CONFLICT(name) DO UPDATE SET"
            " value = excluded.value,"
            " updated_at = excluded.updated_at",
            (str(name), str(value)),
        )
        conn.commit()
    finally:
        conn.close()


def remove(name: str) -> None:
    """删除一项——语义是「取消覆盖，回落到 .env」。"""
    ensure_table()
    conn = _connect()
    try:
        conn.execute("DELETE FROM t_runtime_config WHERE name = ?", (str(name),))
        conn.commit()
    finally:
        conn.close()

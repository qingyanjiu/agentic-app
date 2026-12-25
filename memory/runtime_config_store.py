"""运行时配置的持久化层（SQLite / MySQL 双后端）。

本模块只负责「怎么存」，不负责「哪些项允许改」：白名单与校验属于
`runtime_config.py`，那层才是唯一入口。

`value` 统一按字符串存取，int / float / bool 的转换交给读取端 ——
配置项会持续新增，宽字符串列下加一项只改代码里的白名单，不用动表结构。

## 为什么 upsert 是「先查后写」而不是 ON CONFLICT

SQLite 写 `ON CONFLICT(name) DO UPDATE`，MySQL 写 `ON DUPLICATE KEY UPDATE`，
两边语法不同；SQLAlchemy 也没有跨方言统一的 upsert API。
配置保存是运维在页面上手动点的，一次最多几项，先查后写足够快，
换来一句 SQL 两库通用。
"""
from __future__ import annotations

import logging
import threading

from sqlalchemy import delete, select

from db import database
from db.models import RuntimeConfig, RuntimeConfigLog
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_table_ready = False
_ready_lock = threading.Lock()


def ensure_table() -> None:
    """建表（幂等）。只建配置表，不碰同一个库里的其它表。"""
    global _table_ready
    if _table_ready:
        return
    with _ready_lock:
        if _table_ready:
            return
        database.init_schema(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE)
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
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        rows = session.execute(
            select(RuntimeConfig.name, RuntimeConfig.value)
        ).all()
    return {str(name): "" if value is None else str(value) for name, value in rows}


def upsert(name: str, value: str) -> None:
    """写入或覆盖一项。调用方负责校验，这里只保证落库。"""
    ensure_table()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        row = session.get(RuntimeConfig, str(name))
        if row is None:
            session.add(
                RuntimeConfig(name=str(name), value=str(value), updated_at=database.now_str())
            )
        else:
            row.value = str(value)
            row.updated_at = database.now_str()


def remove(name: str) -> None:
    """删除一项——语义是「取消覆盖，回落到 .env」。"""
    ensure_table()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        session.execute(delete(RuntimeConfig).where(RuntimeConfig.name == str(name)))


def append_log(name: str, old_value: str, new_value: str, action: str, client: str = "") -> None:
    """写一行配置变更审计。值由调用方先打好码（密钥不能明文落这张表）。"""
    ensure_table()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        session.add(
            RuntimeConfigLog(
                name=str(name),
                old_value=str(old_value),
                new_value=str(new_value),
                action=str(action),
                client=str(client)[:128],
                changed_at=database.now_str(),
            )
        )


def load_logs(limit: int = 100, name: str | None = None) -> list[dict[str, str | int]]:
    """最近的配置变更记录，按时间倒序（新的在前）。"""
    ensure_table()
    capped = max(1, min(int(limit), 500))
    stmt = select(RuntimeConfigLog)
    if name:
        stmt = stmt.where(RuntimeConfigLog.name == str(name))
    stmt = stmt.order_by(RuntimeConfigLog.id.desc()).limit(capped)
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        rows = session.execute(stmt).scalars().all()
    return [
        {
            "id": int(row.id),
            "name": row.name,
            "old_value": row.old_value,
            "new_value": row.new_value,
            "action": row.action,
            "client": row.client,
            "changed_at": row.changed_at,
        }
        for row in rows
    ]

"""运行时配置的持久化层（SQLite / MySQL 共用一份模型）。

后端选择跟随 `global_config.json` 的 `memory_persistor.type`：

- `mysql` → 复用 `db/database.py` 里那个全局唯一的 MySQL 连接池；
- 其余（`sqlite` / `json`）→ 落到本地 `memory_store.db`。

为什么 `json` 模式也落 SQLite：那个开关描述的是「对话历史怎么存」，
不该让配置表跟着失联——配置项必须有一个结构化的落点，
否则切了 json 就没地方存页面改过的值了。

本模块只负责「怎么存」，不负责「哪些项允许改」：白名单与校验属于
`runtime_config.py`，那层才是唯一入口。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime

from sqlalchemy import create_engine, delete as sqlalchemy_delete, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.base import Base
from db.models import RuntimeConfig
from utils.static import MEMORY_STORE_PATH_SQLITE
from utils.utils import get_config

logger = logging.getLogger(__name__)

_engine: Engine | None = None
_engine_lock = threading.Lock()
_table_ready = False


def _resolve_persistor_type() -> str:
    """读 `global_config.json` 的持久化类型；文件缺失时按 sqlite 处理。"""
    conf = get_config().get("memory_persistor") or {}
    return str(conf.get("type") or "sqlite").strip().lower()


def _create_engine() -> Engine:
    if _resolve_persistor_type() == "mysql":
        # 复用全局连接池，不为配置表另开一套（否则一个进程两个连接池）
        from db.database import db

        logger.info("[runtime-config] 配置表使用 MySQL 后端")
        return db.engine

    logger.info("[runtime-config] 配置表使用 SQLite 后端: %s", MEMORY_STORE_PATH_SQLITE)
    # check_same_thread=False：FastAPI 的同步依赖可能在不同线程里取连接
    return create_engine(
        f"sqlite:///{MEMORY_STORE_PATH_SQLITE}",
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )


def get_engine() -> Engine:
    """懒加载连接。

    这里刻意不放在模块导入期：没人改配置时，进程启动不该因为建表而去连库。
    """
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = _create_engine()
    return _engine


def ensure_table() -> None:
    """建表（幂等）。只建配置表，不碰同一个库里的其它表。"""
    global _table_ready
    if _table_ready:
        return
    Base.metadata.create_all(bind=get_engine(), tables=[RuntimeConfig.__table__])
    _table_ready = True
    logger.info("[runtime-config] 表 %s 已就绪", RuntimeConfig.__tablename__)


def reset_for_tests() -> None:
    """测试钩子：丢掉缓存的引擎和建表标记，下次调用重新解析后端。"""
    global _engine, _table_ready
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _table_ready = False


def load_all() -> dict[str, str]:
    """读出全部配置项：`{name: value}`。"""
    ensure_table()
    with Session(get_engine()) as session:
        rows = session.execute(select(RuntimeConfig.name, RuntimeConfig.value)).all()
    return {name: value for name, value in rows}


def upsert(name: str, value: str) -> None:
    """写入或覆盖一项。调用方负责校验，这里只保证落库。"""
    ensure_table()
    with Session(get_engine()) as session:
        row = session.execute(
            select(RuntimeConfig).where(RuntimeConfig.name == name)
        ).scalar_one_or_none()
        if row is None:
            session.add(RuntimeConfig(name=name, value=value, updated_at=datetime.now()))
        else:
            row.value = value
            row.updated_at = datetime.now()
        session.commit()


def remove(name: str) -> None:
    """删除一项——语义是「取消覆盖，回落到 .env」。"""
    ensure_table()
    with Session(get_engine()) as session:
        session.execute(
            sqlalchemy_delete(RuntimeConfig).where(RuntimeConfig.name == name)
        )
        session.commit()

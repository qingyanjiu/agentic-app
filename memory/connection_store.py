"""`t_conn_sample`：在线连接数的定时采样（大屏「在线人数」曲线的数据源）。

一行一个采样点，由 `utils/connection_manager.py` 的后台任务按
`CONN_SAMPLE_INTERVAL` 秒写入。`opened_total` 是**当日累计**建立过的连接数，
进程重启时用当天最后一条样本恢复（见 `latest_opened_total_today()`），
否则大屏的「今日累计」每次重启都会被打回 0。

落点由 `db/database.py` 决定（SQLite 默认 / MySQL 可选），表结构见
`db/models.py` 的 `ConnSample`。

采样失败只打 debug：埋点不能影响服务。
"""
from __future__ import annotations

import logging
import threading

from sqlalchemy import select

from db import database
from db.models import ConnSample
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_ready = False
_ready_lock = threading.Lock()


def ensure_table() -> None:
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        database.init_schema(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE)
        _ready = True
        logger.info("[conn] 表 t_conn_sample 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


def record_sample(
    *,
    connections: int,
    users: int,
    opened_total: int,
) -> bool:
    """写一个采样点。"""
    try:
        ensure_table()
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            session.add(
                ConnSample(
                    connections=int(connections),
                    users=int(users),
                    opened_total=int(opened_total),
                )
            )
        return True
    except Exception as exc:  # 埋点失败绝不能影响服务
        logger.debug("[conn] 采样写入失败（已忽略）: %s", exc)
        return False


def latest_opened_total_today() -> int:
    """当天最后一条采样的累计连接数；没有采样（首次部署）时返回 0。

    改造前写的是 `date(ts) = date('now','localtime')`：那是 SQLite 方言。
    现在边界由 `db.database.day_start_str()` 在 Python 侧算好，
    `ts` 是定长时间字符串，`>=` 比较等价于「今天」。
    """
    try:
        ensure_table()
        today_start = database.day_start_str()
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            row = session.execute(
                select(ConnSample.opened_total)
                .where(ConnSample.ts >= today_start)
                .order_by(ConnSample.id.desc())
                .limit(1)
            ).first()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception as exc:
        logger.warning("[conn] 读取今日累计失败（按 0 处理）: %s", exc)
        return 0


if __name__ == "__main__":
    ensure_table()
    print(f"t_conn_sample ready -> {MEMORY_STORE_PATH_SQLITE}")

"""`t_conn_sample`：在线连接的定时采样，一行一个采样点。

数据来源是 `utils/connection_manager.py` 的后台采样任务（默认 60 秒一次）。
大屏用这张表算：

- 今日峰值：`MAX(connections) WHERE date(ts)=today`；
- 近 2 小时并发曲线：按 5 分钟分桶取桶内 `MAX(connections)`；
- 今日累计：取当天最后一条的 `opened_total`（累计建立过的连接数），
  进程重启后用它把内存计数器恢复回来。

为什么不每个连接事件写一行：连接建立/断开是高频动作，按事件写会把
SQLite 写放大且没有额外信息——峰值和曲线用采样就够，累计靠计数器。
写库失败静默，埋点不能影响对话。
"""
from __future__ import annotations

import logging
import sqlite3
import threading

from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS t_conn_sample (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    connections INTEGER NOT NULL DEFAULT 0,   -- 采样时刻的在线连接数
    users INTEGER NOT NULL DEFAULT 0,         -- 去重后的在线用户数
    opened_total INTEGER NOT NULL DEFAULT 0,  -- 当日累计建立过的连接数
    ts TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_conn_sample_ts
    ON t_conn_sample(ts);
"""

_ready = False
_ready_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(MEMORY_STORE_PATH_SQLITE, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_table() -> None:
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        conn = _connect()
        try:
            conn.executescript(_CREATE_SQL)
            conn.commit()
        finally:
            conn.close()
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
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO t_conn_sample (connections, users, opened_total)
                VALUES (?, ?, ?)
                """,
                (int(connections), int(users), int(opened_total)),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # 埋点失败绝不能影响服务
        logger.debug("[conn] 采样写入失败（已忽略）: %s", exc)
        return False


def latest_opened_total_today() -> int:
    """当天最后一条采样的累计连接数；没有采样（首次部署）时返回 0。"""
    try:
        ensure_table()
        conn = _connect()
        try:
            row = conn.execute(
                """
                SELECT opened_total FROM t_conn_sample
                WHERE date(ts) = date('now','localtime')
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        finally:
            conn.close()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception as exc:
        logger.warning("[conn] 读取今日累计失败（按 0 处理）: %s", exc)
        return 0


if __name__ == "__main__":
    ensure_table()
    print(f"t_conn_sample ready -> {MEMORY_STORE_PATH_SQLITE}")

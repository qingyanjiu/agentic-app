"""`t_chat_event`：一轮对话一行，记录首字/总时长与会话维度。

和 `t_token_usage` 的分工：
- Token 表按「一次模型调用」记，一轮提问可能多行；
- 事件表按「一次用户提问」记，一轮只有一行，所以能直接算：
  - 今日会话数 / 新增会话数（含 L0 规则直出、不调模型的轮次）；
  - 平均首字时长、平均总时长、P50/P95、成功率。

数据来源是 WebSocket 入口的 `TurnTimedWebSocket`（`utils/turn_timer.py`），
不依赖 `t_chat_session`，因此 loop 链路不回写会话历史也照样能统计。

写库失败静默，埋点不能影响对话。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from typing import Any

from memory.token_usage_store import current_turn
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS t_chat_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT,                  -- 一轮提问的 UUID
    session_id TEXT,
    user_id TEXT,
    level TEXT,                       -- L0 / L1 / L2；旧链路为空
    domain TEXT,                      -- 专题，当前未填
    query_type TEXT,                  -- 小模块，当前未填
    first_token_ms INTEGER,           -- 第一个 answer 事件耗时；无 answer 的行为空
    total_ms INTEGER,                 -- 收到 payload 到 status=done
    status TEXT,                      -- ok / error
    ts TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_chat_event_ts
    ON t_chat_event(ts);
CREATE INDEX IF NOT EXISTS idx_chat_event_request
    ON t_chat_event(request_id);
CREATE INDEX IF NOT EXISTS idx_chat_event_session
    ON t_chat_event(session_id);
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
        logger.info("[event] 表 t_chat_event 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


def record_chat_event(
    *,
    request_id: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    level: str | None = None,
    domain: str | None = None,
    query_type: str | None = None,
    first_token_ms: int | None = None,
    total_ms: int | None = None,
    status: str = "ok",
) -> bool:
    """写一轮对话事件。显式参数优先，缺省回退到当前 contextvar。"""
    turn = current_turn()
    request_id = request_id or turn.get("request_id")
    session_id = session_id or turn.get("session_id")
    user_id = user_id or turn.get("user_id")

    try:
        ensure_table()
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO t_chat_event
                    (request_id, session_id, user_id, level, domain, query_type,
                     first_token_ms, total_ms, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id or None,
                    session_id or None,
                    user_id or None,
                    level or None,
                    domain or None,
                    query_type or None,
                    int(first_token_ms) if first_token_ms is not None else None,
                    int(total_ms) if total_ms is not None else None,
                    status or "ok",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # 埋点失败绝不能影响对话
        logger.debug("[event] 写入失败（已忽略）: %s", exc)
        return False


if __name__ == "__main__":
    ensure_table()
    print(f"t_chat_event ready -> {MEMORY_STORE_PATH_SQLITE}")

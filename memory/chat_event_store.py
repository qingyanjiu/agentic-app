"""`t_chat_event`：一轮对话的耗时事件（首字时长 / 总时长 / 档位）。

一行一次提问，写失败静默：埋点不能影响对话。

落点由 `db/database.py` 决定：默认 SQLite 的 `memory_store.db`，
`MEMORY_DB_BACKEND=mysql` 时是连接串指向的库。表结构见 `db/models.py`
的 `ChatEvent`（两方言共用一份模型）。
"""
from __future__ import annotations

import logging
import threading

from db import database
from db.models import ChatEvent
from memory.token_usage_store import current_turn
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
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            session.add(
                ChatEvent(
                    request_id=request_id or None,
                    session_id=session_id or None,
                    user_id=user_id or None,
                    level=level or None,
                    domain=domain or None,
                    query_type=query_type or None,
                    first_token_ms=int(first_token_ms) if first_token_ms is not None else None,
                    total_ms=int(total_ms) if total_ms is not None else None,
                    status=status or "ok",
                )
            )
        return True
    except Exception as exc:  # 埋点失败绝不能影响对话
        logger.debug("[event] 写入失败（已忽略）: %s", exc)
        return False


if __name__ == "__main__":
    ensure_table()
    print(f"t_chat_event ready -> {MEMORY_STORE_PATH_SQLITE}")

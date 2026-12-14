"""`t_token_usage`：每次模型调用一行的 token 用量。

## 为什么单独一张表

一条 `t_chat_event` 对应一轮提问，而一轮里可能调好几次模型（意图识别、L2 的
每次工具循环、知识库回答）。成本核算要按调用粒度算，所以 token 单独落表，
靠 `request_id` 与轮次关联。

## 本轮上下文

`set_turn()` 把 user / session / request_id / source 放进 contextvar，
同一轮里所有 `record_usage()` 自动带上，调用方不用层层传参。
`asyncio.create_task` 会复制当前上下文，所以 loop 启动的子任务也能读到。

## 落点

由 `db/database.py` 决定：默认 SQLite 的 `memory_store.db`，
`MEMORY_DB_BACKEND=mysql` 时是连接串指向的库。表结构见 `db/models.py`
的 `TokenUsage`（两方言共用一份模型）。

写库失败只打 debug：埋点不能影响对话。
"""
from __future__ import annotations

import contextvars
import logging
import threading

from db import database
from db.models import TokenUsage
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

# 当前这一轮的 user/session/request_id。写库时自动带上，调用方不用层层传参。
_turn: contextvars.ContextVar[dict] = contextvars.ContextVar("token_turn", default={})

_ready = False
_ready_lock = threading.Lock()


def set_turn(
    *,
    request_id: str | None = None,
    user_id: str | None = None,
    session_id: str | None = None,
    source: str | None = None,
) -> None:
    """标记当前这一轮提问的身份，后续同上下文里的 record_usage 会自动带上。

    参数是「覆盖」语义：只传 `source` 时保留已有的 request_id/user_id/session_id，
    方便同一轮里从 `/chat`（graph）切到知识库（kb）时只改来源。

    WebSocket 入口每收到一条 query 调一次即可；loop 用 asyncio.create_task
    启动时会复制当前上下文，所以不需要再显式传参。
    """
    current = dict(_turn.get() or {})
    for key, value in (
        ("request_id", request_id),
        ("user_id", user_id),
        ("session_id", session_id),
        ("source", source),
    ):
        if value is not None:
            current[key] = value
    _turn.set(current)


def current_turn() -> dict:
    """读当前上下文（调试用）。"""
    return dict(_turn.get() or {})


def current_source(default: str = "") -> str:
    """当前轮次的来源（loop / graph / kb / gen_doc / asr），没设置时返回默认值。"""
    return str((_turn.get() or {}).get("source") or default)


def ensure_table() -> None:
    """建表（幂等）。首次写入时也会自动调用。"""
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        database.init_schema(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE)
        _ready = True
        logger.info("[token] 表 t_token_usage 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


def record_usage(
    *,
    model: str,
    prompt_tokens: int | None = 0,
    completion_tokens: int | None = 0,
    total_tokens: int | None = None,
    source: str = "",
    estimated: bool = False,
) -> bool:
    """记录一次模型调用。返回是否写入成功（失败只打 debug 日志，不抛出）。

    `source` 显式传入优先；没传时用本轮 `set_turn(source=...)` 设置的值。
    """
    turn = _turn.get() or {}
    source = source or str(turn.get("source") or "")
    prompt = int(prompt_tokens or 0)
    completion = int(completion_tokens or 0)
    total = int(total_tokens) if total_tokens is not None else prompt + completion

    try:
        ensure_table()
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            session.add(
                TokenUsage(
                    request_id=turn.get("request_id") or None,
                    session_id=turn.get("session_id") or None,
                    user_id=turn.get("user_id") or None,
                    model=model or "",
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=total,
                    source=source or "",
                    estimated=1 if estimated else 0,
                )
            )
        return True
    except Exception as exc:  # 埋点失败绝不能影响主流程
        logger.debug("[token] 写入失败（已忽略）: %s", exc)
        return False


if __name__ == "__main__":
    # 手工验证用：python -m memory.token_usage_store
    ensure_table()
    print(f"t_token_usage ready -> {MEMORY_STORE_PATH_SQLITE}")

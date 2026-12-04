"""LLM Token 用量落库。

为什么不复用 `MemoryPersistorSqlite`：
- 会话持久化的后端由 `global_config.json` 的 `memory_persistor.type` 决定，
  本地默认是 `json`，这时 `MemoryPersistorSqlite.init_db()` 根本不会执行；
- Token 埋点必须与"当前选了哪个会话后端"无关，所以这里自己建表。

表与 `t_chat_session` / `t_chat_content` 在同一个 SQLite 文件
（`utils.static.MEMORY_STORE_PATH_SQLITE`）里，统计时可以直接按 session_id 关联。

写库原则：
- 埋点是旁路，任何异常都吞掉，不能让对话请求失败；
- 一次模型调用写一行（loop 一轮可能调用多次模型）；
- 每次写入用短连接 + WAL，避免多线程/多任务共用连接。

注意：本模块是同步 sqlite3 调用，单次写入耗时约 1ms，直接在 async 代码里
调用可以接受；流量上来后再考虑 asyncio.to_thread 或队列批量写。
"""
from __future__ import annotations

import contextvars
import logging
import sqlite3
import threading

from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

# 与 memory_persistor_sqlite.py / docs/运营后台大屏开发计划.md 的表结构保持一致
_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS t_token_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT,                  -- 一次用户提问的 UUID，同一轮多次模型调用共用
    session_id TEXT,                  -- 会话 ID
    user_id TEXT,                     -- 用户 ID
    model TEXT,                       -- 实际调用的模型名
    prompt_tokens INTEGER,            -- 输入 token
    completion_tokens INTEGER,        -- 输出 token
    total_tokens INTEGER,             -- 合计
    source TEXT,                      -- loop / graph / gen_doc / asr / ollama
    estimated INTEGER DEFAULT 0,      -- 1 = 本地估算，不是服务端返回
    ts TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_token_ts
    ON t_token_usage(ts);
CREATE INDEX IF NOT EXISTS idx_token_session
    ON t_token_usage(session_id);
CREATE INDEX IF NOT EXISTS idx_token_request
    ON t_token_usage(request_id);
"""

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


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(MEMORY_STORE_PATH_SQLITE, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    # WAL 是库级设置，重复执行无副作用；能显著降低读写并发时的 locked 概率
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_table() -> None:
    """建表（幂等）。首次写入时也会自动调用。"""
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
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO t_token_usage
                    (request_id, session_id, user_id, model, prompt_tokens,
                     completion_tokens, total_tokens, source, estimated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn.get("request_id") or None,
                    turn.get("session_id") or None,
                    turn.get("user_id") or None,
                    model or "",
                    prompt,
                    completion,
                    total,
                    source or "",
                    1 if estimated else 0,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # 埋点失败绝不能影响主流程
        logger.debug("[token] 写入失败（已忽略）: %s", exc)
        return False


if __name__ == "__main__":
    # 手工验证用：python -m memory.token_usage_store
    ensure_table()
    print(f"t_token_usage ready -> {MEMORY_STORE_PATH_SQLITE}")

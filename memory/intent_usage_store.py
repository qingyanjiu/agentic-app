"""业务意图调用落库：`t_intent_call`。

和另外两张埋点表的分工：

- `t_token_usage`：一次模型调用一行（token 成本）；
- `t_chat_event`：一轮用户提问一行（会话数 / 首字时长 / 总时长）；
- `t_intent_call`：**执行一次工具调用一行**。

为什么意图要单独一张表、而不是只往 `t_chat_event` 加两列：
L2 是模型自主选工具，一轮里可能查好几个域、同一个域还可能重试多次。
「每个意图被调用了几次」的计数粒度是工具调用，不是提问轮次——
往轮次表里塞一个 domain 只能记一个，L2 的分布会失真。

写入点：
- `agent/loop/pipeline.py`：L0 场景 handoff、L1 直连（通过 `ToolSpec.describe_intent()` 取 domain/query_type）；
- `agent/loop/agent.py`：L2 loop 的每次工具调用（同上）；
- `agent/smart_bot_bridge.py`：smart-bot 的 MCP 工具调用（按 `mcp__server__tool` 映射 domain/query_type，`level=smart-bot`）。

写库原则与 `token_usage_store.py` 一致：
- 旁路埋点，任何异常都吞掉，不能让对话失败；
- **只有 WebSocket 入口用 `set_turn()` 标过 `request_id` 的轮次才写**，
  CLI / 单测没有这个上下文，不往业务库里写脏数据。

落点由 `db/database.py` 决定（SQLite 默认 / MySQL 可选），表结构见
`db/models.py` 的 `IntentCall`。
"""
from __future__ import annotations

import logging
import threading

from db import database
from db.models import IntentCall
from memory.token_usage_store import current_turn
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_ready = False
_ready_lock = threading.Lock()


def ensure_table() -> None:
    """建表（幂等）。首次写入时自动调用。"""
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        database.init_schema(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE)
        _ready = True
        logger.info("[intent] 表 t_intent_call 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


def record_intent_call(
    *,
    level: str = "",
    domain: str = "",
    query_type: str = "",
    tool: str = "",
    total_ms: int | None = None,
    status: str = "ok",
    request_id: str | None = None,
) -> bool:
    """记录一次意图调用。返回是否写入成功；失败只打 debug 日志，不抛出。"""
    turn = current_turn()
    request_id = request_id or turn.get("request_id")
    if not request_id:
        # 没有轮次上下文：CLI 调试 / 单测 / 后台脚本，不写业务库。
        return False

    try:
        ensure_table()
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            session.add(
                IntentCall(
                    request_id=request_id,
                    session_id=turn.get("session_id") or None,
                    user_id=turn.get("user_id") or None,
                    level=level or None,
                    domain=domain or None,
                    query_type=query_type or None,
                    tool=tool or None,
                    total_ms=int(total_ms) if total_ms is not None else None,
                    status=status or "ok",
                )
            )
        return True
    except Exception as exc:  # 埋点失败绝不能影响主流程
        logger.debug("[intent] 写入失败（已忽略）: %s", exc)
        return False


if __name__ == "__main__":
    ensure_table()
    print(f"t_intent_call ready -> {MEMORY_STORE_PATH_SQLITE}")

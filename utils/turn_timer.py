"""WebSocket 计时代理：统计一轮对话的首字时长与总时长。

为什么不逐个改业务链路：
- `/chat` 有 loop、旧图谱、知识库、场景等多条分支，`/gen_doc` 又有自己的事件；
- 它们最终都通过 `websocket.send_text()` 发送 JSON 事件；
- 在连接入口包一层代理，识别 `type=answer` 和 `status=done`，就能全覆盖，
  业务代码和 `ws_bridge` / 各业务图都不用动。

口径：
- `first_token_ms`：从收到本条 payload 到第一个 `answer` 事件发出的时间；
- `total_ms`：从收到 payload 到 `status=done` 的时间；
- `status`：出现 error 事件时记 `error`，其余 `ok`。
- 报告生成没有 `answer` 事件，`first_token_ms` 为空，只记 total。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from memory.chat_event_store import record_chat_event
from memory.token_usage_store import current_turn

logger = logging.getLogger(__name__)


class TurnTimedWebSocket:
    """透明代理 Starlette WebSocket，只额外做一轮对话的计时。"""

    def __init__(self, websocket: Any) -> None:
        self._ws = websocket
        self._turn: dict[str, Any] | None = None

    def __getattr__(self, name: str) -> Any:
        # 其余属性/方法（receive_text / close / headers / client ...）原样透传
        return getattr(self._ws, name)

    def begin_turn(self) -> None:
        """每条用户消息处理前调用一次；身份取自 set_turn() 写入的 contextvar。"""
        turn = current_turn()
        self._turn = {
            "request_id": turn.get("request_id"),
            "session_id": turn.get("session_id"),
            "user_id": turn.get("user_id"),
            "start": time.monotonic(),
            "first_token_ms": None,
            "level": None,
            "domain": None,
            "query_type": None,
            "status": "ok",
            "finalized": False,
        }

    def abort_turn(self) -> None:
        """连接断开 / 任务被取消时补记一次，避免中断的轮次完全丢失。"""
        turn = self._turn
        if not turn or turn["finalized"]:
            return
        turn["status"] = "aborted"
        self._finish()

    async def send_text(self, data: str) -> None:
        self._inspect(data)
        await self._ws.send_text(data)

    def _inspect(self, data: str) -> None:
        turn = self._turn
        if not turn or turn["finalized"]:
            return
        try:
            payload = json.loads(data)
        except (TypeError, ValueError):
            return
        if not isinstance(payload, dict):
            return

        body = payload.get("data")
        body = body if isinstance(body, dict) else {}
        kind = body.get("type") or payload.get("type")

        if kind == "answer" and turn["first_token_ms"] is None:
            turn["first_token_ms"] = int((time.monotonic() - turn["start"]) * 1000)

        if kind == "error" or payload.get("error"):
            turn["status"] = "error"
            self._finish()
            return

        if payload.get("status") == "done":
            if payload.get("level"):
                turn["level"] = str(payload.get("level"))
            # 单意图轮次（L1 / L0）才有这两个字段；L2 多步查询没有单一域。
            if payload.get("domain"):
                turn["domain"] = str(payload.get("domain"))
            if payload.get("query_type"):
                turn["query_type"] = str(payload.get("query_type"))
            self._finish()

    def _finish(self) -> None:
        turn = self._turn
        if not turn or turn["finalized"]:
            return
        turn["finalized"] = True
        total_ms = int((time.monotonic() - turn["start"]) * 1000)
        record_chat_event(
            request_id=turn["request_id"],
            session_id=turn["session_id"],
            user_id=turn["user_id"],
            level=turn["level"],
            domain=turn["domain"],
            query_type=turn["query_type"],
            first_token_ms=turn["first_token_ms"],
            total_ms=total_ms,
            status=turn["status"],
        )

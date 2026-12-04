"""工具执行器。

L0/L1 直连和 L2 loop 共用同一个执行入口，区别只在"谁决定调哪个工具"。

escalate 语义：
- 参数不足 → 不 escalate，走追问；
- 工具不存在 / 后端不可用 / 超时 → escalate，交给 loop 换工具重试。

钩子与 loop 保持同一套语义：before_tool 返回非 None 即阻断，
after_tool 可以改写结果（脱敏、追加口径提示）。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from .env import env_positive_float
from .registry import ToolRegistry
from .types import ToolOutcome, ToolTimeoutError
from .validate import validate_args

logger = logging.getLogger(__name__)

# 与 LoopAgent 的外层超时保持一致：略大于 MCP 单次调用超时（15s）。
DEFAULT_TOOL_TIMEOUT = 17.0

BeforeTool = Callable[[str, dict], Awaitable[ToolOutcome | None]]
AfterTool = Callable[[str, dict, ToolOutcome], Awaitable[ToolOutcome]]


class Executor:
    def __init__(
        self,
        registry: ToolRegistry,
        timeout: float | None = None,
        before_tool: BeforeTool | None = None,
        after_tool: AfterTool | None = None,
    ) -> None:
        self.registry = registry
        # 显式传入优先；没传时由下面的 property 每次现读配置
        self._timeout_override = timeout
        self.before_tool = before_tool
        self.after_tool = after_tool

    @property
    def timeout(self) -> float:
        """单轮工具调用的超时。

        `Executor` 跟着 `ChatPipeline` 一起被缓存（见 `ws_bridge.get_pipeline`），
        所以不能在 `__init__` 里把值存死，否则配置中心改了不生效。
        """
        if self._timeout_override is not None:
            return self._timeout_override
        return env_positive_float("LOOP_TOOL_TIMEOUT", DEFAULT_TOOL_TIMEOUT)

    async def execute(self, tool: str, args: dict | None = None) -> ToolOutcome:
        spec = self.registry.get(tool)
        if spec is None:
            available = ", ".join(self.registry.tool_names())
            return ToolOutcome(
                text=f"工具不存在：{tool}。可用工具：{available}",
                is_error=True,
                escalate=True,
            )

        payload = args or {}
        errors = validate_args(spec.parameters, payload)
        if errors:
            # 参数问题不升级：让模型/调用方补齐后重试
            return ToolOutcome(
                text="参数校验失败：" + "；".join(errors) + "。",
                is_error=True,
            )

        if self.before_tool is not None:
            try:
                blocked = await self.before_tool(tool, payload)
            except Exception as exc:
                logger.exception("[executor] before_tool 钩子异常")
                return ToolOutcome(text=f"工具前置检查失败：{exc}", is_error=True)
            if blocked is not None:
                return blocked

        try:
            outcome = await asyncio.wait_for(spec.execute(payload), timeout=self.timeout)
        except asyncio.CancelledError:
            # 与 agent._execute 同理：mcp SDK 的 anyio cancel scope 在连接超时时
            # 抛 CancelledError 而不是 TimeoutError，不接住会穿透到 uvicorn、
            # 把整个 WebSocket 打断。这里不 escalate：服务不可用时转 L2 只会再等一次超时。
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            logger.warning(f"[executor] 工具 {tool} 被中断（MCP 连接超时或不可用）")
            return ToolOutcome(
                text=f"工具 {tool} 执行被中断：MCP 服务连接超时或不可用。",
                is_error=True,
            )
        except asyncio.TimeoutError:
            logger.warning(f"[executor] 工具 {tool} 超时（>{self.timeout}s）")
            return ToolOutcome(
                text=(
                    f"工具 {tool} 执行超时（超过 {self.timeout:.0f} 秒）。"
                    "接口超时，请稍后再试。"
                ),
                is_error=True,
                timed_out=True,
            )
        except ToolTimeoutError as exc:
            # 超时后不 escalate：转 L2 只会把同一个慢接口再调一次。
            logger.warning(f"[executor] 工具 {tool} 调用超时：{exc}")
            return ToolOutcome(
                text=f"{exc}。接口超时，请稍后再试。",
                is_error=True,
                timed_out=True,
            )
        except Exception as exc:
            logger.exception(f"[executor] 工具 {tool} 执行异常")
            return ToolOutcome(
                text=f"工具执行失败：{exc}",
                is_error=True,
                escalate=True,
            )

        if self.after_tool is not None:
            try:
                outcome = await self.after_tool(tool, payload, outcome)
            except Exception:
                logger.exception("[executor] after_tool 钩子异常，保留原始结果")
        return outcome

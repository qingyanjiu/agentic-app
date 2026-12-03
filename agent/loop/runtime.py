"""MCP 工具封装（官方 mcp SDK，不再依赖 langchain_mcp_adapters）。

为什么要换掉 langchain_mcp_adapters：
- 新链路已经不用 LangGraph 编排，没必要为了一个工具适配层继续拖着 langchain-core；
- 官方 mcp SDK 只依赖 httpx + anyio，体积和升级面都小得多；
- 逐请求 header、session 复用、重连这些能力在 SDK 里是原生的，不用绕。

设计：
- 每个 server 一个长连接（AsyncExitStack 持有），首次使用时懒建立；
- 同一 server 并发建连用 asyncio.Lock 保护，避免重复握手；
- 调用失败（连接失效）时丢弃缓存、重连一次；超时不重试，直接把错误交回上层；
  业务错误（isError）不重试；
- close() 供进程退出 / 测试使用。
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, suppress
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
import yaml

from .env import env_positive_float
from .types import ToolTimeoutError

logger = logging.getLogger(__name__)

DEFAULT_MCP_CONFIG = "mcp_client/mcp_server_config.yaml"

# 单次 MCP 工具调用超时。原则：**宁可 15 秒后判超时，也不让用户无限等**。
# 代价：客户端提前断开后，sidecar 侧那次调用写结果会失败（日志里的
# "Broken pipe"），属于预期，不是 bug；平台接口本身仍会跑完。
# 超时后不再重连重试，直接把错误交回 agent 结束本轮。
# 需要临时放宽时用 MCP_CALL_TIMEOUT 覆盖，但别超过外层的 LOOP_TOOL_TIMEOUT。
DEFAULT_CALL_TIMEOUT = 15.0
DEFAULT_CONNECT_TIMEOUT = 10.0



def load_servers(yaml_path: str) -> dict:
    """读 mcp_server_config.yaml 的 mcp_servers 段（url 已按 mcp_base_url 补全）。

    不复用 mcp_client.mcp_loader：后者顶部 import 了 langchain_mcp_adapters，
    会把 langchain 一起拉进来。mcp_client.mcp_config 只依赖标准库 + pyyaml。
    """
    from mcp_client.mcp_config import load_servers as _load_with_base

    return _load_with_base(yaml_path)


def extract_text(result: Any) -> str:
    """把 MCP 返回结构转成文本。

    兼容四种形态：
    - 官方 SDK 的 CallToolResult（.content 是 content block 列表）
    - {"content": [...]} 字典包装
    - [{type:"text", text:"..."}] / [TextContent(...)] 列表
    - 普通字符串
    """
    if isinstance(result, str):
        return result

    content = getattr(result, "content", None)
    if content is None and isinstance(result, dict):
        content = result.get("content")
    if content is None and isinstance(result, list):
        # 直接传 content block 列表的情况
        content = result

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            text = getattr(block, "text", None)
            if text is None and isinstance(block, dict):
                text = block.get("text")
            if text:
                parts.append(str(text))
        if parts:
            return "\n".join(parts)
        return str(result)

    if content is not None and not isinstance(content, list):
        return str(content)

    return str(result)


class McpToolbox:
    """按 server 懒建立并复用 MCP 会话。"""

    def __init__(
        self,
        yaml_path: str = DEFAULT_MCP_CONFIG,
        timeout: float | None = None,
        connect_timeout: float | None = None,
    ) -> None:
        self.yaml_path = yaml_path
        # 显式传入的值优先；没传时由下面两个 property 每次现读配置，
        # 这样在配置中心改完超时不用重启就生效。
        self._timeout_override = timeout
        self._connect_timeout_override = connect_timeout

        self._sessions: dict[str, ClientSession] = {}
        self._stacks: dict[str, AsyncExitStack] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def timeout(self) -> float:
        """单次 MCP 调用的超时。

        用 property 而不是在 `__init__` 里算好：这个对象是长生命周期的，
        存成普通属性后配置中心改完就对它无效了。
        """
        if self._timeout_override is not None:
            return self._timeout_override
        return env_positive_float("MCP_CALL_TIMEOUT", DEFAULT_CALL_TIMEOUT)

    @property
    def connect_timeout(self) -> float:
        """建立 MCP 会话的超时，同上。"""
        if self._connect_timeout_override is not None:
            return self._connect_timeout_override
        return env_positive_float("MCP_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)

    # ------------------------------------------------------------------ #
    # 连接管理
    # ------------------------------------------------------------------ #
    def _server_config(self, server: str) -> dict:
        conf = load_servers(self.yaml_path).get(server)
        if not isinstance(conf, dict):
            raise RuntimeError(f"MCP 配置中不存在 server [{server}]：{self.yaml_path}")
        if conf.get("direct_client"):
            raise RuntimeError(f"MCP server [{server}] 由专属直连客户端接管，不走 McpToolbox")
        if not conf.get("url"):
            raise RuntimeError(f"MCP server [{server}] 缺少 url 配置")
        return conf

    async def _connect(self, server: str) -> ClientSession:
        conf = self._server_config(server)
        url = conf["url"]
        headers = conf.get("headers")

        stack = AsyncExitStack()
        try:
            read, write, _ = await stack.enter_async_context(
                streamablehttp_client(
                    url,
                    headers=headers,
                    timeout=self.connect_timeout,
                )
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await asyncio.wait_for(session.initialize(), self.connect_timeout)
        except BaseException:
            # 连接失败或被取消（外层 wait_for 超时会抛 CancelledError，
            # 它继承 BaseException，用 except Exception 接不住）。
            # 早期这里就是漏了这点，导致 MCP 不可达时异常穿透到
            # FastAPI startup，整个服务起不来。
            with suppress(BaseException):
                await stack.aclose()
            raise

        self._stacks[server] = stack
        self._sessions[server] = session
        logger.info(f"[mcp] server [{server}] 已连接：{url}")
        return session

    async def _session_for(self, server: str) -> ClientSession:
        cached = self._sessions.get(server)
        if cached is not None:
            return cached

        lock = self._locks.setdefault(server, asyncio.Lock())
        async with lock:
            # 双检：等锁期间可能已被别的协程连上
            cached = self._sessions.get(server)
            if cached is not None:
                return cached
            return await self._connect(server)

    async def _drop(self, server: str) -> None:
        session = self._sessions.pop(server, None)
        stack = self._stacks.pop(server, None)
        if session is not None:
            logger.info(f"[mcp] server [{server}] 连接已释放")
        if stack is not None:
            try:
                await stack.aclose()
            except BaseException:  # noqa: BLE001
                # mcp SDK 关会话时可能抛 BaseExceptionGroup / CancelledError
                # （anyio TaskGroup 的清理时序），清理路径上不该把它抛给调用方
                logger.debug(f"[mcp] 关闭 [{server}] 连接时忽略异常", exc_info=True)

    async def close(self) -> None:
        for server in list(self._sessions):
            await self._drop(server)

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    async def tools_for(self, server: str) -> dict[str, str]:
        """返回 {工具名: 描述}，用于诊断和按需暴露。"""
        session = await self._session_for(server)
        result = await asyncio.wait_for(session.list_tools(), self.timeout)
        tools = getattr(result, "tools", None) or []
        mapping = {
            getattr(tool, "name", ""): getattr(tool, "description", "") or ""
            for tool in tools
            if getattr(tool, "name", "")
        }
        logger.info(f"[mcp] server [{server}] 可用工具 {len(mapping)} 个")
        return mapping

    async def tool_schemas(self, server: str) -> list:
        """返回 MCP 原始 tool 对象（含 inputSchema），供动态发现使用。

        tools_for() 只给 {名字: 描述}，够诊断但不够生成工具声明；
        这里保留 SDK 的原始对象，调用方自己取 name/description/inputSchema。
        """
        session = await self._session_for(server)
        result = await asyncio.wait_for(session.list_tools(), self.timeout)
        return list(getattr(result, "tools", None) or [])

    async def call(self, server: str, tool_name: str, args: dict | None = None) -> str:
        """调用一个 MCP 工具并返回文本。

        - 连接失效（网络/会话过期）：丢弃连接、重连一次再试；
        - 业务错误（CallToolResult.isError）：不重试，抛 RuntimeError 交给上层转 is_error。
        """
        payload = args or {}
        session = await self._session_for(server)

        try:
            result = await asyncio.wait_for(
                session.call_tool(tool_name, payload), self.timeout
            )
        except asyncio.TimeoutError:
            # 超时说明服务端很可能还在执行：立即重连重试只会把同一个慢调用
            # 再发一遍，用户还要多等一个超时周期。丢掉连接，交给上层报超时。
            logger.warning(
                f"[mcp] {server}/{tool_name} 调用超时（>{self.timeout:.0f}s），不再重试"
            )
            await self._drop(server)
            raise ToolTimeoutError(
                f"MCP 工具 {tool_name} 调用超时（超过 {self.timeout:.0f} 秒）"
            ) from None
        except Exception as exc:
            logger.warning(f"[mcp] {server}/{tool_name} 调用失败，尝试重连：{exc}")
            await self._drop(server)
            session = await self._session_for(server)
            result = await asyncio.wait_for(
                session.call_tool(tool_name, payload), self.timeout
            )

        text = extract_text(result)
        if getattr(result, "isError", False):
            raise RuntimeError(text or f"MCP 工具 {tool_name} 返回错误")
        return text

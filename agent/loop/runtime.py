"""MCP 工具封装（官方 mcp SDK，不再依赖 langchain_mcp_adapters）。

为什么要换掉 langchain_mcp_adapters：
- 新链路已经不用 LangGraph 编排，没必要为了一个工具适配层继续拖着 langchain-core；
- 官方 mcp SDK 只依赖 httpx + anyio，体积和升级面都小得多；
- 逐请求 header、session 复用、重连这些能力在 SDK 里是原生的，不用绕。

设计：
- 每个 (server, 用户令牌) 一个长连接（AsyncExitStack 持有），首次使用时懒建立；
- 同一 (server, 用户令牌) 并发建连用 asyncio.Lock 保护，避免重复握手；
- 调用失败（连接失效）时丢弃缓存、重连一次；超时不重试，直接把错误交回上层；业务错误（isError）不重试；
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

from utils.user_token import USER_TOKEN_HEADER, get_user_token
from mcp_client.mcp_config import is_sidecar_url

logger = logging.getLogger(__name__)

DEFAULT_MCP_CONFIG: str | None = None

# 单次 MCP 工具调用超时。原则：宁可 15 秒后判超时，也不让用户无限等——
# 平台慢接口是服务端的事，不该由用户的时间来承担。
# 可用 MCP_CALL_TIMEOUT 覆盖，但别超过外层 LOOP_TOOL_TIMEOUT（默认 17s）。
# 超时后不再重连重试：服务端很可能还在执行，重试只是把同一个慢调用再发一遍。
DEFAULT_CALL_TIMEOUT = 15.0
DEFAULT_CONNECT_TIMEOUT = 10.0

def load_servers(yaml_path: str | None = None) -> dict:
    """读 MCP 配置（默认由 `MCP_SERVERS_FILE` 或 `config/mcp_servers.yaml` 指定）的 mcp_servers 段。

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
        yaml_path: str | None = DEFAULT_MCP_CONFIG,
        timeout: float | None = None,
        connect_timeout: float | None = None,
    ) -> None:
        self.yaml_path = yaml_path
        self._timeout = timeout
        self._connect_timeout = connect_timeout
        # (server, user_token) → 会话；frontend 模式不同用户令牌不能共用连接
        self._sessions: dict[tuple[str, str], ClientSession] = {}
        self._stacks: dict[tuple[str, str], AsyncExitStack] = {}
        # (server, tool) → Java 侧 inputSchema 的入参名；探测失败不写缓存
        self._param_names: dict[tuple[str, str], set[str]] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    @property
    def timeout(self) -> float:
        """当前 MCP 调用超时（秒）：显式传入优先，否则每次读 MCP_CALL_TIMEOUT。"""
        if self._timeout is not None:
            return self._timeout
        return env_positive_float("MCP_CALL_TIMEOUT", DEFAULT_CALL_TIMEOUT)

    @property
    def connect_timeout(self) -> float:
        """当前 MCP 连接超时（秒）：显式传入优先，否则每次读 MCP_CONNECT_TIMEOUT。"""
        if self._connect_timeout is not None:
            return self._connect_timeout
        return env_positive_float("MCP_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)

    # ------------------------------------------------------------------ #
    # 连接管理
    # ------------------------------------------------------------------ #
    def _server_config(self, server: str) -> dict:
        conf = load_servers(self.yaml_path).get(server)
        if not isinstance(conf, dict):
            where = self.yaml_path or "MCP_SERVERS_FILE/config/mcp_servers.yaml"
            raise RuntimeError(f"MCP 配置中不存在 server [{server}]：{where}")
        if conf.get("direct_client"):
            raise RuntimeError(f"MCP server [{server}] 由专属直连客户端接管，不走 McpToolbox")
        if not conf.get("url"):
            raise RuntimeError(f"MCP server [{server}] 缺少 url 配置")
        return conf

    async def _connect(self, server: str, token: str) -> ClientSession:
        conf = self._server_config(server)
        url = conf["url"]
        headers = {
            str(key): str(value)
            for key, value in (conf.get("headers") or {}).items()
        }
        # frontend 模式：每个 MCP 请求带当前用户 token；日志不打印 header 值
        if token and is_sidecar_url(url, self.yaml_path):
            headers[USER_TOKEN_HEADER] = token
        key = (server, token)

        stack = AsyncExitStack()
        try:
            read, write, _ = await stack.enter_async_context(
                streamablehttp_client(
                    url,
                    headers=headers or None,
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

        self._stacks[key] = stack
        self._sessions[key] = session
        logger.info(f"[mcp] server [{server}] 已连接：{url}")
        return session

    async def _session_for(self, server: str) -> ClientSession:
        token = get_user_token()
        key = (server, token)
        cached = self._sessions.get(key)
        if cached is not None:
            return cached

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # 双检：等锁期间可能已被别的协程连上
            cached = self._sessions.get(key)
            if cached is not None:
                return cached
            return await self._connect(server, token)

    async def _drop_key(self, key: tuple[str, str]) -> None:
        server = key[0]
        session = self._sessions.pop(key, None)
        stack = self._stacks.pop(key, None)
        if session is not None:
            logger.info(f"[mcp] server [{server}] 连接已释放")
        if stack is not None:
            try:
                await stack.aclose()
            except BaseException:  # noqa: BLE001
                # mcp SDK 关会话时可能抛 BaseExceptionGroup / CancelledError
                # （anyio TaskGroup 的清理时序），清理路径上不该把它抛给调用方
                logger.debug(f"[mcp] 关闭 [{server}] 连接时忽略异常", exc_info=True)

    async def _drop(self, server: str) -> None:
        await self._drop_key((server, get_user_token()))

    async def close(self) -> None:
        for key in list(self._sessions):
            await self._drop_key(key)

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


    async def java_param_names(self, server: str, tool_name: str) -> set[str] | None:
        """Java 侧这个工具声明的入参名（`inputSchema.properties`）。

        取不到（MCP 不可达 / 工具不在列表里）返回 None，调用方据此跳过校验 ——
        参数探测失败不能把正常调用拦掉。
        """
        key = (server, tool_name)
        cached = self._param_names.get(key)
        if cached is not None:
            return cached
        try:
            tools = await self.tool_schemas(server)
        except Exception as exc:
            logger.debug(f"[mcp] 取 {server}/{tool_name} 参数表失败，跳过参数校验：{exc}")
            return None
        for tool in tools:
            if getattr(tool, "name", "") == tool_name:
                props = (getattr(tool, "inputSchema", None) or {}).get("properties") or {}
                names = set(props.keys())
                self._param_names[key] = names
                return names
        return None

    async def _warn_unknown_params(
        self, server: str, tool_name: str, payload: dict
    ) -> None:
        """本地拼的参数名和 Java 声明不一致时告警（只告警，不改下发内容）。

        Java 会静默忽略不认识的参数、退回默认口径，返回一个看起来合理但范围错了的
        结果 —— 启动不报错、调用也不报错。这条日志是唯一的线索。
        """
        if not payload:
            return
        names = await self.java_param_names(server, tool_name)
        if not names:
            return
        unknown = [key for key in payload if key not in names]
        if unknown:
            logger.warning(
                f"[mcp] {server}/{tool_name} 不接受参数 {unknown}"
                f"（Java 声明：{sorted(names)}），这些参数会被忽略"
            )

    async def call(self, server: str, tool_name: str, args: dict | None = None) -> str:
        """调用一个 MCP 工具并返回文本。

        - 连接失效（网络/会话过期）：丢弃连接、重连一次再试；
        - 业务错误（CallToolResult.isError）：不重试，抛 RuntimeError 交给上层转 is_error。
        """
        payload = args or {}
        await self._warn_unknown_params(server, tool_name, payload)
        key = (server, get_user_token())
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
            await self._drop_key(key)
            raise ToolTimeoutError(
                f"MCP 工具 {tool_name} 调用超时（超过 {self.timeout:.0f} 秒）"
            ) from None
        except Exception as exc:
            logger.warning(f"[mcp] {server}/{tool_name} 调用失败，尝试重连：{exc}")
            await self._drop_key(key)
            session = await self._session_for(server)
            result = await asyncio.wait_for(
                session.call_tool(tool_name, payload), self.timeout
            )

        text = extract_text(result)
        if getattr(result, "isError", False):
            raise RuntimeError(text or f"MCP 工具 {tool_name} 返回错误")
        return text

"""给 loop 链路的 `AsyncOpenAI` 套一层 Token 埋点。

为什么需要它：loop **不走 LangChain**，`LoopAgent` / `Composer` 直接调用
`client.chat.completions.create`（`agent.py:160/176/550`、`composer.py:87/105`）。
只在 LangChain 侧埋点会漏掉主流量，所以这里用一个窄代理统一拦截。

代理只覆盖 `chat.completions.create`，其余属性不代理——loop 里没有别的用法，
保持窄接口比伪装成完整 AsyncOpenAI 更安全。

usage 的取法：
- 非流式：`response.usage`；
- 流式：请求带 `stream_options={"include_usage": true}`，服务端在**最后一帧**
  返回 `chunk.usage`（此时 `choices=[]`）。调用方现有的
  `if not choices: continue` 会丢掉这一帧，所以必须在代理内部先读出来。
- 服务端不支持 `stream_options` 时（老版本 vLLM / 部分兼容实现），
  400/422 会去掉该参数重试一次；仍拿不到 usage 时用 Qwen tokenizer 本地估算，
  落库标 `estimated=1`。

开关：`TOKEN_USAGE_STREAM_OPTIONS=0` 可全局关闭流式 usage 注入。
"""
from __future__ import annotations

import logging
import os
from typing import Any

from memory.token_estimator import content_text, estimate_usage
from memory.token_usage_store import record_usage

logger = logging.getLogger(__name__)

_warned_unsupported = False


def _tool_args(tool_calls: Any) -> list[str]:
    """拼出工具调用参数文本（SDK 对象和 dict 都兼容）。"""
    parts: list[str] = []
    for call in tool_calls or []:
        function = getattr(call, "function", None)
        if function is None and isinstance(call, dict):
            function = call.get("function")
        if isinstance(function, dict):
            args = function.get("arguments")
        else:
            args = getattr(function, "arguments", None)
        if args:
            parts.append(str(args))
    return parts


def _message_text(message: Any) -> str:
    if message is None:
        return ""
    content = getattr(message, "content", None)
    if content is None and isinstance(message, dict):
        content = message.get("content")
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls is None and isinstance(message, dict):
        tool_calls = message.get("tool_calls")
    return "\n".join([content_text(content)] + _tool_args(tool_calls))


def _delta_text(delta: Any) -> str:
    if delta is None:
        return ""
    return "\n".join(
        [content_text(getattr(delta, "content", None))]
        + _tool_args(getattr(delta, "tool_calls", None))
    )


def _stream_options_enabled() -> bool:
    value = (os.getenv("TOKEN_USAGE_STREAM_OPTIONS") or "1").strip().lower()
    return value not in ("0", "false", "off", "no")


def _usage_field(usage: Any, name: str) -> Any:
    """兼容 SDK 对象和部分兼容服务返回的 dict。"""
    if usage is None:
        return None
    if isinstance(usage, dict):
        return usage.get(name)
    return getattr(usage, name, None)


class _CompletionsProxy:
    def __init__(self, inner: Any, source: str) -> None:
        self._inner = inner
        self._source = source

    async def create(self, **kwargs: Any) -> Any:
        stream = bool(kwargs.get("stream"))
        injected = False
        if stream and _stream_options_enabled():
            before = kwargs.get("stream_options")
            kwargs.setdefault("stream_options", {"include_usage": True})
            injected = kwargs.get("stream_options") is not before

        try:
            response = await self._inner.create(**kwargs)
        except Exception as exc:
            # 老版本服务可能因为 stream_options 报 400/422：去掉参数重试一次。
            # 只有错误信息确实指向 stream_options 才重试；模型名/参数错误
            # 也常报 400，不能借埋点把真实故障吞掉或重复请求。
            text = str(exc).lower()
            status = getattr(exc, "status_code", None)
            unsupported = (
                injected
                and status in (400, 422)
                and ("stream_options" in text or "include_usage" in text)
            )
            if not unsupported:
                raise
            global _warned_unsupported
            if not _warned_unsupported:
                logger.warning(
                    "[token] 服务端不支持 stream_options，改用非 usage 流式请求: %s",
                    exc,
                )
                _warned_unsupported = True
            kwargs.pop("stream_options", None)
            response = await self._inner.create(**kwargs)

        if stream:
            return self._wrap_stream(
                response, kwargs.get("model"), kwargs.get("messages")
            )

        usage = getattr(response, "usage", None)
        if usage is not None:
            self._record(usage, kwargs.get("model"))
        else:
            # 服务端没回 usage：用 Qwen tokenizer 估算，标 estimated=1
            choices = getattr(response, "choices", None) or []
            completion = _message_text(getattr(choices[0], "message", None)) if choices else ""
            self._estimate(kwargs.get("messages"), completion, kwargs.get("model"))
        return response

    async def _wrap_stream(self, stream: Any, model: str | None, messages: Any):
        usage = None
        parts: list[str] = []
        try:
            async for chunk in stream:
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    usage = chunk_usage
                choices = getattr(chunk, "choices", None) or []
                if choices:
                    parts.append(_delta_text(getattr(choices[0], "delta", None)))
                yield chunk
        finally:
            if usage is not None:
                self._record(usage, model)
            else:
                self._estimate(messages, "".join(parts), model)

    def _record(self, usage: Any, model: str | None) -> None:
        if usage is None:
            return
        record_usage(
            model=model or "",
            prompt_tokens=_usage_field(usage, "prompt_tokens"),
            completion_tokens=_usage_field(usage, "completion_tokens"),
            total_tokens=_usage_field(usage, "total_tokens"),
            source=self._source,
        )

    def _estimate(self, messages: Any, completion: Any, model: str | None) -> None:
        counts = estimate_usage(messages, completion, model or "")
        if counts is None:
            return
        prompt_tokens, completion_tokens = counts
        record_usage(
            model=model or "",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            source=self._source,
            estimated=True,
        )


class _ChatProxy:
    def __init__(self, inner: Any, source: str) -> None:
        self.completions = _CompletionsProxy(inner.completions, source)


class UsageTrackingClient:
    """轻量代理：只暴露 loop 实际用到的 `chat.completions.create`。"""

    def __init__(self, inner: Any, source: str = "loop") -> None:
        self._inner = inner
        self.chat = _ChatProxy(inner.chat, source)

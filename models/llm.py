"""LLM 客户端工厂：**只有一个**模型配置，全部由环境变量驱动。

## 支持的两种客户端

| LLM_TYPE | 用的类 | 说明 |
|---|---|---|
| `openai`（默认） | `ChatOpenAI` | OpenAI 兼容接口：DeepSeek / 硅基流动 / vLLM / LM Studio 等 |
| `ollama` | `ChatOllama` | 本地 Ollama，走它的原生接口（不是 /v1） |

两种类型的差异只体现在：用哪个客户端类、默认地址是什么、以及
`reasoning_effort` / `thinking` 这两个 DeepSeek 专有参数（ollama 忽略）。

## 环境变量

| 变量 | 取值 | 默认值 |
|---|---|---|
| `LLM_TYPE` | `openai` / `ollama` | `openai` |
| `LLM_BASE_URL` | 接口地址 | openai: `https://api.deepseek.com/v1`<br>ollama: `http://localhost:11434` |
| `LLM_MODEL` | 模型名 | openai: `deepseek-flash`<br>ollama: `qwen3:8b` |
| `LLM_API_KEY` | 密钥 | 缺省回退 `OPENAI_API_KEY`；ollama 可留空 |
| `LLM_REASONING_EFFORT` | `low` / `high` / `max` | `low` |
| `LLM_THINKING` | `enabled` / `disabled` | `disabled` |

## 两条容易踩的规则

1. **空字符串按"未设置"处理。** docker-compose 里 `${LLM_THINKING:-}` 会传空串，
   如果让空串覆盖默认值，`thinking` 会变成"不传该字段"，DeepSeek 反而**开启**思考，
   耗时和费用都会上去。所以这里统一 `strip()` 后判空再回退默认值。

2. **`LLM_REASONING_EFFORT` / `LLM_THINKING` 填 `off` 表示"不传该字段"**，
   而不是"传一个 off 值"。DeepSeek 没有 `reasoning_effort=off`，
   真正关闭思考要传 `extra_body={"thinking": {"type": "disabled"}}`。
"""
from __future__ import annotations

import logging
import os
from typing import Any

from langchain_core.language_models import BaseLanguageModel
from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI

import runtime_config

from memory.token_estimator import content_text, estimate_usage
from memory.token_usage_store import current_source, record_usage

logger = logging.getLogger(__name__)

# 全局采样参数（与具体模型无关）
# 采样参数的出厂默认值。真正取值走 resolve_temperature / resolve_max_tokens：
#   运行时配置中心 > 环境变量 > 这里的默认
DEFAULT_TEMPERATURE = 0.0  # 0 = 尽量确定性输出
DEFAULT_MAX_TOKENS = 8192

# 关闭思考级别时允许的写法（不传 reasoning_effort，走模型默认）
_NO_EFFORT_VALUES = {"", "off", "none", "disable", "disabled", "false"}

# DeepSeek 思考模式开关（OpenAI 兼容格式：extra_body.thinking.type）
_THINKING_VALUES = {"enabled", "disabled"}

# 每种客户端类型的默认地址与模型名，只在对应环境变量为空时使用
_TYPE_DEFAULTS = {
    "openai": {
        "model_url": "https://api.deepseek.com/v1",
        "model_name": "deepseek-flash",
    },
    "ollama": {
        "model_url": "http://localhost:11434",
        "model_name": "qwen3:8b",
    },
}


def resolve_temperature() -> float:
    """采样温度：运行时配置 > 环境变量 > `DEFAULT_TEMPERATURE`。"""
    return runtime_config.get_float("LLM_TEMPERATURE", DEFAULT_TEMPERATURE)


def resolve_max_tokens() -> int:
    """单次回复最大 token：运行时配置 > 环境变量 > `DEFAULT_MAX_TOKENS`。"""
    return runtime_config.get_int("LLM_MAX_TOKENS", DEFAULT_MAX_TOKENS)


def _env(name: str) -> str:
    """读环境变量并去掉首尾空白；空串视为未设置（compose 的 ${VAR:-} 会传空串）。"""
    return (os.getenv(name) or "").strip()


def _stream_usage_enabled() -> bool:
    """流式是否向服务端要 usage（stream_options.include_usage）。

    默认开。某些老版本 OpenAI 兼容服务不认这个参数，可设
    `LLM_STREAM_USAGE=0` 全局关闭；子类自己也会在遇到 400/422 时降级一次。
    """
    value = (os.getenv("LLM_STREAM_USAGE") or "1").strip().lower()
    return value not in ("0", "false", "off", "no")


def _normalize_usage(usage: Any) -> tuple[Any, Any, Any] | None:
    """把 usage_metadata / OpenAI token_usage 归一成 (prompt, completion, total)。"""
    if not usage:
        return None
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        total = usage.get("total_tokens")
        if prompt is None:
            prompt = usage.get("input_tokens")
        if completion is None:
            completion = usage.get("output_tokens")
    else:
        prompt = getattr(usage, "prompt_tokens", None)
        completion = getattr(usage, "completion_tokens", None)
        total = getattr(usage, "total_tokens", None)
        if prompt is None:
            prompt = getattr(usage, "input_tokens", None)
        if completion is None:
            completion = getattr(usage, "output_tokens", None)
    if prompt is None and completion is None and total is None:
        return None
    return prompt, completion, total


def _usage_from_metadata(metadata: Any) -> Any:
    """从 response_metadata 取 usage；兼容 Ollama 的 *_eval_count 字段。"""
    if not isinstance(metadata, dict):
        return None
    usage = metadata.get("token_usage")
    if usage:
        return usage
    prompt = metadata.get("prompt_eval_count")
    completion = metadata.get("eval_count")
    if prompt is not None or completion is not None:
        return {"prompt_tokens": prompt, "completion_tokens": completion}
    return None


class _UsageTrackingMixin:
    """ChatOpenAI / ChatOllama 共用的采集逻辑。"""

    def _model_name(self) -> str:
        return getattr(self, "model_name", None) or getattr(self, "model", "") or ""

    def _usage_source(self) -> str:
        # /chat 默认 graph；kb 分支覆盖成 kb，/gen_doc 覆盖成 gen_doc
        return current_source("graph")

    def _record_token_usage(self, usage: Any) -> None:
        counts = _normalize_usage(usage)
        if counts is None:
            return
        prompt, completion, total = counts
        record_usage(
            model=self._model_name(),
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            source=self._usage_source(),
        )

    def _estimate_token_usage(self, messages: Any, completion: Any) -> None:
        """服务端没回 usage 时用 Qwen tokenizer 估算，标 estimated=1。"""
        counts = estimate_usage(messages, completion, self._model_name())
        if counts is None:
            return
        prompt_tokens, completion_tokens = counts
        record_usage(
            model=self._model_name(),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            source=self._usage_source(),
            estimated=True,
        )

    @staticmethod
    def _usage_from_result(result: Any) -> Any:
        llm_output = getattr(result, "llm_output", None) or {}
        usage = llm_output.get("token_usage")
        if usage:
            return usage
        generations = getattr(result, "generations", None) or []
        if not generations:
            return None
        generation = generations[0]
        message = getattr(generation, "message", None)
        usage = getattr(message, "usage_metadata", None)
        if usage:
            return usage
        metadata = getattr(message, "response_metadata", None)
        if not metadata:
            # langchain-ollama 的原始响应有时放在 generation_info 里
            metadata = getattr(generation, "generation_info", None)
        return _usage_from_metadata(metadata)

    @staticmethod
    def _usage_from_chunk(chunk: Any) -> Any:
        usage = getattr(chunk, "usage_metadata", None)
        if usage:
            return usage
        message = getattr(chunk, "message", None)
        usage = getattr(message, "usage_metadata", None)
        if usage:
            return usage
        metadata = getattr(chunk, "response_metadata", None)
        if not metadata:
            metadata = getattr(chunk, "generation_info", None)
        if not metadata and message is not None:
            metadata = getattr(message, "response_metadata", None)
        return _usage_from_metadata(metadata)

    @staticmethod
    def _usage_chunk_text(chunk: Any) -> str:
        content = getattr(chunk, "content", None)
        if content is None:
            message = getattr(chunk, "message", None)
            content = getattr(message, "content", None)
        return content_text(content)

    @staticmethod
    def _usage_result_text(result: Any) -> str:
        generations = getattr(result, "generations", None) or []
        if not generations:
            return ""
        message = getattr(generations[0], "message", None)
        return content_text(getattr(message, "content", None))


class UsageTrackingChatOpenAI(ChatOpenAI, _UsageTrackingMixin):
    """在 ChatOpenAI 上加 Token 埋点。

    覆盖四个内部方法，invoke / ainvoke / stream / astream 全部入口都能采到：

    | 方法 | 对应调用 | usage 位置 |
    |---|---|---|
    | `_generate` | `invoke` | `ChatResult.llm_output["token_usage"]` |
    | `_agenerate` | `ainvoke` | 同上 |
    | `_stream` | `stream` | 最后一个 chunk 的 `usage_metadata` |
    | `_astream` | `astream` | 同上 |

    流式必须配合构造参数 `stream_usage=True`，否则服务端不会回传 usage。
    服务端不支持 `stream_options`（400/422）且**尚未吐出任何 chunk** 时，
    自动关闭 `stream_usage` 重试一次；已经吐出内容则不重试，避免重复输出。
    仍拿不到 usage 时用 Qwen tokenizer 本地估算，落库标 `estimated=1`。

    source 从 contextvar 取（`/chat`=graph、kb 分支=kb、`/gen_doc`=gen_doc）。
    """

    def _disable_stream_usage_on_error(self, exc: Exception) -> bool:
        """服务端不认 stream_options 时降级；只降一次，且返回是否可重试。

        只有错误信息确实指向 stream_options 才降级——否则模型名/参数错误
        也会是 400，不能因为一次坏请求就把整个进程的流式 usage 永久关掉。
        其余情况由 `LLM_STREAM_USAGE=0` 手动兜底。
        """
        if not self.stream_usage or getattr(exc, "status_code", None) not in (400, 422):
            return False
        text = str(exc).lower()
        if "stream_options" not in text and "include_usage" not in text:
            return False
        self.stream_usage = False
        logger.warning(
            "[token] 模型服务不支持 stream_options，已关闭流式 usage 并重试: %s", exc
        )
        return True

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        result = super()._generate(*args, **kwargs)
        usage = self._usage_from_result(result)
        if usage is not None:
            self._record_token_usage(usage)
        else:
            messages = args[0] if args else kwargs.get("messages")
            self._estimate_token_usage(messages, self._usage_result_text(result))
        return result

    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        result = await super()._agenerate(*args, **kwargs)
        usage = self._usage_from_result(result)
        if usage is not None:
            self._record_token_usage(usage)
        else:
            messages = args[0] if args else kwargs.get("messages")
            self._estimate_token_usage(messages, self._usage_result_text(result))
        return result

    def _stream(self, *args: Any, **kwargs: Any):
        usage: Any = None
        parts: list[str] = []
        yielded = False
        try:
            try:
                for chunk in super()._stream(*args, **kwargs):
                    yielded = True
                    found = self._usage_from_chunk(chunk)
                    if found is not None:
                        usage = found
                    parts.append(self._usage_chunk_text(chunk))
                    yield chunk
            except Exception as exc:
                if yielded or not self._disable_stream_usage_on_error(exc):
                    raise
                for chunk in super()._stream(*args, **kwargs):
                    found = self._usage_from_chunk(chunk)
                    if found is not None:
                        usage = found
                    parts.append(self._usage_chunk_text(chunk))
                    yield chunk
        finally:
            if usage is not None:
                self._record_token_usage(usage)
            else:
                messages = args[0] if args else kwargs.get("messages")
                self._estimate_token_usage(messages, "".join(parts))

    async def _astream(self, *args: Any, **kwargs: Any):
        usage: Any = None
        parts: list[str] = []
        yielded = False
        try:
            try:
                async for chunk in super()._astream(*args, **kwargs):
                    yielded = True
                    found = self._usage_from_chunk(chunk)
                    if found is not None:
                        usage = found
                    parts.append(self._usage_chunk_text(chunk))
                    yield chunk
            except Exception as exc:
                if yielded or not self._disable_stream_usage_on_error(exc):
                    raise
                async for chunk in super()._astream(*args, **kwargs):
                    found = self._usage_from_chunk(chunk)
                    if found is not None:
                        usage = found
                    parts.append(self._usage_chunk_text(chunk))
                    yield chunk
        finally:
            if usage is not None:
                self._record_token_usage(usage)
            else:
                messages = args[0] if args else kwargs.get("messages")
                self._estimate_token_usage(messages, "".join(parts))


class UsageTrackingChatOllama(ChatOllama, _UsageTrackingMixin):
    """ChatOllama 的 Token 埋点。

    Ollama 不回标准 usage，返回的是 `prompt_eval_count` / `eval_count`，
    LangChain 通常已归一化成 `usage_metadata`；取不到时回退到
    `response_metadata` 里的原始字段。Ollama 没有 stream_options 开关，
    所以流式不需要降级重试。
    """

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        result = super()._generate(*args, **kwargs)
        usage = self._usage_from_result(result)
        if usage is not None:
            self._record_token_usage(usage)
        else:
            messages = args[0] if args else kwargs.get("messages")
            self._estimate_token_usage(messages, self._usage_result_text(result))
        return result

    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        result = await super()._agenerate(*args, **kwargs)
        usage = self._usage_from_result(result)
        if usage is not None:
            self._record_token_usage(usage)
        else:
            messages = args[0] if args else kwargs.get("messages")
            self._estimate_token_usage(messages, self._usage_result_text(result))
        return result

    def _stream(self, *args: Any, **kwargs: Any):
        usage: Any = None
        parts: list[str] = []
        try:
            for chunk in super()._stream(*args, **kwargs):
                found = self._usage_from_chunk(chunk)
                if found is not None:
                    usage = found
                parts.append(self._usage_chunk_text(chunk))
                yield chunk
        finally:
            if usage is not None:
                self._record_token_usage(usage)
            else:
                messages = args[0] if args else kwargs.get("messages")
                self._estimate_token_usage(messages, "".join(parts))

    async def _astream(self, *args: Any, **kwargs: Any):
        usage: Any = None
        parts: list[str] = []
        try:
            async for chunk in super()._astream(*args, **kwargs):
                found = self._usage_from_chunk(chunk)
                if found is not None:
                    usage = found
                parts.append(self._usage_chunk_text(chunk))
                yield chunk
        finally:
            if usage is not None:
                self._record_token_usage(usage)
            else:
                messages = args[0] if args else kwargs.get("messages")
                self._estimate_token_usage(messages, "".join(parts))


def build_model_config() -> dict:
    """按环境变量组装唯一的模型配置。

    `reasoning_effort` / `thinking` 在这里就把默认值填进去（而不是留空交给
    resolve_* 去读环境变量），保证"环境变量 > 默认值"的语义只有一层，
    不会出现"配置项写死导致环境变量失效"的老问题。
    """
    kind = (_env("LLM_TYPE") or "openai").lower()
    if kind not in _TYPE_DEFAULTS:
        raise ValueError(
            f"LLM_TYPE 只支持 {sorted(_TYPE_DEFAULTS)}，收到 {kind!r}"
        )
    defaults = _TYPE_DEFAULTS[kind]
    return {
        "type": kind,
        "model_url": _env("LLM_BASE_URL") or defaults["model_url"],
        "model_name": _env("LLM_MODEL") or defaults["model_name"],
        # 统一只读 LLM_API_KEY，再回退 OPENAI_API_KEY（SILICON_API_KEY 已废弃）
        "api_key": _env("LLM_API_KEY") or _env("OPENAI_API_KEY"),
        # 以下两项只对 openai 类型生效，ollama 分支忽略
        "reasoning_effort": _env("LLM_REASONING_EFFORT") or "low",
        "thinking": _env("LLM_THINKING") or "disabled",
    }


def resolve_reasoning_effort(model_config: dict) -> str:
    """
    解析思考级别（OpenAI 兼容接口的 reasoning_effort）

    优先级：模型配置项 > 环境变量 LLM_REASONING_EFFORT。
    DeepSeek 支持 low / high / max（medium 会被映射成 high）。
    设为 off/none/disabled/false 或空串表示**不传该字段**，但注意：
    不传不等于关闭思考——DeepSeek 思考模式默认开启（effort=high），
    真正关闭要用 thinking={"type": "disabled"}（见 resolve_thinking）。
    """
    effort = model_config.get("reasoning_effort")
    if effort is None:
        effort = os.getenv("LLM_REASONING_EFFORT")
    effort = str(effort or "").strip().lower()
    return "" if effort in _NO_EFFORT_VALUES else effort


def resolve_thinking(model_config: dict) -> str:
    """
    解析思考模式开关：enabled / disabled

    优先级：模型配置项 > 环境变量 LLM_THINKING。
    DeepSeek 的 OpenAI 兼容接口没有 reasoning_effort="off"，
    要关闭思考必须传 extra_body={"thinking": {"type": "disabled"}}。
    """
    value = model_config.get("thinking")
    if value is None:
        value = os.getenv("LLM_THINKING")
    value = str(value or "").strip().lower()
    return value if value in _THINKING_VALUES else ""


def ensure_user_turn(messages: list[dict], user_content: str = "请严格按照以上要求完成任务。") -> list[dict]:
    """保证 messages 中至少有一条非空 user 消息，返回可直接发给模型的消息列表。

    为什么要这个：Qwen 的 chat template（vLLM / DashScope / LM Studio 等
    OpenAI 兼容实现都一样）在 messages 里找不到 user 角色时，会直接返回
    400 `No user query found in messages.`，而且不可重试。DeepSeek 允许
    "只有一条 system"的请求，所以历史上那些 system-only 的调用在 DeepSeek
    上能跑通，一换模型就全部 400。

    这里不改动原 prompt 的内容和角色：已有 user 消息就原样返回，没有才在
    末尾补一条通用执行指令。对 DeepSeek / Qwen / vLLM / Ollama 都安全。
    """
    if any(
        m.get("role") == "user" and str(m.get("content") or "").strip()
        for m in messages
    ):
        return messages
    return [*messages, {"role": "user", "content": user_content}]


class CustomLLMFactory():
    """构造唯一的 LLM 客户端。配置来源见模块文档，没有第二套写死的配置表。"""

    def __init__(self):
        self.config = build_model_config()
        self.llm = self.init_llm(self.config)

    def init_llm(self, model_config: dict) -> BaseLanguageModel:
        if model_config["type"] == "openai":
            kwargs = {
                "base_url": model_config["model_url"],  # 自定义 API 地址（非 OpenAI 官方）
                "model": model_config["model_name"],    # 具体模型名
                "api_key": model_config["api_key"],     # API 密钥
                "temperature": resolve_temperature(),   # 温度参数
                "max_tokens": resolve_max_tokens(),     # 最大 token 数
            }
            effort = resolve_reasoning_effort(model_config)
            if effort:
                # 会写进请求体的 reasoning_effort 字段（DeepSeek: low/high/max）
                kwargs["reasoning_effort"] = effort
            thinking = resolve_thinking(model_config)
            if thinking:
                # DeepSeek 关闭/开启思考：{"thinking": {"type": "disabled"}}
                kwargs["extra_body"] = {"thinking": {"type": thinking}}
            # 流式也要 usage：不带这个参数，OpenAI 兼容服务默认不在流式里回传用量。
            # LLM_STREAM_USAGE=0 可关闭；子类遇到 400/422 也会自动降级一次。
            kwargs["stream_usage"] = _stream_usage_enabled()
            # 用带 Token 埋点的子类，覆盖 invoke/ainvoke/stream/astream 四个入口
            return UsageTrackingChatOpenAI(**kwargs)

        return UsageTrackingChatOllama(
            base_url=model_config["model_url"],  # Ollama 服务地址
            model=model_config["model_name"],    # 本地模型名
            temperature=resolve_temperature(),
            reasoning=False,  # Ollama 专属参数：禁用推理模式（与改造前保持一致）
        )

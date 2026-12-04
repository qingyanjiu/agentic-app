"""无 usage 时的本地 Token 估算。

只在服务端没有回传 usage 时使用（老版本 vLLM / 部分 OpenAI 兼容实现），
落库会标 `estimated=1`，不能和真实用量混在一起做账单对账。

**不要用 tiktoken 估 Qwen**：分词表不一样，中文误差可能很大。这里的
Tokenizer 来源按优先级：

1. `TOKEN_USAGE_TOKENIZER_PATH`（推荐：指到自部署 Qwen 的模型目录）；
2. `LLM_MODEL` 本身是本地目录；
3. `LLM_MODEL` 看起来是 HuggingFace ID（含 `/`）时尝试在线加载。

加载失败只告警一次并返回 None——宁可不写记录，也不写一个基于错误分词表的数。
估算值只用于趋势观察，不能当账单。
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Any

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: dict[str, Any] = {}
_warned: set[str] = set()


def _resolve_path(model: str) -> str:
    path = (os.getenv("TOKEN_USAGE_TOKENIZER_PATH") or "").strip()
    if path:
        return path
    model = (model or "").strip()
    if model and os.path.isdir(model):
        return model
    if "/" in model:  # 形如 Qwen/Qwen3-8B 的 HF ID
        return model
    return ""


def _get_tokenizer(model: str) -> Any:
    path = _resolve_path(model)
    if not path:
        return None
    with _lock:
        if path in _cache:
            return _cache[path]

    try:
        # 延迟导入：transformers 较重，只有真正需要估算时才加载
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(path)
    except Exception as exc:  # 加载失败不能影响主流程
        with _lock:
            _cache[path] = None
            should_warn = path not in _warned
            _warned.add(path)
        if should_warn:
            logger.warning(
                "[token] Tokenizer 加载失败，跳过本地估算（可设置 "
                "TOKEN_USAGE_TOKENIZER_PATH 指向 Qwen 模型目录）: %s", exc
            )
        return None

    with _lock:
        _cache[path] = tokenizer
    return tokenizer


def count_tokens(text: str, model: str = "") -> int | None:
    """按 Qwen tokenizer 计数；拿不到 tokenizer 时返回 None。"""
    if not text:
        return 0
    tokenizer = _get_tokenizer(model)
    if tokenizer is None:
        return None
    try:
        return len(tokenizer.encode(text, add_special_tokens=False))
    except Exception as exc:
        logger.debug("[token] 估算失败（忽略）: %s", exc)
        return None


def content_text(content: Any) -> str:
    """把 str / 多模态 block 列表 / LangChain message content 统一成纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if text:
                    parts.append(str(text))
            else:
                text = getattr(item, "text", None)
                if text:
                    parts.append(str(text))
        return "".join(parts)
    return str(content)


def messages_text(messages: Any) -> str:
    """把 OpenAI messages / LangChain messages 拼成用于估算的文本。"""
    lines: list[str] = []
    for message in messages or []:
        if isinstance(message, dict):
            role = str(message.get("role") or "")
            text = content_text(message.get("content"))
        else:
            role = str(getattr(message, "type", "") or getattr(message, "role", ""))
            text = content_text(getattr(message, "content", None))
        lines.append(f"{role}: {text}")
    return "\n".join(lines)


def estimate_usage(
    messages: Any,
    completion: Any,
    model: str = "",
) -> tuple[int, int] | None:
    """估算 (prompt_tokens, completion_tokens)。

    每条消息额外加 4 个 token，粗略覆盖角色标记和分隔符；Qwen 的 chat
    template 会再加少量特殊 token，这里不追求逐 token 精确。
    """
    prompt = count_tokens(messages_text(messages), model)
    completion_tokens = count_tokens(content_text(completion), model)
    if prompt is None or completion_tokens is None:
        return None
    # 没拿到任何文本时不写零值行，避免污染统计
    if prompt == 0 and completion_tokens == 0:
        return None
    prompt += 4 * len(messages or [])
    return prompt, completion_tokens

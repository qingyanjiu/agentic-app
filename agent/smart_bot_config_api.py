"""smart-bot-agent 拉取配置的内部 HTTP 接口。

`GET /internal/smart-bot/config` 返回与之前 `config` 帧相同的内容（`llm` / `mcp_servers` /
`system_prompt`，由 `agent/smart_bot_config.py` 组装），smart-bot-agent 定期拉取。

鉴权：环境变量 `SMART_BOT_CONFIG_TOKEN` 非空时校验请求头 `X-Smart-Bot-Token`；
未配置令牌时只允许本机回环地址访问（本地联调默认），非回环返回 403。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os

from fastapi import APIRouter, HTTPException, Request

from agent.smart_bot_config import SmartBotConfigError, build_agent_config

logger = logging.getLogger(__name__)

TOKEN_ENV = "SMART_BOT_CONFIG_TOKEN"
TOKEN_HEADER = "X-Smart-Bot-Token"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})

router = APIRouter()

# 上一次下发内容的摘要：相同配置轮询时不重复打日志，变化时打一行确认设置真的发出去了
_last_digest: str | None = None


def _log_dispatched(payload: dict) -> None:
    """配置内容变化时打印下发摘要（不打印 api_key）。"""
    global _last_digest
    try:
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    except (TypeError, ValueError):
        return
    if digest == _last_digest:
        return
    _last_digest = digest
    llm = payload.get("llm") if isinstance(payload.get("llm"), dict) else {}
    servers = payload.get("mcp_servers") if isinstance(payload.get("mcp_servers"), dict) else {}
    skills = payload.get("skills") if isinstance(payload.get("skills"), list) else []
    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else {}
    compaction = runtime.get("compaction") if isinstance(runtime.get("compaction"), dict) else {}
    prompt = payload.get("system_prompt")
    logger.info(
        "[smart-bot-config] 下发配置已变化: model=%s base_url=%s max_tokens=%s context_window=%s "
        "mcp_servers=%d[%s] skills=%d prompt=%d 字符 "
        "runtime={session_ttl=%s, mcp_startup_wait_ms=%s, compaction={reserve=%s, keep_recent=%s}}",
        llm.get("model", "-"),
        llm.get("base_url", "-"),
        llm.get("max_tokens", "-"),
        llm.get("context_window", "-"),
        len(servers),
        ",".join(sorted(servers)) or "-",
        len(skills),
        len(prompt) if isinstance(prompt, str) else 0,
        runtime.get("session_ttl_seconds", "-"),
        runtime.get("mcp_startup_wait_ms", "-"),
        compaction.get("reserve_tokens", "-"),
        compaction.get("keep_recent_tokens", "-"),
    )


def is_authorized(peer_host: str | None, provided_token: str | None, expected_token: str | None) -> bool:
    """校验拉取配置的调用方：配置了共享令牌必须匹配，未配置只允许回环地址。"""
    expected = (expected_token or "").strip()
    if expected:
        return bool(provided_token) and hmac.compare_digest(provided_token.strip(), expected)
    return (peer_host or "") in LOOPBACK_HOSTS


@router.get("/internal/smart-bot/config")
async def get_smart_bot_config(request: Request):
    """返回 smart-bot-agent 运行所需的模型 / 业务 MCP / 系统提示词配置。"""
    peer = request.client.host if request.client else None
    expected_token = os.getenv(TOKEN_ENV)
    if not is_authorized(peer, request.headers.get(TOKEN_HEADER), expected_token):
        logger.warning(
            "[smart-bot-config] 拒绝配置拉取 peer=%s（共享令牌%s）",
            peer, "已配置" if (expected_token or "").strip() else "未配置",
        )
        raise HTTPException(status_code=403, detail="forbidden")
    try:
        payload = build_agent_config()
        _log_dispatched(payload)
        return payload
    except SmartBotConfigError as exc:
        logger.error("[smart-bot-config] 生成配置失败: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # 配置生成意外失败也不能把堆栈/细节直接返回给拉取方
        logger.exception("[smart-bot-config] 生成配置异常")
        raise HTTPException(status_code=503, detail=f"config unavailable: {type(exc).__name__}") from exc

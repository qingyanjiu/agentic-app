"""smart-bot-agent 拉取配置的内部 HTTP 接口。

`GET /internal/smart-bot/config` 返回与之前 `config` 帧相同的内容（`llm` / `mcp_servers` /
`system_prompt`，由 `agent/smart_bot_config.py` 组装），smart-bot-agent 定期拉取。

鉴权：环境变量 `SMART_BOT_CONFIG_TOKEN` 非空时校验请求头 `X-Smart-Bot-Token`；
未配置令牌时只允许本机回环地址访问（本地联调默认），非回环返回 403。
"""
from __future__ import annotations

import hmac
import logging
import os

from fastapi import APIRouter, HTTPException, Request

from agent.smart_bot_config import SmartBotConfigError, build_agent_config

logger = logging.getLogger(__name__)

TOKEN_ENV = "SMART_BOT_CONFIG_TOKEN"
TOKEN_HEADER = "X-Smart-Bot-Token"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})

router = APIRouter()


def is_authorized(peer_host: str | None, provided_token: str | None, expected_token: str | None) -> bool:
    """校验拉取配置的调用方：配置了共享令牌必须匹配，未配置只允许回环地址。"""
    expected = (expected_token or "").strip()
    if expected:
        return bool(provided_token) and hmac.compare_digest(provided_token.strip(), expected)
    return (peer_host or "") in LOOPBACK_HOSTS


@router.get("/internal/smart-bot/config")
async def get_smart_bot_config(request: Request):
    """返回 smart-bot-agent 运行所需的模型 / 业务 MCP / 系统提示词配置。"""
    if not is_authorized(
        request.client.host if request.client else None,
        request.headers.get(TOKEN_HEADER),
        os.getenv(TOKEN_ENV),
    ):
        raise HTTPException(status_code=403, detail="forbidden")
    try:
        return build_agent_config()
    except SmartBotConfigError as exc:
        logger.error("[smart-bot-config] 生成配置失败: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # 配置生成意外失败也不能把堆栈/细节直接返回给拉取方
        logger.exception("[smart-bot-config] 生成配置异常")
        raise HTTPException(status_code=503, detail=f"config unavailable: {type(exc).__name__}") from exc

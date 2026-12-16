"""SMART_BOT agent 后端的唯一配置源：从本仓库的模型 / MCP / 提示词配置生成 `config` 帧。

`agent/smart_bot_bridge.py` 每轮连接 agent 服务后先下发 `config` 帧，再发 `turn` 帧，
所以切换 `AGENT_BACKEND=smart-bot` 时不需要再在 pi 仓库单独配置模型、MCP 或提示词。

## 生成内容

- `llm`：模型配置（`build_model_config()`，与 python 后端同一份 `LLM_*`）。
  smart-bot-agent 只实现 OpenAI 兼容接口，`LLM_TYPE` 必须是 `openai`。
- `mcp_servers`：`mcp_client/mcp_server_config.yaml`（或运行时配置 `MCP_SERVERS_JSON`）里的业务 MCP
  server（解析为完整 URL，带 `Authorization: Bearer <MCP_API_KEY>` 请求头，`timeout` 取
  `MCP_CALL_TIMEOUT`）。跳过 `direct_client: true` 的条目（场景 / 知识库由本仓库自己直连）；
  可用运行时配置 `SMART_BOT_MCP_SERVERS=name1,name2` 只暴露部分 server，留空 = 全部业务 server。
- `system_prompt`：业务口径提示词，优先取运行时配置 `SMART_BOT_SYSTEM_PROMPT` 文本；为空再读
  `SMART_BOT_SYSTEM_PROMPT_FILE`（相对项目根解析）或默认 `agent/smart_bot_prompt.md`。

返回内容带密钥（模型 api_key、MCP Authorization），由 agent 服务通过 `GET /internal/smart-bot/config`
定期拉取；agent 服务不落明文到 models.json / mcp.json（用环境变量引用）。
"""
from __future__ import annotations

import os
from typing import Any

import runtime_config
from mcp_client.mcp_config import load_servers
from models.llm import build_model_config

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_CONFIG_PATH = os.path.join(PROJECT_ROOT, "mcp_client", "mcp_server_config.yaml")
DEFAULT_SYSTEM_PROMPT_FILE = os.path.join(PROJECT_ROOT, "agent", "smart_bot_prompt.md")

# 可选：只把这些 MCP server 暴露给 smart-bot（逗号分隔）；留空 = 全部非 direct_client server
MCP_SERVERS_ENV = "SMART_BOT_MCP_SERVERS"
SYSTEM_PROMPT_FILE_ENV = "SMART_BOT_SYSTEM_PROMPT_FILE"


class SmartBotConfigError(ValueError):
    """生成 smart-bot 配置失败（配置不完整 / 不支持的类型）。"""


def build_agent_config() -> dict[str, Any]:
    """组装下发给 smart-bot-agent 的 `config` 帧内容；失败抛 SmartBotConfigError。"""
    model = build_model_config()
    if model["type"] != "openai":
        raise SmartBotConfigError(
            f"smart-bot 后端只支持 LLM_TYPE=openai（OpenAI 兼容接口），当前是 {model['type']!r}"
        )
    if not model["api_key"]:
        raise SmartBotConfigError("未配置 LLM_API_KEY（或 OPENAI_API_KEY），无法生成 smart-bot 模型配置")
    if not str(model["model_url"]).strip() or not str(model["model_name"]).strip():
        raise SmartBotConfigError("模型配置缺少 LLM_BASE_URL 或 LLM_MODEL")

    timeout = runtime_config.get_float("MCP_CALL_TIMEOUT", 15.0)
    servers = _build_mcp_servers(timeout)
    prompt = _load_system_prompt()
    return {
        "llm": {
            "base_url": str(model["model_url"]).strip(),
            "model": str(model["model_name"]).strip(),
            "api_key": str(model["api_key"]),
            "max_tokens": max(1, runtime_config.get_int("LLM_MAX_TOKENS", 8192)),
        },
        "mcp_servers": servers,
        "system_prompt": prompt,
    }


def _build_mcp_servers(timeout: float) -> dict[str, dict[str, Any]]:
    """把本仓库的 mcp_server_config.yaml 转成 smart-bot 需要的完整 URL + headers 结构。"""
    try:
        configured = load_servers(MCP_CONFIG_PATH)
    except Exception as exc:  # yaml / MCP_SERVERS_JSON 缺失、语法错或字段非法
        raise SmartBotConfigError(f"读取 MCP 配置失败（{MCP_CONFIG_PATH} / MCP_SERVERS_JSON）: {exc}") from exc

    selected_raw = (runtime_config.get(MCP_SERVERS_ENV) or "").strip()
    selected = {item.strip() for item in selected_raw.split(",") if item.strip()} if selected_raw else None
    if selected is not None:
        unknown = sorted(selected - set(configured))
        if unknown:
            raise SmartBotConfigError(
                f"{MCP_SERVERS_ENV} 中的 server 不在 mcp_server_config.yaml 里: {', '.join(unknown)}"
            )

    servers: dict[str, dict[str, Any]] = {}
    for name, entry in configured.items():
        if not isinstance(entry, dict) or entry.get("direct_client"):
            continue
        if selected is not None and name not in selected:
            continue
        url = str(entry.get("url") or "").strip()
        if not url:
            continue
        if not url.lower().startswith(("http://", "https://")):
            raise SmartBotConfigError(
                f"MCP server {name!r} 缺少完整地址，请配置 MCP_BASE_URL 或写成完整 http(s) URL"
            )
        headers = {
            str(key): str(value)
            for key, value in (entry.get("headers") or {}).items()
            if str(key).strip()
        }
        servers[str(name)] = {"url": url, "headers": headers, "timeout": timeout}
    return servers


def _load_system_prompt() -> str:
    """取业务口径提示词：运行时配置文本优先，其次读文件（相对项目根解析）。"""
    inline = (runtime_config.get("SMART_BOT_SYSTEM_PROMPT") or "").strip()
    if inline:
        return inline
    raw = (os.getenv(SYSTEM_PROMPT_FILE_ENV) or "").strip()
    path = raw if raw else DEFAULT_SYSTEM_PROMPT_FILE
    if not os.path.isabs(path):
        path = os.path.join(PROJECT_ROOT, path)
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError as exc:
        raise SmartBotConfigError(f"{SYSTEM_PROMPT_FILE_ENV} 指向的提示词文件不可读（{path}）: {exc}") from exc
    if not text:
        raise SmartBotConfigError(f"提示词文件为空（{path}）")
    return text

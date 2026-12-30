"""SMART_BOT agent 后端的唯一配置源：从本仓库的模型 / MCP / 提示词配置生成拉取接口响应。

`agent/smart_bot_config_api.py` 的 `GET /internal/smart-bot/config` 返回这里组装的内容，
smart-bot-agent 启动时立即拉取、之后定期轮询；切换 `AGENT_BACKEND=smart-bot` 时不需要再在
smartbot 侧单独配置模型、MCP 或提示词。配置来源优先级：数据库运行时配置 > `.env` 指定的本地文件
路径 > `config/` 默认模板。

## 生成内容

- `llm`：模型配置（`build_model_config()`，与 python 后端同一份 `LLM_*`）。
  smart-bot-agent 只实现 OpenAI 兼容接口，`LLM_TYPE` 必须是 `openai`。
- `mcp_servers`：运行时配置 `MCP_SERVERS_JSON` 优先；为空时读 `MCP_SERVERS_FILE` 指定的 yaml
  （相对项目根解析；默认 `config/mcp_servers.yaml`）里的业务 MCP server。HTTP 条目解析为完整 URL，
  带 `Authorization: Bearer <MCP_API_KEY>` 请求头；stdio 条目透传 `command` / `args` / `env`。两者
  `timeout` 都取 `MCP_CALL_TIMEOUT`。跳过 `direct_client: true` 的条目（场景 / 知识库由本仓库自己
  直连）；可用运行时配置 `SMART_BOT_MCP_SERVERS=name1,name2` 只暴露部分 server，留空 = 全部业务 server。
- `system_prompt`：业务口径提示词，优先取运行时配置 `SMART_BOT_SYSTEM_PROMPT` 文本；为空再读
  `SMART_BOT_SYSTEM_PROMPT_FILE`（相对项目根解析）或默认 `config/smart_bot_prompt.md`。
- `skills`：管理员在配置页上传的 agent 级 skill 列表（名称、描述、规范化文件内容）；smart-bot
  拉取后写入自己的 `<agentDir>/skills/<name>/`，并只清理自己上次下发的目录。数据库不可用时沿用
  上次成功结果（无缓存则空列表），不影响模型和 MCP 配置下发。

返回内容带密钥（模型 api_key、MCP Authorization），由 agent 服务通过 `GET /internal/smart-bot/config`
定期拉取；agent 服务不落明文到 models.json / mcp.json（用环境变量引用）。
"""

from __future__ import annotations

import logging
import os
from typing import Any
import runtime_config
from memory import smart_bot_skill_store
from mcp_client.mcp_config import is_sidecar_url, load_servers, servers_file_path
from models.llm import build_model_config

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SYSTEM_PROMPT_FILE = os.path.join(PROJECT_ROOT, "config", "smart_bot_prompt.md")

# 可选：只把这些 MCP server 暴露给 smart-bot（逗号分隔）；留空 = 全部非 direct_client server
MCP_SERVERS_ENV = "SMART_BOT_MCP_SERVERS"
SYSTEM_PROMPT_FILE_ENV = "SMART_BOT_SYSTEM_PROMPT_FILE"

logger = logging.getLogger(__name__)

# 数据库不可用时的进程内兜底：保存上一次成功读取到的 skill 列表
_LAST_GOOD_SKILLS: list[dict[str, Any]] | None = None


class SmartBotConfigError(ValueError):
    """生成 smart-bot 配置失败（配置不完整 / 不支持的类型）。"""


def build_agent_config() -> dict[str, Any]:
    """组装拉取接口返回的配置内容；失败抛 SmartBotConfigError。"""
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
            "context_window": max(1024, runtime_config.get_int("LLM_CONTEXT_WINDOW", 128000)),
        },
        "mcp_servers": servers,
        "system_prompt": prompt,
        "skills": _build_skills(),
        "runtime": {
            "session_ttl_seconds": max(60, runtime_config.get_int("SMART_BOT_SESSION_TTL_SECONDS", 1800)),
            "mcp_startup_wait_ms": max(1000, runtime_config.get_int("SMART_BOT_MCP_STARTUP_WAIT_MS", 10000)),
            "compaction": {
                "reserve_tokens": max(1024, runtime_config.get_int("SMART_BOT_COMPACTION_RESERVE_TOKENS", 16384)),
                "keep_recent_tokens": max(1024, runtime_config.get_int("SMART_BOT_COMPACTION_KEEP_RECENT_TOKENS", 20000)),
            },
        },
    }


def _build_skills() -> list[dict[str, Any]]:
    """读取管理员上传的 agent 级 skills；数据库不可用时沿用上次成功结果或空列表。"""
    global _LAST_GOOD_SKILLS
    try:
        skills = smart_bot_skill_store.config_skills()
    except Exception as exc:
        fallback = "上次成功配置" if _LAST_GOOD_SKILLS is not None else "空列表"
        logger.warning("[smart-bot-config] 读取 skill 配置失败，降级为%s: %s", fallback, exc)
        return list(_LAST_GOOD_SKILLS) if _LAST_GOOD_SKILLS is not None else []
    _LAST_GOOD_SKILLS = skills
    return skills


def _build_mcp_servers(timeout: float) -> dict[str, dict[str, Any]]:
    """把 MCP 配置文件转成 smart-bot 需要的 HTTP url 或 stdio command 结构。"""
    mcp_path = servers_file_path()
    try:
        configured = load_servers(mcp_path)
    except Exception as exc:  # yaml / MCP_SERVERS_JSON 缺失、语法错或字段非法
        raise SmartBotConfigError(f"读取 MCP 配置失败（{mcp_path} / MCP_SERVERS_JSON）: {exc}") from exc

    selected_raw = (runtime_config.get(MCP_SERVERS_ENV) or "").strip()
    selected = {item.strip() for item in selected_raw.split(",") if item.strip()} if selected_raw else None
    if selected is not None:
        unknown = sorted(selected - set(configured))
        if unknown:
            raise SmartBotConfigError(
                f"{MCP_SERVERS_ENV} 中的 server 不在 MCP 配置文件（{mcp_path}）里: {', '.join(unknown)}"
            )

    servers: dict[str, dict[str, Any]] = {}
    for name, entry in configured.items():
        if not isinstance(entry, dict) or entry.get("direct_client"):
            continue
        if selected is not None and name not in selected:
            continue
        url = str(entry.get("url") or "").strip()
        command = str(entry.get("command") or "").strip()
        if url and command:
            raise SmartBotConfigError(f"MCP server {name!r} 不能同时配置 url 和 command")
        if url:
            if not url.lower().startswith(("http://", "https://")):
                raise SmartBotConfigError(
                    f"MCP server {name!r} 缺少完整地址，请配置 MCP_BASE_URL 或写成完整 http(s) URL"
                )
            headers = {
                str(key): str(value)
                for key, value in (entry.get("headers") or {}).items()
                if str(key).strip()
            }
            servers[str(name)] = {
                "url": url,
                "headers": headers,
                "timeout": timeout,
                # 只有指向 sidecar 的 HTTP MCP 才允许透传当前用户令牌
                "forward_user_token": is_sidecar_url(url, mcp_path),
            }
            continue
        if not command:
            continue
        args_raw = entry.get("args")
        if args_raw is None:
            args: list[str] = []
        elif isinstance(args_raw, list) and all(isinstance(item, str) for item in args_raw):
            args = list(args_raw)
        else:
            raise SmartBotConfigError(f"MCP server {name!r} 的 args 必须是字符串数组")
        env_raw = entry.get("env")
        if env_raw is None:
            env: dict[str, str] = {}
        elif isinstance(env_raw, dict) and all(
            isinstance(key, str) and isinstance(value, str) for key, value in env_raw.items()
        ):
            env = {key: value for key, value in env_raw.items() if key.strip()}
        else:
            raise SmartBotConfigError(f"MCP server {name!r} 的 env 必须是字符串键值对象")
        servers[str(name)] = {
            "command": command,
            "args": args,
            "env": env,
            "timeout": timeout,
        }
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


def available_mcp_server_names() -> tuple[str, ...]:
    """按与 build_agent_config 相同的过滤口径返回允许下发给 smart-bot 的 server 名。"""
    timeout = runtime_config.get_float("MCP_CALL_TIMEOUT", 15.0)
    return tuple(_build_mcp_servers(timeout).keys())

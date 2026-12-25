"""Agent 后端开关：python（默认，现有 agent/loop）或 smart-bot（SMART_BOT agent 服务）。

## 为什么需要这个开关

`feature/loop-only` 的问答主链路是 Python 的 `agent/loop`（L1 预路由 + 13 个域工具 +
`LoopAgent`）。验证「用改版后的 smartbot agent 替换 loop agent」时不希望动原有逻辑，
所以把「跑哪套 agent」抽成一个启动级开关：

- `AGENT_BACKEND=python`（默认，留空/未设置同义）：走现有 `agent/loop/ws_bridge.py`，
  行为与改造前完全一致；
- `AGENT_BACKEND=smart-bot`：同一位置改调 `agent/smart_bot_bridge.py`（WS 连 SMART_BOT agent 服务），
  对前端仍是同一套 `answer/tool/list/ask/error/done` 事件协议。

只影响业务问答的 loop 槽位：`mode=kb`、场景控制、历史落盘、埋点、运营后台都不受影响。
每轮实时读取（`runtime_config` 白名单里也有 `AGENT_BACKEND` / `SMART_BOT_AGENT_URL`），
在后台改完下一轮就生效，不需要重启。
"""
from __future__ import annotations

import os

BACKEND_ENV = "AGENT_BACKEND"
SMART_BOT_BACKEND = "smart-bot"
PYTHON_BACKEND = "python"

# SMART_BOT agent 服务地址的配置项名（见 agent/smart_bot_bridge.py）
AGENT_URL_ENV = "SMART_BOT_AGENT_URL"


def active_backend() -> str:
    """当前生效的 Agent 后端：`python` 或 `smart-bot`。

    读 `runtime_config`（后台覆盖值优先），没有再回落 `os.environ`；
    认不出的值按默认 `python` 处理，不让一个拼写错误把对话打到不存在的 agent 服务。
    """
    try:
        import runtime_config

        raw = runtime_config.get(BACKEND_ENV)
    except Exception:  # 配置中心不可用时退回环境变量，不能因此影响现有链路
        raw = os.getenv(BACKEND_ENV) or ""
    value = (raw or "").strip().lower()
    return SMART_BOT_BACKEND if value == SMART_BOT_BACKEND else PYTHON_BACKEND


def is_smart_bot_backend() -> bool:
    """是否走 SMART_BOT agent 后端。"""
    return active_backend() == SMART_BOT_BACKEND


def should_warm_python_discovery() -> bool:
    """启动时是否执行 python loop 的 MCP 工具发现预热。

    smart-bot 后端不经过 agent/loop，启动时不需要连 MCP 做 devicequery 发现；
    该预热只在 python 后端且 LOOP_DISCOVER 未关闭时执行。
    """
    if is_smart_bot_backend():
        return False
    raw = (os.getenv("LOOP_DISCOVER") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def describe() -> str:
    """启动日志用的一行描述。"""
    backend = active_backend()
    if backend == SMART_BOT_BACKEND:
        from agent.smart_bot_bridge import agent_service_url

        return f"{BACKEND_ENV}=smart-bot → 对话走 SMART_BOT agent 服务（{agent_service_url()}）"
    return f"{BACKEND_ENV}=python → 对话走现有 agent/loop"

"""loop 槽位统一前置过滤：在进入 python L1/L2 或 smart-bot 之前做确定性准入判断。

由 `app.py` 在 loop 槽位后端分流前调用（`AGENT_BACKEND=python` 和 `smart-bot` 共用）。
过滤规则和固定回复直接写在代码里（不读运行时配置或环境变量）；命中后不调用任何
agent/模型/MCP，也不落对话历史。未命中时放行给后端：python 走原 L1/L2，smart-bot
走 smart-bot-agent（业务范围等语义准入写在 `config/smart_bot_prompt.md` 系统提示词里）。
"""
from __future__ import annotations

import re
import unicodedata

# 命中过滤规则时返回给用户的固定话术；按需直接改这里。
BLOCK_REPLY = "抱歉，这个问题我不方便回答。"

# 代码内确定性规则：每条为（规则名, 正则）。需要新增/收紧规则时直接改这里。
BLOCK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("旅游/行程规划", re.compile(r"旅游|旅行|景点|行程规划|攻略", re.IGNORECASE)),
    ("编程/写代码", re.compile(r"写代码|编程|代码示例|调试代码|debug", re.IGNORECASE)),
)


def match_blocked_query(query: str) -> str | None:
    """返回命中的规则名；没有命中或查询为空时返回 None。"""
    text = _normalize(query)
    if not text:
        return None
    for label, pattern in BLOCK_RULES:
        if pattern.search(text):
            return label
    return None


def _normalize(query: str) -> str:
    """全角转半角并去掉空白，避免「旅 游」「写 代码」这类简单绕过。"""
    text = unicodedata.normalize("NFKC", query or "")
    return re.sub(r"\s+", "", text)

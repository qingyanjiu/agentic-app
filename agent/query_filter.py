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
    (
        "安装/管理 skill",
        re.compile(
            r"(?:安装|装|添加|新增|上传|创建|导入|删除|删掉|删|移除|修改|更新|配置|启用|禁用|停用|卸载|写入|保存|存)"
            r"(?:一下|一个|个|新的|下|掉|除|成|为)?(?:skill|技能)"
            r"|(?:skill|技能).{0,10}"
            r"(?:安装|装|添加|新增|上传|创建|导入|删除|删掉|删|移除|修改|更新|配置|启用|禁用|停用|卸载|写入|保存|存)",
            re.IGNORECASE,
        ),
    ),
    (
        "询问 skill/技能",
        re.compile(
            r"(?:你|您|助手|智能体|agent).{0,12}"
            r"(?:有|会|支持|具备|拥有|掌握|知道|了解|使用|用到|能用).{0,8}"
            r"(?:哪些|什么|啥|哪几种|几个|多少)?(?:skill|技能)"
            r"|(?:你|您|助手|智能体|agent)的.{0,4}(?:skill|技能)(?:列表|清单|是什么|有哪些|呢)?"
            r"|(?:有没有|有无)(?:什么|哪些|啥|可用|可用的)?的?(?:skill|技能)"
            r"|(?:有哪些|有什么|哪些|什么|啥|列出|列一下|展示|显示|查看|看看|介绍).{0,8}"
            r"(?:可用|可用的|现有|当前的)?(?:skill|技能)(?!培训|比赛|大赛|等级|证书|认证|人才|工种)"
            r"|(?:skill|技能)(?:列表|清单|有哪些|是什么|呢|怎么用|有哪些可用)"
            r"|available[_ ]?skills",
            re.IGNORECASE,
        ),
    ),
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

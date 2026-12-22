# -*- coding: utf-8 -*-
"""loop 槽位统一前置过滤单测（agent/query_filter.py）。"""
from __future__ import annotations

from agent import query_filter


def test_matches_code_rules():
    assert query_filter.match_blocked_query("帮我规划北京旅游行程") == "旅游/行程规划"
    assert query_filter.match_blocked_query("写一份北京攻略") == "旅游/行程规划"
    assert query_filter.match_blocked_query("帮我写代码") == "编程/写代码"
    assert query_filter.match_blocked_query("今天园区有多少人") is None
    assert query_filter.match_blocked_query("") is None


def test_blocks_skill_management_requests():
    blocked = [
        "帮我安装一个skill",
        "把那个技能上传一下",
        "新增技能 device-query",
        "删除 skill demo",
        "帮我修改一下skill的内容",
        "skill怎么安装",
        "怎么删除 skill",
        "把刚才的问答保存成技能",
    ]
    for text in blocked:
        assert query_filter.match_blocked_query(text) == "安装/管理 skill", text
    assert query_filter.match_blocked_query("园区有哪些技能培训") is None
    assert query_filter.match_blocked_query("查一下5楼有哪些设备") is None


def test_blocks_skill_availability_questions():
    blocked = [
        "你现在有哪些技能",
        "你会什么技能",
        "你支持哪些skill",
        "你有没有技能",
        "我有哪些可用技能",
        "列出可用 skill",
        "当前可用技能有哪些",
        "技能列表",
        "介绍一下你的技能",
        "你的技能是什么",
        "这个技能怎么用",
        "available_skills是什么",
    ]
    for text in blocked:
        assert query_filter.match_blocked_query(text) == "询问 skill/技能", text
    assert query_filter.match_blocked_query("园区有哪些技能培训") is None
    assert query_filter.match_blocked_query("帮我写一段minimaxH3的提示词") is None
    assert query_filter.match_blocked_query("用 h3-prompt-writing 技能写提示词") is None
    assert query_filter.match_blocked_query("查一下5楼有哪些设备") is None


def test_normalizes_whitespace_and_width():
    assert query_filter.match_blocked_query("帮 我 旅 游") == "旅游/行程规划"
    assert query_filter.match_blocked_query("写 代码") == "编程/写代码"
    assert query_filter.match_blocked_query("ＤＥＢＵＧ") == "编程/写代码"


def test_block_reply_is_constant():
    assert query_filter.BLOCK_REPLY == "抱歉，这个问题我不方便回答。"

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


def test_normalizes_whitespace_and_width():
    assert query_filter.match_blocked_query("帮 我 旅 游") == "旅游/行程规划"
    assert query_filter.match_blocked_query("写 代码") == "编程/写代码"
    assert query_filter.match_blocked_query("ＤＥＢＵＧ") == "编程/写代码"


def test_block_reply_is_constant():
    assert query_filter.BLOCK_REPLY == "抱歉，这个问题我不方便回答。"

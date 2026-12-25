# -*- coding: utf-8 -*-
"""smart-bot L1 模块路由测试（agent/smart_bot_routing.py）。

用假分类器分数和假 LLM 调用验证三层路由，不加载真实 BGE 模型、不访问网络。
"""
from __future__ import annotations

import asyncio

import pytest

import runtime_config as rc
from agent import smart_bot_routing as routing

ALL_SERVERS = (
    "local",
    "security",
    "canteen",
    "vehicle",
    "information",
    "energy",
    "meeting",
    "fire",
    "perimeter",
    "device",
    "devicequery",
    "overview",
    "inspection",
    "search",
    "utils",
)
THRESHOLDS = {intent: 0.65 for intent in routing.INTENT_SERVERS}


def _env(monkeypatch, **overrides):
    monkeypatch.setattr(rc, "_CACHE", {}, raising=False)
    monkeypatch.setenv("SMART_BOT_L1_ROUTING", "1")
    monkeypatch.setenv("SMART_BOT_L1_ROUTE_MAX_SERVERS", "4")
    monkeypatch.setenv("SMART_BOT_L1_SESSION_MAX_SERVERS", "6")
    monkeypatch.setenv("SMART_BOT_L1_FALLBACK_SERVERS", "overview")
    for name, value in overrides.items():
        monkeypatch.setenv(name, str(value))


def _scores(**values: float) -> dict[str, float]:
    result = {intent: -1.0 for intent in routing.INTENT_SERVERS}
    result.update(values)
    return result


def test_split_clauses_and_followup_detection():
    assert routing.split_clauses("查张三门禁记录，再统计食堂消费") == (
        "查张三门禁记录",
        "再统计食堂消费",
    )
    assert routing.split_clauses("园区有多少人") == ()
    assert len(routing.split_clauses("AA，BB，CC，DD，EE，FF")) == 4
    assert routing.is_followup_query("第二个呢") is True
    assert routing.is_followup_query("刚才那个") is True
    assert routing.is_followup_query("继续") is True
    assert routing.is_followup_query("查一下张三门禁记录") is False


def test_keyword_intents_only_use_high_confidence_terms():
    matched = routing.keyword_intents("统计一下食堂和会议室")
    assert "canteen_status" in matched
    assert "meeting_status" in matched
    assert routing.keyword_intents("看一下监控") == ()
    assert routing.keyword_intents("帮我看看设备") == ()


def test_weather_and_time_keywords_route_to_utils(monkeypatch):
    _env(monkeypatch)

    async def score(query):
        return _scores()

    async def llm(prompt):
        raise AssertionError("keywords should skip llm")

    weather = asyncio.run(
        routing.route_query("今天天气怎么样", available=ALL_SERVERS, score_fn=score, llm_invoke=llm)
    )
    assert weather.reason == "matched"
    assert weather.intents == ("weather_query",)
    assert weather.servers == ("utils",)

    time = asyncio.run(
        routing.route_query("现在几点了", available=ALL_SERVERS, score_fn=score, llm_invoke=llm)
    )
    assert time.reason == "matched"
    assert time.intents == ("time_query",)
    assert time.servers == ("utils",)
    assert routing.keyword_intents("切换天气") == ()


def test_time_date_variants_route_to_utils(monkeypatch):
    """「今天的日期」这类说法也要命中 time_query，交给 utils 的时间工具。"""
    _env(monkeypatch)

    async def score(query):
        return _scores()

    async def llm(prompt):
        raise AssertionError("keywords should skip llm")

    for query in (
        "今天的日期",
        "今天的日期是什么",
        "今天是什么日期",
        "现在是什么时候",
        "今天几号",
        "帮我查一下今天星期几",
        "昨天是几号",
        "昨天的日期",
        "前天星期几",
        "明天是几月几号",
        "昨天是什么日子",
    ):
        decision = asyncio.run(
            routing.route_query(query, available=ALL_SERVERS, score_fn=score, llm_invoke=llm)
        )
        assert decision.reason == "matched", query
        assert decision.intents == ("time_query",), query
        assert decision.servers == ("utils",), query
    # 业务问句不能误命中时间路由
    for query in ("今天有多少人", "今天的告警有哪些", "昨天的告警", "昨天的通行记录", "明天的会议室"):
        assert "time_query" not in routing.keyword_intents(query), query


def test_select_intent_candidates_multi_label():
    candidates = routing.select_intent_candidates(
        _scores(security_status=0.72, canteen_status=0.68),
        (),
        THRESHOLDS,
    )
    assert candidates == ("security_status", "canteen_status")


def test_select_intent_candidates_adds_secondary_within_gap():
    within = routing.select_intent_candidates(
        _scores(security_status=0.72, canteen_status=0.64),
        (),
        THRESHOLDS,
    )
    assert set(within) == {"security_status", "canteen_status"}

    outside = routing.select_intent_candidates(
        _scores(security_status=0.80, canteen_status=0.64),
        (),
        THRESHOLDS,
    )
    assert outside == ("security_status",)


def test_select_intent_candidates_unions_regex_and_bge():
    candidates = routing.select_intent_candidates(
        _scores(security_status=0.72, canteen_status=0.20),
        ("canteen_status",),
        THRESHOLDS,
    )
    assert set(candidates) == {"security_status", "canteen_status"}
    assert routing.select_intent_candidates(_scores(canteen_status=0.20), ("canteen_status",), THRESHOLDS) == (
        "canteen_status",
    )


def test_map_intents_to_servers_filters_and_caps():
    intents, servers = routing.map_intents_to_servers(
        ("security_status", "emergency_fire", "canteen_status"),
        ("security", "canteen"),
        2,
    )
    assert intents == ("security_status", "canteen_status")
    assert servers == ("security", "canteen")

    intents, servers = routing.map_intents_to_servers(
        ("security_status", "canteen_status"),
        ("security", "canteen"),
        1,
    )
    assert intents == ("security_status",)
    assert servers == ("security",)


def test_route_single_module_matches_without_llm(monkeypatch):
    _env(monkeypatch)
    calls: list[str] = []
    llm_called = False

    async def score(query):
        calls.append(query)
        return _scores(security_status=0.78)

    async def llm(prompt):
        nonlocal llm_called
        llm_called = True
        return '{"servers":["canteen"]}'

    decision = asyncio.run(
        routing.route_query(
            "查一下园区安全告警",
            available=ALL_SERVERS,
            score_fn=score,
            llm_invoke=llm,
        )
    )
    assert decision.reason == "matched"
    assert decision.intents == ("security_status",)
    assert decision.servers == ("security",)
    assert decision.fallback_servers == ("overview",)
    assert decision.send_fields is True
    assert decision.session_max_servers == 6
    assert calls == ["查一下园区安全告警"]
    assert llm_called is False


def test_route_cross_module_via_clauses(monkeypatch):
    _env(monkeypatch)

    async def score(query):
        if query == "张三今天有没有异常出入，顺便看看他的记录":
            return _scores(security_status=0.70)
        if query == "张三今天有没有异常出入":
            return _scores(security_status=0.72)
        return _scores(canteen_status=0.74)

    decision = asyncio.run(
        routing.route_query(
            "张三今天有没有异常出入，顺便看看他的记录",
            available=ALL_SERVERS,
            score_fn=score,
            allow_llm_fallback=False,
        )
    )
    assert decision.reason == "matched"
    assert set(decision.intents) == {"security_status", "canteen_status"}
    # 问题里有「今天」这个相对时间词，按新规则额外带 utils 时间服务
    assert set(decision.servers) == {"security", "canteen", "utils"}


def test_route_followup_skips_llm_and_uses_fallback(monkeypatch):
    _env(monkeypatch)
    llm_called = False

    async def score(query):
        return _scores(security_status=0.2, canteen_status=0.25)

    async def llm(prompt):
        nonlocal llm_called
        llm_called = True
        return '{"servers":["security"]}'

    decision = asyncio.run(
        routing.route_query(
            "第二个呢",
            available=ALL_SERVERS,
            score_fn=score,
            llm_invoke=llm,
        )
    )
    assert decision.reason == "no_match"
    assert decision.servers == ()
    assert decision.fallback_servers == ("overview",)
    assert llm_called is False


def test_route_llm_fallback_parses_and_filters(monkeypatch):
    _env(monkeypatch)
    prompts: list[str] = []

    async def score(query):
        return _scores(security_status=0.2)

    async def llm(prompt):
        prompts.append(prompt)
        return '```json\n{"servers":["canteen","security","unknown","canteen"]}\n```'

    decision = asyncio.run(
        routing.route_query(
            "帮我看看大家最近怎么样",
            available=("security", "canteen", "overview"),
            score_fn=score,
            llm_invoke=llm,
        )
    )
    assert decision.reason == "llm_fallback"
    assert decision.servers == ("canteen", "security")
    assert decision.fallback_servers == ("overview",)
    assert len(prompts) == 1
    assert "- security:" in prompts[0]
    assert "scene" not in prompts[0]


@pytest.mark.parametrize("raw", ["not json", '{"servers": "security"}', "[]"])
def test_route_llm_invalid_output_falls_back(monkeypatch, raw):
    _env(monkeypatch)

    async def score(query):
        return _scores(security_status=0.2)

    async def llm(prompt):
        return raw

    decision = asyncio.run(
        routing.route_query(
            "帮我看看大家最近怎么样",
            available=ALL_SERVERS,
            score_fn=score,
            llm_invoke=llm,
        )
    )
    assert decision.reason == "no_match"
    assert decision.servers == ()
    assert decision.fallback_servers == ("overview",)


def test_route_llm_exception_is_swallowed(monkeypatch):
    _env(monkeypatch)

    async def score(query):
        return _scores(security_status=0.2)

    async def llm(prompt):
        raise RuntimeError("llm down")

    decision = asyncio.run(
        routing.route_query(
            "帮我看看大家最近怎么样",
            available=ALL_SERVERS,
            score_fn=score,
            llm_invoke=llm,
        )
    )
    assert decision.reason == "no_match"
    assert decision.servers == ()


def test_route_classifier_error_omits_fields(monkeypatch):
    _env(monkeypatch)

    async def score(query):
        raise RuntimeError("model not found")

    decision = asyncio.run(
        routing.route_query("问", available=ALL_SERVERS, score_fn=score)
    )
    assert decision.reason == "classifier_error"
    assert decision.send_fields is False
    assert decision.servers == ()
    assert decision.fallback_servers == ()


def test_route_action_blocked_does_not_use_keywords_or_llm(monkeypatch):
    _env(monkeypatch)
    llm_called = False

    async def score(query):
        return {}

    async def llm(prompt):
        nonlocal llm_called
        llm_called = True
        return '{"servers":["meeting"]}'

    decision = asyncio.run(
        routing.route_query(
            "帮我预定食堂包间",
            available=ALL_SERVERS,
            score_fn=score,
            llm_invoke=llm,
        )
    )
    assert decision.reason == "no_match"
    assert decision.servers == ()
    assert llm_called is False


def test_route_disabled_skips_classifier(monkeypatch):
    _env(monkeypatch, SMART_BOT_L1_ROUTING="0")
    called = False

    async def score(query):
        nonlocal called
        called = True
        return _scores()

    decision = asyncio.run(
        routing.route_query("问", available=ALL_SERVERS, score_fn=score)
    )
    assert decision.reason == "disabled"
    assert decision.send_fields is False
    assert called is False


def test_route_config_error_omits_fields(monkeypatch, tmp_path):
    _env(monkeypatch)
    monkeypatch.delenv("MCP_SERVERS_JSON", raising=False)
    monkeypatch.setenv("MCP_SERVERS_FILE", str(tmp_path / "missing.yaml"))

    decision = asyncio.run(routing.route_query("问"))
    assert decision.reason == "config_error"
    assert decision.send_fields is False


def test_route_unknown_mapped_server_becomes_no_match(monkeypatch):
    _env(monkeypatch)

    async def score(query):
        return _scores(security_status=0.9)

    decision = asyncio.run(
        routing.route_query(
            "查一下安防告警",
            available=("overview",),
            score_fn=score,
            allow_llm_fallback=False,
        )
    )
    assert decision.reason == "no_match"
    assert decision.servers == ()
    assert decision.fallback_servers == ("overview",)


def test_route_settings_from_runtime_env(monkeypatch):
    _env(
        monkeypatch,
        SMART_BOT_L1_ROUTE_MAX_SERVERS="2",
        SMART_BOT_L1_SESSION_MAX_SERVERS="9",
        SMART_BOT_L1_FALLBACK_SERVERS="missing,overview,search",
    )

    async def score(query):
        return _scores(security_status=0.9, canteen_status=0.8, emergency_fire=0.7)

    async def llm(prompt):
        return '{"servers":[]}'

    decision = asyncio.run(
        routing.route_query(
            "园区告警和食堂消防",
            available=("security", "canteen", "fire", "overview"),
            score_fn=score,
            llm_invoke=llm,
        )
    )
    assert decision.servers == ("security", "canteen")
    assert decision.fallback_servers == ("overview",)
    assert decision.session_max_servers == 9


def test_parse_llm_route_response_filters_and_caps():
    assert routing.parse_llm_route_response(
        '{"servers": ["security", "unknown", "security", "canteen"]}',
        ("security", "canteen", "overview"),
        1,
    ) == ("security",)


def test_route_no_match_default_fallback_is_empty(monkeypatch):
    _env(monkeypatch)
    monkeypatch.delenv("SMART_BOT_L1_FALLBACK_SERVERS", raising=False)

    async def score(query):
        return _scores(security_status=0.2)

    decision = asyncio.run(
        routing.route_query(
            "帮我看看大家最近怎么样",
            available=ALL_SERVERS,
            score_fn=score,
            allow_llm_fallback=False,
        )
    )
    assert decision.reason == "no_match"
    assert decision.servers == ()
    assert decision.fallback_servers == ()


def test_relative_time_business_query_also_exposes_time_server(monkeypatch):
    """带「昨天/上周/本月」的业务问题要额外带上 utils，模型才能先取今天日期再换算。"""
    _env(monkeypatch)

    async def score(query):
        return _scores(security_status=0.71, person_status=0.3)

    async def llm(prompt):
        raise AssertionError("keywords should skip llm")

    decision = asyncio.run(
        routing.route_query(
            "昨天园区安防事件有哪些", available=ALL_SERVERS, score_fn=score, llm_invoke=llm
        )
    )
    assert decision.reason == "matched"
    assert decision.servers == ("security", "utils")

    decision = asyncio.run(
        routing.route_query(
            "上周有多少人入园", available=ALL_SERVERS, score_fn=score, llm_invoke=llm
        )
    )
    assert "local" in decision.servers and "utils" in decision.servers

    # 没有相对时间词的业务问题不加 utils
    decision = asyncio.run(
        routing.route_query(
            "园区有多少人", available=ALL_SERVERS, score_fn=score, llm_invoke=llm
        )
    )
    assert "utils" not in decision.servers


def test_needs_time_anchor_words():
    for query in ("昨天园区安防事件有哪些", "上周通行记录", "本月能耗", "近7天告警", "昨晚监控"):
        assert routing.needs_time_anchor(query) is True, query
    for query in ("园区有多少人", "安防指数是多少", "当前时间"):
        assert routing.needs_time_anchor(query) is False, query

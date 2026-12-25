# -*- coding: utf-8 -*-
"""意图调用埋点：`t_intent_call` 的写入、来源解析与只读统计接口。

这些用例直接调函数，不起 HTTP 服务（与 `test_admin_auth.py` 同一模式）。
数据库一律指向 tmp_path，绝不动仓库里的 `memory_store.db`。
"""
from __future__ import annotations

import asyncio
import sqlite3

import pytest

from agent.loop.domains._generic import QueryDomain, build_from
from agent.loop.executor import Executor
from agent.loop.pipeline import ChatPipeline, Session
from agent.loop.registry import DomainSpec, ToolRegistry
from agent.loop.router import RoutePlan
from agent.loop.types import ToolOutcome, ToolSpec, ToolTimeoutError, tool_schema
from memory import intent_usage_store


# ============================================================
# 工具与身份准备
# ============================================================

@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """把意图表指到临时库，并重置建表标记。"""
    path = tmp_path / "intent.db"
    monkeypatch.setattr(intent_usage_store, "MEMORY_STORE_PATH_SQLITE", str(path))
    monkeypatch.setattr(intent_usage_store, "_ready", False)
    return path


@pytest.fixture
def turn_identity():
    """模拟 WebSocket 入口的 set_turn()，用例结束后还原 contextvar。"""
    from memory.token_usage_store import _turn

    token = _turn.set(
        {"request_id": "req-1", "session_id": "sess-1", "user_id": "user-1"}
    )
    yield
    _turn.reset(token)


def _rows(path) -> list[dict]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM t_intent_call")]
    finally:
        conn.close()


def _tool(**kwargs) -> ToolSpec:
    async def execute(args):
        return ToolOutcome("ok")

    return ToolSpec(
        name=kwargs.pop("name", "person_status__query"),
        description="",
        parameters=tool_schema({"query": {"type": "string"}}, ["query"]),
        execute=execute,
        **kwargs,
    )


# ============================================================
# describe_intent：域与小模块的来源
# ============================================================

def test_describe_intent_uses_declared_domain_and_resolver():
    spec = _tool(
        domain="person_status",
        query_type_of=lambda args: "realtime" if "现在" in args.get("query", "") else "count",
    )

    assert spec.describe_intent({"query": "现在园区多少人"}) == ("person_status", "realtime")
    assert spec.describe_intent({"query": "今天进出"}) == ("person_status", "count")


def test_describe_intent_falls_back_to_tool_name():
    spec = _tool(name="device_query__list")

    assert spec.describe_intent({"query": "门禁"}) == ("device_query", "list")


def test_generic_domain_marks_timeout_outcome():
    """大屏的超时率依赖 ToolOutcome.timed_out；MCP 超时在域内部被吞掉，必须在这里标。"""
    cfg = QueryDomain(
        name="demo",
        server="demo",
        description="演示域",
        tool_name="demo__query",
        tool_description="",
        extract_slots=lambda _q: {"query_type": "basic"},
        tool_map={"basic": "demo:basic"},
        default_type="basic",
    )

    class _TimeoutBox:
        async def call(self, *args, **kwargs):
            raise ToolTimeoutError("接口超时")

    spec = build_from(cfg, _TimeoutBox()).tools[0]
    outcome = asyncio.run(spec.execute({"query": "随便问一句"}))

    assert outcome.is_error is True
    assert outcome.timed_out is True


def test_describe_intent_never_raises():
    def broken(_args):
        raise RuntimeError("slots 解析炸了")

    spec = _tool(name="security_status__query", domain="security_status", query_type_of=broken)

    assert spec.describe_intent({"query": "x"}) == ("security_status", "query")


# ============================================================
# 写库
# ============================================================

def test_record_intent_call_writes_identity(temp_db, turn_identity):
    assert intent_usage_store.record_intent_call(
        level="L1",
        domain="person_status",
        query_type="realtime",
        tool="person_status__query",
        total_ms=120,
        status="ok",
    )

    rows = _rows(temp_db)
    assert len(rows) == 1
    row = rows[0]
    assert row["request_id"] == "req-1"
    assert row["session_id"] == "sess-1"
    assert row["user_id"] == "user-1"
    assert (row["level"], row["domain"], row["query_type"]) == ("L1", "person_status", "realtime")
    assert row["total_ms"] == 120
    assert row["status"] == "ok"


def test_record_intent_call_skips_without_turn_context(temp_db):
    """CLI / 单测没有 request_id，不往业务库里写。"""
    assert intent_usage_store.record_intent_call(
        level="L2", domain="device_query", query_type="device_query__list", tool="device_query__list"
    ) is False
    assert not temp_db.exists()


# ============================================================
# L1 直连真的会写一行
# ============================================================

class _StaticRouter:
    def __init__(self, plan):
        self.plan = plan

    async def route(self, query, pending=None):
        return self.plan


class _PassthroughComposer:
    async def compose(self, query, tool_text, history=None, on_delta=None):
        return tool_text


def test_l1_pipeline_records_one_intent_call(temp_db, turn_identity):
    registry = ToolRegistry()
    registry.add_domain(
        DomainSpec(
            name="person_status",
            description="",
            tools=[
                _tool(
                    domain="person_status",
                    query_type_of=lambda _args: "realtime",
                )
            ],
        )
    )
    plan = RoutePlan(
        level="L1",
        domain="person_status",
        tool="person_status__query",
        args={"query": "现在园区多少人"},
        query_type="realtime",
        confidence=0.9,
    )
    pipeline = ChatPipeline(
        router=_StaticRouter(plan),
        executor=Executor(registry),
        composer=_PassthroughComposer(),
    )

    result = asyncio.run(pipeline.handle("现在园区多少人", Session()))

    assert result.query_type == "realtime"
    rows = _rows(temp_db)
    assert len(rows) == 1
    assert rows[0]["domain"] == "person_status"
    assert rows[0]["query_type"] == "realtime"
    assert rows[0]["level"] == "L1"


# ============================================================
# 只读统计接口
# ============================================================

def test_intent_endpoint_aggregates(temp_db, turn_identity, monkeypatch):
    from admin_api import intent as intent_api

    monkeypatch.setattr(intent_api, "MEMORY_STORE_PATH_SQLITE", str(temp_db))

    for domain, query_type, status in [
        ("person_status", "realtime", "ok"),
        ("person_status", "flow", "timeout"),
        ("device_query", "device_query__list", "error"),
    ]:
        intent_usage_store.record_intent_call(
            level="L1", domain=domain, query_type=query_type, tool="x",
            total_ms=10, status=status,
        )
    # 场景指令不是业务域，不能进大屏的总数和柱状图
    intent_usage_store.record_intent_call(
        level="L0", domain="scene", query_type="scene_command", tool="scene",
        total_ms=0, status="handoff",
    )

    payload = intent_api.intent_stats("all")
    data = payload["data"]

    assert payload["msg"] == "ok"
    assert data["summary"]["calls"] == 3                 # 不含 scene
    assert data["summary"]["domains"] == 2
    assert data["summary"]["timeouts"] == 1
    assert data["summary"]["timeout_rate"] == round(1 / 3, 4)
    assert data["by_domain"] == [
        {"domain": "person_status", "label": "人员态势", "calls": 2},
        {"domain": "device_query", "label": "设备查询", "calls": 1},
    ]


def test_intent_endpoint_returns_empty_when_table_missing(tmp_path, monkeypatch):
    from admin_api import intent as intent_api

    missing = tmp_path / "nope.db"
    monkeypatch.setattr(intent_api, "MEMORY_STORE_PATH_SQLITE", str(missing))

    payload = intent_api.intent_stats("today")

    assert payload["data"]["summary"]["calls"] == 0
    assert payload["data"]["by_domain"] == []

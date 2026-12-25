# -*- coding: utf-8 -*-
"""动态配置「实际生效方式」回归（T54）。

runtime_config.reload() 会把覆盖值回写 os.environ；这里验证会话/缓存/超时这几项
真的是在**使用时**读配置（下一轮生效），而不是模块导入时读成了常量。
"""
from __future__ import annotations

import time

import pytest

import runtime_config as rc
from memory.session_state import IntentState, SessionStateManager


@pytest.fixture(autouse=True)
def _clean_runtime_config_cache(monkeypatch):
    monkeypatch.setattr(rc, "_CACHE", {}, raising=False)


def test_session_state_default_timeout_follows_runtime_config(monkeypatch):
    monkeypatch.setenv("SESSION_TTL_SECONDS", "60")
    manager = SessionStateManager()  # 不传 timeout = 每次读运行时配置
    manager.set("u1", "s1", IntentState(module="person_status"))
    assert manager.get("u1", "s1") is not None

    monkeypatch.setenv("SESSION_TTL_SECONDS", "0.05")
    time.sleep(0.12)
    assert manager.get("u1", "s1") is None


def test_session_state_explicit_timeout_still_wins(monkeypatch):
    monkeypatch.setenv("SESSION_TTL_SECONDS", "60")
    manager = SessionStateManager(timeout=0.05)
    manager.set("u1", "s1", IntentState(module="person_status"))
    time.sleep(0.12)
    assert manager.get("u1", "s1") is None


def test_ws_bridge_session_ttl_follows_runtime_config(monkeypatch):
    from agent.loop import ws_bridge

    monkeypatch.setenv("SESSION_TTL_SECONDS", "120")
    assert ws_bridge._session_ttl() == 120.0
    monkeypatch.setenv("SESSION_TTL_SECONDS", "30")
    assert ws_bridge._session_ttl() == 30.0


def test_device_cache_ttl_follows_runtime_config(monkeypatch):
    from agent.loop.domains import device_query as dq

    monkeypatch.setattr(dq, "_CACHE_TTL", None)
    monkeypatch.setenv("DEVICE_CACHE_TTL", "0")
    assert dq._cache_ttl() == 0.0
    monkeypatch.setenv("DEVICE_CACHE_TTL", "120")
    assert dq._cache_ttl() == 120.0
    monkeypatch.setattr(dq, "_CACHE_TTL", 300.0)  # 测试/手工覆盖仍然优先
    assert dq._cache_ttl() == 300.0


def test_mcp_timeouts_follow_runtime_config(monkeypatch, tmp_path):
    from agent.loop.runtime import McpToolbox

    cfg = tmp_path / "mcp.yaml"
    cfg.write_text("mcp_servers: {}\n", encoding="utf-8")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "30")
    monkeypatch.setenv("MCP_CONNECT_TIMEOUT", "12")
    box = McpToolbox(yaml_path=str(cfg))
    assert box.timeout == 30.0
    assert box.connect_timeout == 12.0
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "8")
    assert box.timeout == 8.0

    explicit = McpToolbox(yaml_path=str(cfg), timeout=2.5, connect_timeout=1.5)
    assert explicit.timeout == 2.5
    assert explicit.connect_timeout == 1.5


def test_loop_tool_timeout_follows_runtime_config(monkeypatch):
    from agent.loop.agent import LoopAgent
    from agent.loop.executor import Executor
    from agent.loop.registry import ToolRegistry

    registry = ToolRegistry()
    monkeypatch.setenv("LOOP_TOOL_TIMEOUT", "17")
    executor = Executor(registry)
    agent = LoopAgent(client=object(), model="m", registry=registry)
    assert executor.timeout == 17.0
    assert agent.tool_timeout == 17.0

    monkeypatch.setenv("LOOP_TOOL_TIMEOUT", "45")
    assert executor.timeout == 45.0
    assert agent.tool_timeout == 45.0

    assert Executor(registry, timeout=3).timeout == 3.0
    assert LoopAgent(client=object(), model="m", registry=registry, tool_timeout=4).tool_timeout == 4.0


def test_prompt_budget_and_loop_agent_context_budget_follow_runtime_config(monkeypatch):
    from agent.loop.agent import LoopAgent
    from agent.loop.composer import prompt_budget
    from agent.loop.registry import ToolRegistry

    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "30000")
    agent = LoopAgent(client=object(), model="m", registry=ToolRegistry())
    assert prompt_budget() == 30000
    assert agent.context_budget == 30000

    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "45333")
    assert prompt_budget() == 45333
    assert agent.context_budget == 45333
    assert LoopAgent(client=object(), model="m", registry=ToolRegistry(), context_budget=5000).context_budget == 5000


def test_chat_retention_days_follows_runtime_config(monkeypatch, tmp_path):
    from memory.chat_store import ChatStore

    monkeypatch.setenv("CHAT_RETENTION_DAYS", "7")
    store = ChatStore(path=str(tmp_path / "retention.db"))
    assert store.retention_days == 7
    monkeypatch.setenv("CHAT_RETENTION_DAYS", "0")
    assert store.retention_days == 0
    assert ChatStore(path=str(tmp_path / "retention2.db"), retention_days=3).retention_days == 3


def test_chat_history_messages_follows_runtime_config(monkeypatch, tmp_path):
    from memory.chat_store import ChatStore

    monkeypatch.setenv("CHAT_HISTORY_MESSAGES", "8")
    store = ChatStore(path=str(tmp_path / "chat.db"))
    assert store.history_messages == 8
    monkeypatch.setenv("CHAT_HISTORY_MESSAGES", "16")
    assert store.history_messages == 16
    assert ChatStore(path=str(tmp_path / "chat2.db"), history_messages=4).history_messages == 4


def test_loop_discover_switch_follows_runtime_config(monkeypatch):
    from agent.loop.discover import discover_enabled

    monkeypatch.setenv("LOOP_DISCOVER", "0")
    assert discover_enabled() is False
    monkeypatch.setenv("LOOP_DISCOVER", "1")
    assert discover_enabled() is True


def test_conn_sample_interval_follows_runtime_config(monkeypatch):
    from utils import connection_manager as cm

    monkeypatch.setenv("CONN_SAMPLE_INTERVAL", "120")
    assert cm._sample_interval() == 120.0
    monkeypatch.setenv("CONN_SAMPLE_INTERVAL", "5")  # 低于下限按 10 处理
    assert cm._sample_interval() == 10.0


def test_token_usage_stream_options_follow_runtime_config(monkeypatch):
    from agent.loop.usage_client import _stream_options_enabled

    monkeypatch.setenv("TOKEN_USAGE_STREAM_OPTIONS", "0")
    assert _stream_options_enabled() is False
    monkeypatch.setenv("TOKEN_USAGE_STREAM_OPTIONS", "1")
    assert _stream_options_enabled() is True


def test_topology_probe_settings_follow_runtime_config(monkeypatch):
    from utils import topology_probe as probe

    monkeypatch.setenv("TOPOLOGY_PROBE_ENABLED", "0")
    assert probe.probe_enabled() is False
    monkeypatch.setenv("TOPOLOGY_PROBE_ENABLED", "1")
    assert probe.probe_enabled() is True

    monkeypatch.setenv("TOPOLOGY_PROBE_INTERVAL", "30")
    assert probe.probe_interval() == 30.0

    monkeypatch.setenv("TOPOLOGY_PLATFORM_URL", "http://platform.test/ping")
    assert probe.platform_url() == "http://platform.test/ping"
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "http://fe.test/")
    assert probe.frontend_url() == "http://fe.test/"
    monkeypatch.setenv("TOPOLOGY_SIDECAR_URL", "http://sidecar.test/")
    assert probe._sidecar_url() == "http://sidecar.test/"
    monkeypatch.setenv("TOPOLOGY_AGENT_URL", "http://127.0.0.1:9999/admin/api/ping")
    assert probe._agent_candidates() == ["http://127.0.0.1:9999/admin/api/ping"]

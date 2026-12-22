# -*- coding: utf-8 -*-
"""Agent 后端开关（agent/backend.py）：默认 python，AGENT_BACKEND=smart-bot 切到 SMART_BOT agent 服务。"""
from __future__ import annotations

import runtime_config as rc
from agent import backend


def _isolate(monkeypatch):
    """清掉配置中心缓存与环境变量，避免测试之间互相影响。"""
    monkeypatch.setattr(rc, "_CACHE", {}, raising=False)
    monkeypatch.delenv("AGENT_BACKEND", raising=False)
    monkeypatch.delenv("SMART_BOT_AGENT_URL", raising=False)
    monkeypatch.delenv("LOOP_DISCOVER", raising=False)


def test_default_backend_is_python(monkeypatch):
    _isolate(monkeypatch)
    assert backend.active_backend() == "python"
    assert backend.is_smart_bot_backend() is False
    assert "agent/loop" in backend.describe()


def test_env_switch_to_pi(monkeypatch):
    _isolate(monkeypatch)
    monkeypatch.setenv("AGENT_BACKEND", " SMART-BOT ")
    assert backend.active_backend() == "smart-bot"
    assert backend.is_smart_bot_backend() is True


def test_unknown_value_falls_back_to_python(monkeypatch):
    _isolate(monkeypatch)
    monkeypatch.setenv("AGENT_BACKEND", "node")
    assert backend.active_backend() == "python"


def test_runtime_override_wins_over_env(monkeypatch):
    _isolate(monkeypatch)
    monkeypatch.setenv("AGENT_BACKEND", "python")
    monkeypatch.setattr(rc, "_CACHE", {"AGENT_BACKEND": "smart-bot"}, raising=False)
    assert backend.should_warm_python_discovery() is False
    assert backend.is_smart_bot_backend() is True

def test_warm_discovery_disabled_for_smart_bot(monkeypatch):
    _isolate(monkeypatch)
    monkeypatch.setenv("AGENT_BACKEND", "smart-bot")
    monkeypatch.setenv("LOOP_DISCOVER", "1")
    assert backend.should_warm_python_discovery() is False


def test_warm_discovery_follows_loop_discover_for_python(monkeypatch):
    _isolate(monkeypatch)
    monkeypatch.delenv("LOOP_DISCOVER", raising=False)
    assert backend.should_warm_python_discovery() is True
    monkeypatch.setenv("LOOP_DISCOVER", "0")
    assert backend.should_warm_python_discovery() is False
    monkeypatch.setenv("LOOP_DISCOVER", "FALSE")
    assert backend.should_warm_python_discovery() is False


def test_runtime_override_smart_bot_disables_warm_discovery(monkeypatch):
    _isolate(monkeypatch)
    monkeypatch.setenv("AGENT_BACKEND", "python")
    monkeypatch.setattr(rc, "_CACHE", {"AGENT_BACKEND": "smart-bot"}, raising=False)
    assert backend.should_warm_python_discovery() is False
    assert backend.is_smart_bot_backend() is True

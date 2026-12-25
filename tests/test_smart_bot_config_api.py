# -*- coding: utf-8 -*-
"""smart-bot 配置拉取接口测试（agent/smart_bot_config_api.py）。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import smart_bot_config_api as api


def _client():
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app)


def test_is_authorized_with_configured_token():
    assert api.is_authorized("10.0.0.5", "secret", "secret") is True
    assert api.is_authorized("127.0.0.1", "wrong", "secret") is False
    assert api.is_authorized("127.0.0.1", None, "secret") is False


def test_is_authorized_without_token_allows_loopback_only():
    assert api.is_authorized("127.0.0.1", None, "") is True
    assert api.is_authorized("::1", None, None) is True
    assert api.is_authorized("10.0.0.5", None, "") is False


def test_endpoint_requires_token_when_configured(monkeypatch):
    monkeypatch.setenv(api.TOKEN_ENV, "shared-secret")
    monkeypatch.setattr(api, "build_agent_config", lambda: {"llm": {}, "mcp_servers": {}})
    client = _client()

    assert client.get("/internal/smart-bot/config").status_code == 403
    assert (
        client.get("/internal/smart-bot/config", headers={api.TOKEN_HEADER: "wrong"}).status_code
        == 403
    )
    ok = client.get("/internal/smart-bot/config", headers={api.TOKEN_HEADER: "shared-secret"})
    assert ok.status_code == 200
    assert ok.json() == {"llm": {}, "mcp_servers": {}}


def test_endpoint_rejects_non_loopback_without_token(monkeypatch):
    monkeypatch.delenv(api.TOKEN_ENV, raising=False)
    monkeypatch.setattr(api, "build_agent_config", lambda: {"llm": {}, "mcp_servers": {}})
    client = _client()
    # TestClient 的来源 host 是 "testclient"，不是回环地址
    assert client.get("/internal/smart-bot/config").status_code == 403


def test_endpoint_returns_503_when_config_generation_fails(monkeypatch):
    monkeypatch.setattr(api, "is_authorized", lambda *args: True)

    def boom():
        raise api.SmartBotConfigError("缺少 LLM_API_KEY")

    monkeypatch.setattr(api, "build_agent_config", boom)
    response = _client().get("/internal/smart-bot/config")
    assert response.status_code == 503
    assert "LLM_API_KEY" in response.json()["detail"]


def test_dispatched_config_logged_only_when_changed(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(api, "_last_digest", None)
    payload = {
        "llm": {"model": "deepseek-flash", "base_url": "https://x", "api_key": "sk-x", "max_tokens": 8192, "context_window": 128000},
        "mcp_servers": {"b": {}, "a": {}},
        "skills": [],
        "system_prompt": "提示词",
        "runtime": {"session_ttl_seconds": 60, "mcp_startup_wait_ms": 1000, "compaction": {"reserve_tokens": 10, "keep_recent_tokens": 20}},
    }
    with caplog.at_level(logging.INFO):
        api._log_dispatched(payload)
        api._log_dispatched(payload)
        api._log_dispatched({**payload, "llm": {**payload["llm"], "max_tokens": 4096}})
    lines = [r.message for r in caplog.records if "下发配置已变化" in r.message]
    assert len(lines) == 2
    assert "max_tokens=8192 context_window=128000" in lines[0]
    assert "mcp_servers=2[a,b]" in lines[0]
    assert "session_ttl=60" in lines[0] and "reserve=10, keep_recent=20" in lines[0]
    assert "sk-x" not in lines[0]
    assert "max_tokens=4096" in lines[1]

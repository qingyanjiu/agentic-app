# -*- coding: utf-8 -*-
"""配置中心 HTTP 接口：保存带客户端 IP、变更记录可查。"""
from __future__ import annotations

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin_api import config as config_api
from memory import runtime_config_store as store
import runtime_config as rc


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """临时库 + 干净内存缓存 + teardown 还原 os.environ。"""
    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(tmp_path / "cfg.db"))
    store.reset_for_tests()
    rc.reset_for_tests()
    saved = {spec.name: os.environ.get(spec.name) for spec in rc.SPECS}
    yield
    rc.reset_for_tests()
    store.reset_for_tests()
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(config_api.router)
    return TestClient(app)


def test_save_records_forwarded_client_and_logs_endpoint_reads_it(cfg, monkeypatch):
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-token")
    monkeypatch.delenv("ADMIN_API_TOKEN", raising=False)
    headers = {"X-Config-Token": "cfg-token", "X-Forwarded-For": "203.0.113.7, 10.0.0.1"}
    client = _client()

    saved = client.put("/admin/api/config", json={"KB_TOP_K": "8"}, headers=headers)
    assert saved.status_code == 200

    response = client.get("/admin/api/config/logs?key=KB_TOP_K", headers=headers)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["count"] == 1
    row = data["items"][0]
    assert row["name"] == "KB_TOP_K"
    assert row["old_value"] == "∅" and row["new_value"] == "8"
    assert row["action"] == "set"
    assert row["client"] == "203.0.113.7"

    cleared = client.delete("/admin/api/config/KB_TOP_K", headers=headers)
    assert cleared.status_code == 200
    rows = client.get("/admin/api/config/logs?limit=10", headers=headers).json()["data"]["items"]
    assert rows[0]["action"] == "clear"


def test_logs_endpoint_requires_config_token(cfg, monkeypatch):
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-token")
    client = _client()
    assert client.get("/admin/api/config/logs").status_code == 401


def test_config_endpoint_exposes_backend_and_filters_by_it(cfg, monkeypatch):
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-token")
    monkeypatch.delenv("ADMIN_API_TOKEN", raising=False)
    headers = {"X-Config-Token": "cfg-token"}
    client = _client()

    def keys_of(payload):
        keys = {item["key"] for group in payload["groups"] for item in group["items"]}
        pinned = payload.get("pinned")
        if pinned:
            keys |= {item["key"] for item in pinned["items"]}
        return keys

    python_view = client.get("/admin/api/config", headers=headers).json()["data"]
    assert python_view["backend"] == "python"
    # 总开关置顶返回，不在任何分组里
    assert [item["key"] for item in python_view["pinned"]["items"]] == ["AGENT_BACKEND"]
    assert all(
        item["key"] != "AGENT_BACKEND"
        for group in python_view["groups"]
        for item in group["items"]
    )
    assert "LOOP_PROMPT_BUDGET" in keys_of(python_view)
    assert "SMART_BOT_L1_ROUTING" not in keys_of(python_view)
    assert "LLM_CONTEXT_WINDOW" not in keys_of(python_view)

    saved = client.put("/admin/api/config", json={"AGENT_BACKEND": "smart-bot"}, headers=headers)
    assert saved.status_code == 200
    smart_view = client.get("/admin/api/config", headers=headers).json()["data"]
    assert smart_view["backend"] == "smart-bot"
    assert "SMART_BOT_L1_ROUTING" in keys_of(smart_view)
    assert "LLM_CONTEXT_WINDOW" in keys_of(smart_view)
    assert "LOOP_PROMPT_BUDGET" not in keys_of(smart_view)

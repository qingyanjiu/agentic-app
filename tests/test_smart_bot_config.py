# -*- coding: utf-8 -*-
"""smart-bot 统一配置构建测试（agent/smart_bot_config.py）。"""
from __future__ import annotations
import logging
import os

import pytest

import runtime_config as rc
from agent import smart_bot_config as cfg


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(rc, "_CACHE", {}, raising=False)
    monkeypatch.setenv("LLM_TYPE", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MAX_TOKENS", "4096")
    monkeypatch.setenv("LLM_CONTEXT_WINDOW", "64000")
    monkeypatch.setenv("SMART_BOT_SESSION_TTL_SECONDS", "900")
    monkeypatch.setenv("SMART_BOT_MCP_STARTUP_WAIT_MS", "5000")
    monkeypatch.setenv("SMART_BOT_COMPACTION_RESERVE_TOKENS", "8192")
    monkeypatch.setenv("SMART_BOT_COMPACTION_KEEP_RECENT_TOKENS", "12000")
    monkeypatch.setenv("MCP_BASE_URL", "http://127.0.0.1:2223/mcp")
    monkeypatch.setenv("MCP_API_KEY", "test-mcp-key")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "15")
    monkeypatch.delenv("SMART_BOT_MCP_SERVERS", raising=False)
    monkeypatch.delenv("MCP_SERVERS_JSON", raising=False)
    monkeypatch.delenv("MCP_SERVERS_FILE", raising=False)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("你是测试助手。", encoding="utf-8")
    monkeypatch.setenv("SMART_BOT_SYSTEM_PROMPT_FILE", str(prompt))
    monkeypatch.setattr(cfg.smart_bot_skill_store, "config_skills", lambda: [])
    monkeypatch.setattr(cfg, "_LAST_GOOD_SKILLS", None)


def test_build_agent_config_uses_same_llm_mcp_and_prompt_sources(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SMART_BOT_MCP_SERVERS", "local")
    config = cfg.build_agent_config()

    assert config["llm"] == {
        "base_url": "https://llm.test/v1",
        "model": "test-model",
        "api_key": "test-key",
        "max_tokens": 4096,
        "context_window": 64000,
    }
    assert config["runtime"] == {
        "session_ttl_seconds": 900,
        "mcp_startup_wait_ms": 5000,
        "compaction": {"reserve_tokens": 8192, "keep_recent_tokens": 12000},
    }
    assert config["system_prompt"] == "你是测试助手。"
    assert config["mcp_servers"] == {
        "local": {
            "url": "http://127.0.0.1:2223/mcp/personStatus",
            "headers": {"Authorization": "Bearer test-mcp-key"},
            "timeout": 15.0,
            "forward_user_token": True,
        }
    }


def test_mcp_servers_exclude_direct_client_scene_and_knowledge(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    servers = cfg.build_agent_config()["mcp_servers"]
    assert "scene" not in servers
    assert "knowledge" not in servers
    assert "local" in servers
    assert "devicequery" in servers
    assert servers["search"] == {
        "command": "uvx",
        "args": ["--from", "free-search-mcp==1.0.1", "free-search-mcp"],
        "env": {},
        "timeout": 15.0,
    }
    for entry in servers.values():
        url = entry.get("url")
        if not url:
            continue
        assert url.startswith("http://127.0.0.1:2223/mcp/")
        assert entry["headers"]["Authorization"] == "Bearer test-mcp-key"


def test_mcp_call_timeout_is_pushed(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SMART_BOT_MCP_SERVERS", "local")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "12.5")
    assert cfg.build_agent_config()["mcp_servers"]["local"]["timeout"] == 12.5


def test_unknown_mcp_server_in_filter_is_rejected(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SMART_BOT_MCP_SERVERS", "local,noSuchServer")
    with pytest.raises(cfg.SmartBotConfigError, match="noSuchServer"):
        cfg.build_agent_config()


def test_rejects_non_openai_llm_type(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("LLM_TYPE", "ollama")
    with pytest.raises(cfg.SmartBotConfigError, match="LLM_TYPE=openai"):
        cfg.build_agent_config()


def test_rejects_missing_llm_api_key(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(cfg.SmartBotConfigError, match="LLM_API_KEY"):
        cfg.build_agent_config()


def test_rejects_missing_or_empty_system_prompt_file(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SMART_BOT_SYSTEM_PROMPT_FILE", str(tmp_path / "missing.md"))
    with pytest.raises(cfg.SmartBotConfigError, match="不可读"):
        cfg.build_agent_config()

    empty = tmp_path / "empty.md"
    empty.write_text("   \n", encoding="utf-8")
    monkeypatch.setenv("SMART_BOT_SYSTEM_PROMPT_FILE", str(empty))
    with pytest.raises(cfg.SmartBotConfigError, match="为空"):
        cfg.build_agent_config()


def test_default_prompt_file_exists():
    """默认提示词（config/smart_bot_prompt.md）随仓库提供，可直接使用。"""
    assert os.path.isfile(cfg.DEFAULT_SYSTEM_PROMPT_FILE)


def test_runtime_prompt_overrides_file(monkeypatch, tmp_path):
    """数据库运行时配置 SMART_BOT_SYSTEM_PROMPT 优先于提示词文件。"""
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(rc, "_CACHE", {"SMART_BOT_SYSTEM_PROMPT": "数据库提示词。"}, raising=False)
    assert cfg.build_agent_config()["system_prompt"] == "数据库提示词。"


def test_runtime_mcp_whitelist_overrides_env(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SMART_BOT_MCP_SERVERS", "local,devicequery")
    monkeypatch.setattr(rc, "_CACHE", {"SMART_BOT_MCP_SERVERS": "devicequery"}, raising=False)
    servers = cfg.build_agent_config()["mcp_servers"]
    assert list(servers) == ["devicequery"]


def test_mcp_servers_json_drives_smart_bot_config(monkeypatch, tmp_path):
    """运行时配置 MCP_SERVERS_JSON 决定下发给 smart-bot 的 MCP 列表。"""
    import json

    _isolate(monkeypatch, tmp_path)
    monkeypatch.delenv("SMART_BOT_MCP_SERVERS", raising=False)
    monkeypatch.setenv(
        "MCP_SERVERS_JSON",
        json.dumps(
            {
                "mcp_servers": {
                    "local": {"url": "/personStatus"},
                    "scene": {"url": "/scene", "direct_client": True},
                }
            }
        ),
    )
    servers = cfg.build_agent_config()["mcp_servers"]
    assert list(servers) == ["local"]
    assert servers["local"]["url"] == "http://127.0.0.1:2223/mcp/personStatus"
    assert servers["local"]["headers"]["Authorization"] == "Bearer test-mcp-key"


def test_mcp_servers_file_env_selects_file(monkeypatch, tmp_path):
    """MCP_SERVERS_FILE 指向本地 yaml 时，smart-bot 配置读该文件。"""
    _isolate(monkeypatch, tmp_path)
    custom = tmp_path / "mcp.yaml"
    custom.write_text(
        "mcp_servers:\n  custom:\n    url: /custom\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MCP_SERVERS_FILE", str(custom))

    servers = cfg.build_agent_config()["mcp_servers"]

    assert list(servers) == ["custom"]
    assert servers["custom"]["url"] == "http://127.0.0.1:2223/mcp/custom"


def test_stdio_mcp_server_is_passed_to_smart_bot(monkeypatch, tmp_path):
    """stdio MCP（command/args/env）原样生成给 smart-bot，不要求 url。"""
    _isolate(monkeypatch, tmp_path)
    custom = tmp_path / "mcp.yaml"
    custom.write_text(
        "mcp_servers:\n"
        "  search:\n"
        "    transport: stdio\n"
        "    command: uvx\n"
        "    args:\n"
        "      - free-search-mcp\n"
        "    env:\n"
        "      FOO: bar\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MCP_SERVERS_FILE", str(custom))

    servers = cfg.build_agent_config()["mcp_servers"]

    assert servers == {
        "search": {
            "command": "uvx",
            "args": ["free-search-mcp"],
            "env": {"FOO": "bar"},
            "timeout": 15.0,
        }
    }


def test_available_mcp_server_names_matches_filters(monkeypatch, tmp_path):
    """可用模块列表与下发配置同口径：排除 direct_client、遵守白名单。"""
    _isolate(monkeypatch, tmp_path)
    names = cfg.available_mcp_server_names()
    assert "scene" not in names
    assert "knowledge" not in names
    assert "local" in names
    assert "devicequery" in names
    assert "overview" in names

    monkeypatch.setenv("SMART_BOT_MCP_SERVERS", "local,overview")
    assert cfg.available_mcp_server_names() == ("local", "overview")


def test_available_mcp_server_names_uses_runtime_json(monkeypatch, tmp_path):
    import json

    _isolate(monkeypatch, tmp_path)
    monkeypatch.delenv("SMART_BOT_MCP_SERVERS", raising=False)
    monkeypatch.setenv(
        "MCP_SERVERS_JSON",
        json.dumps(
            {
                "mcp_servers": {
                    "local": {"url": "/personStatus"},
                    "scene": {"url": "/scene", "direct_client": True},
                }
            }
        ),
    )
    assert cfg.available_mcp_server_names() == ("local",)


def test_build_agent_config_includes_uploaded_skills(monkeypatch, tmp_path):
    """上传的 agent 级 skill 随配置一起下发给 smart-bot。"""
    _isolate(monkeypatch, tmp_path)
    skills = [
        {
            "name": "device-query-guide",
            "description": "查询设备台账口径",
            "version": 3,
            "revision": "rev-3",
            "files": [
                {
                    "path": "SKILL.md",
                    "content": "---\nname: device-query-guide\ndescription: 查询设备台账口径\n---\n",
                    "encoding": "utf8",
                }
            ],
        }
    ]
    monkeypatch.setattr(cfg.smart_bot_skill_store, "config_skills", lambda: skills)
    assert cfg.build_agent_config()["skills"] == skills


def test_skill_db_failure_falls_back_to_empty_and_keeps_mcp(monkeypatch, tmp_path, caplog):
    """数据库不可用时 skill 降级为空列表，模型和 MCP 配置仍正常生成。"""
    _isolate(monkeypatch, tmp_path)

    def boom():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(cfg.smart_bot_skill_store, "config_skills", boom)
    with caplog.at_level(logging.WARNING):
        config = cfg.build_agent_config()

    assert config["skills"] == []
    assert "local" in config["mcp_servers"]
    assert "读取 skill 配置失败，降级为空列表" in caplog.text


def test_skill_db_failure_uses_last_successful_skills(monkeypatch, tmp_path):
    """运行中数据库故障时沿用上次成功下发的 skills，恢复后更新缓存。"""
    _isolate(monkeypatch, tmp_path)
    skills = [
        {
            "name": "device-query-guide",
            "description": "查询设备台账口径",
            "version": 1,
            "revision": "rev-1",
            "files": [],
        }
    ]
    updated = [{**skills[0], "version": 2, "revision": "rev-2"}]
    responses = [skills, RuntimeError("database unavailable"), updated]

    def config_skills():
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(cfg.smart_bot_skill_store, "config_skills", config_skills)

    assert cfg.build_agent_config()["skills"] == skills
    fallback = cfg.build_agent_config()
    assert fallback["skills"] == skills
    assert "local" in fallback["mcp_servers"]
    assert cfg.build_agent_config()["skills"] == updated

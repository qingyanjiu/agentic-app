# -*- coding: utf-8 -*-
"""运行时配置中心：白名单、校验、内存缓存、回写 os.environ。

不测 HTTP 层（`admin_api/config.py`），只测这一层的语义。
"""
from __future__ import annotations
import logging
import os

import pytest

import runtime_config as rc
from memory import runtime_config_store as store


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """临时库 + 干净的内存缓存 + teardown 还原 os.environ。"""
    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(tmp_path / "cfg.db"))
    store.reset_for_tests()
    rc.reset_for_tests()

    # reload() 会直接改 os.environ，pytest 的 monkeypatch 管不到，
    # 自己记一份原值手动还原。
    saved = {spec.name: os.environ.get(spec.name) for spec in rc.SPECS}

    yield

    rc.reset_for_tests()
    store.reset_for_tests()
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


# ============================================================
# 注册表
# ============================================================

def test_registry_has_expected_items():
    assert len(rc.SPECS) == 53
    # 采样温度按设计固定 0（models/llm.py 的 TEMPERATURE），不作为动态配置
    assert "LLM_TEMPERATURE" not in rc._SPEC_BY_NAME


def test_smart_bot_l1_route_specs_are_configured():
    assert rc._SPEC_BY_NAME["SMART_BOT_L1_ROUTING"].kind == "bool"
    assert rc._SPEC_BY_NAME["SMART_BOT_L1_ROUTING"].default == "1"
    assert rc._SPEC_BY_NAME["SMART_BOT_L1_ROUTE_MAX_SERVERS"].default == "4"
    assert rc._SPEC_BY_NAME["SMART_BOT_L1_SESSION_MAX_SERVERS"].default == "6"
    assert rc._SPEC_BY_NAME["SMART_BOT_L1_FALLBACK_SERVERS"].default == ""
    assert rc.validate("SMART_BOT_L1_ROUTING", "false") == "0"
    assert rc.validate("SMART_BOT_L1_ROUTE_MAX_SERVERS", "8") == "8"
    assert rc.validate("SMART_BOT_L1_FALLBACK_SERVERS", "overview, security") == "overview, security"
    with pytest.raises(rc.ConfigError):
        rc.validate("SMART_BOT_L1_ROUTE_MAX_SERVERS", "0")


def test_registry_names_are_unique():
    names = [s.name for s in rc.SPECS]
    assert len(names) == len(set(names))


def test_registry_groups_match_group_order():
    groups = {s.group for s in rc.SPECS}
    assert groups == set(rc.GROUP_ORDER)


def test_registry_covers_all_effects():
    """每一项都要声明生效时机，否则接口返回给前端时是空字符串。"""
    for spec in rc.SPECS:
        assert spec.effect in (rc.IMMEDIATE, rc.NEW_SESSION), spec.name


def test_every_secret_item_is_kind_secret():
    """真正的密钥字段必须是 secret 类型，否则接口会把原文返回给前端。

    不能按 "KEY" 子串判断——`KB_KEYWORD_WEIGHT` 里也有，但它是权重。
    """
    for spec in rc.SPECS:
        if spec.name.endswith("_API_KEY"):
            assert spec.kind == "secret", spec.name


def test_numeric_items_have_range():
    for spec in rc.SPECS:
        if spec.kind in ("int", "float"):
            assert spec.min is not None and spec.max is not None, spec.name


# ============================================================
# 读取：无覆盖时回落环境变量
# ============================================================

def test_get_falls_back_to_env(cfg, monkeypatch):
    monkeypatch.setenv("KB_TOP_K", "7")
    assert rc.get("KB_TOP_K") == "7"
    assert rc.is_overridden("KB_TOP_K") is False


def test_get_returns_empty_when_nothing_configured(cfg):
    assert rc.get("KB_TOP_K") == ""


def test_overridden_value_wins_over_env(cfg, monkeypatch):
    monkeypatch.setenv("KB_TOP_K", "7")
    rc.set_many({"KB_TOP_K": "9"})
    assert rc.get("KB_TOP_K") == "9"


def test_get_float_falls_back_on_garbage(cfg, monkeypatch):
    monkeypatch.setenv("KB_TIMEOUT", "not-a-number")
    assert rc.get_float("KB_TIMEOUT", 20.0) == 20.0


def test_get_int_accepts_float_string(cfg, monkeypatch):
    monkeypatch.setenv("KB_TOP_K", "5.0")
    assert rc.get_int("KB_TOP_K", 3) == 5


def test_get_bool_variants(cfg, monkeypatch):
    for raw, expected in [("1", True), ("true", True), ("off", False), ("0", False)]:
        monkeypatch.setenv("KB_RERANK_ENABLE", raw)
        assert rc.get_bool("KB_RERANK_ENABLE", True) is expected, raw


def test_get_bool_empty_falls_back(cfg):
    assert rc.get_bool("KB_RERANK_ENABLE", True) is True


# ============================================================
# 校验
# ============================================================

def test_validate_int_normalizes():
    assert rc.validate("KB_TOP_K", " 8 ") == "8"


def test_validate_int_rejects_non_number():
    with pytest.raises(rc.ConfigError):
        rc.validate("KB_TOP_K", "八")


def test_validate_rejects_out_of_range():
    with pytest.raises(rc.ConfigError):
        rc.validate("KB_TOP_K", "999")
    with pytest.raises(rc.ConfigError):
        rc.validate("KB_TOP_K", "0")


def test_validate_float_range():
    assert rc.validate("KB_VECTOR_WEIGHT", "0.3") == "0.3"
    with pytest.raises(rc.ConfigError):
        rc.validate("KB_VECTOR_WEIGHT", "1.5")


def test_validate_bool_normalizes_to_1_0():
    assert rc.validate("KB_RERANK_ENABLE", "true") == "1"
    assert rc.validate("KB_RERANK_ENABLE", "false") == "0"
    with pytest.raises(rc.ConfigError):
        rc.validate("KB_RERANK_ENABLE", "maybe")


def test_validate_enum_accepts_only_options():
    assert rc.validate("AGENT_BACKEND", "smart-bot") == "smart-bot"
    with pytest.raises(rc.ConfigError):
        rc.validate("AGENT_BACKEND", "turbo")


def test_validate_mcp_servers_json():
    valid = '{"mcp_base_url":"http://x/mcp","mcp_servers":{"local":{"url":"/personStatus","headers":{"X-A":"1"},"direct_client":false}}}'
    assert rc.validate("MCP_SERVERS_JSON", valid) == valid
    valid_stdio = '{"mcp_servers":{"search":{"command":"uvx","args":["free-search-mcp"],"env":{"FOO":"bar"}}}}'
    assert rc.validate("MCP_SERVERS_JSON", valid_stdio) == valid_stdio
    for bad in (
        "{not json",
        "[]",
        '{"mcp_servers":[]}',
        '{"mcp_servers":{"local":{"url":""}}}',
        '{"mcp_servers":{"local":{"direct_client":"yes"}}}',
        '{"mcp_servers":{"search":{"command":""}}}',
        '{"mcp_servers":{"search":{"command":"uvx","args":"free-search-mcp"}}}',
        '{"mcp_servers":{"search":{"command":"uvx","args":[1]}}}',
        '{"mcp_servers":{"search":{"command":"uvx","env":{"FOO":1}}}}',
        '{"mcp_servers":{"search":{"url":"https://x/mcp","command":"uvx"}}}',
    ):
        with pytest.raises(rc.ConfigError) as exc:
            rc.validate("MCP_SERVERS_JSON", bad)
        assert exc.value.name == "MCP_SERVERS_JSON"


def test_validate_empty_is_always_legal():
    """空串是有语义的值：清除覆盖、关闭通道、不传该参数。"""
    for name in ("KB_TOP_K", "KB_SCORE_THRESHOLD", "LLM_API_KEY", "AGENT_BACKEND"):
        assert rc.validate(name, "") == ""


def test_validate_unknown_key_is_rejected():
    with pytest.raises(rc.ConfigError):
        rc.validate("ADMIN_API_TOKEN", "x")


def test_validate_rejects_sensitive_env_not_in_registry():
    """白名单是唯一入口：不能因为环境变量存在就允许页面改。"""
    for name in ("PATH", "ADMIN_API_TOKEN", "APP_PORT", "OPENAI_API_KEY"):
        with pytest.raises(rc.ConfigError):
            rc.validate(name, "x")


# ============================================================
# 写入
# ============================================================

def test_set_many_writes_and_updates_cache(cfg):
    rc.set_many({"KB_TOP_K": "8", "LOOP_TOOL_TIMEOUT": "45"})
    assert rc.get("KB_TOP_K") == "8"
    # 浮点项会被归一化成 "45.0"，取值时按 float 比较
    assert rc.get_float("LOOP_TOOL_TIMEOUT", 0) == 45.0
    assert rc.is_overridden("KB_TOP_K") is True


def test_set_many_writes_through_to_environ(cfg):
    """回写 os.environ 是"零改造"的关键：现存 os.getenv 立刻读到新值。"""
    rc.set_many({"KB_TOP_K": "8"})
    assert os.environ["KB_TOP_K"] == "8"


def test_set_many_rejects_whole_batch_on_one_bad_item(cfg):
    rc.set_many({"KB_TOP_K": "9"})
    before = rc.get("KB_TOP_K")

    with pytest.raises(rc.ConfigError):
        rc.set_many({"KB_TOP_K": "11", "KB_SEGMENT_MAX_CHARS": "99999"})

    # 合法的那一项不能被部分写入
    assert rc.get("KB_TOP_K") == before


def test_set_many_rejects_unknown_key(cfg):
    with pytest.raises(rc.ConfigError):
        rc.set_many({"KB_TOP_K": "8", "NOT_A_CONFIG": "1"})


def test_set_many_requires_non_empty(cfg):
    with pytest.raises(rc.ConfigError):
        rc.set_many({})


def test_secret_placeholder_is_not_persisted(cfg):
    """前端把「已配置」原样回传时，绝不能把它当成新密钥写进库。"""
    with pytest.raises(rc.ConfigError):
        rc.set_many({"LLM_API_KEY": "已配置"})
    assert rc.is_overridden("LLM_API_KEY") is False


def test_secret_can_still_be_set_explicitly(cfg):
    rc.set_many({"LLM_API_KEY": "sk-real-key"})
    assert rc.get("LLM_API_KEY") == "sk-real-key"


def test_clear_falls_back_to_env(cfg, monkeypatch):
    monkeypatch.setenv("KB_TOP_K", "7")
    rc.set_many({"KB_TOP_K": "9"})
    assert rc.get("KB_TOP_K") == "9"

    rc.clear("KB_TOP_K")
    assert rc.get("KB_TOP_K") == "7"
    assert rc.is_overridden("KB_TOP_K") is False


def test_clear_removes_environ_entry_when_there_was_no_original(cfg):
    rc.set_many({"KB_TOP_K": "9"})
    rc.clear("KB_TOP_K")
    assert "KB_TOP_K" not in os.environ


def test_clear_restores_original_env_value(cfg, monkeypatch):
    """取消覆盖要还原 .env 的原值，而不是把这一个键删空。"""
    monkeypatch.setenv("KB_TOP_K", "7")
    rc.set_many({"KB_TOP_K": "9"})
    assert os.environ["KB_TOP_K"] == "9"

    rc.clear("KB_TOP_K")
    assert os.environ["KB_TOP_K"] == "7"


# ============================================================
# 持久化：重启后要能恢复
# ============================================================

def test_survives_process_restart(cfg):
    rc.set_many({"KB_TOP_K": "8", "AGENT_BACKEND": "smart-bot"})

    # 模拟重启：丢掉内存，只留库
    rc.reset_for_tests()
    rc.reload()

    assert rc.get("KB_TOP_K") == "8"
    assert rc.get("AGENT_BACKEND") == "smart-bot"


def test_reload_ignores_unknown_rows_in_db(cfg):
    """库里有旧版本残留的键时不能崩，也不能写进 environ。"""
    store.upsert("REMOVED_IN_OLD_VERSION", "x")
    rc.reset_for_tests()
    rc.reload()
    assert "REMOVED_IN_OLD_VERSION" not in os.environ


def test_reload_survives_broken_store(cfg, monkeypatch):
    """库不可用时进程要能起来，只是沿用环境变量。"""
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "load_all", boom)
    rc.reload()                      # 不该抛
    assert rc.get("KB_TOP_K") == ""


# ============================================================
# 快照与分组（给前端）
# ============================================================

def test_snapshot_masks_secrets(cfg):
    rc.set_many({"LLM_API_KEY": "sk-real-key"})
    items = {item["key"]: item for item in rc.snapshot()}

    assert items["LLM_API_KEY"]["value"] == "已配置"
    assert items["LLM_API_KEY"]["masked"] is True
    assert "sk-real-key" not in str(items)


def test_snapshot_marks_unconfigured_secret(cfg):
    items = {item["key"]: item for item in rc.snapshot()}
    assert items["LLM_API_KEY"]["value"] == "未配置"


def test_snapshot_exposes_metadata(cfg):
    items = {item["key"]: item for item in rc.snapshot()}
    top_k = items["KB_TOP_K"]
    assert top_k["label"] == "检索条数"
    assert top_k["unit"] == "条"
    assert top_k["min"] == 1 and top_k["max"] == 50
    # KB_* 由管线按配置版本号懒重建，下一轮对话就生效
    assert top_k["effect"] == rc.IMMEDIATE


def test_snapshot_marks_overridden(cfg):
    rc.set_many({"KB_TOP_K": "8"})
    items = {item["key"]: item for item in rc.snapshot()}
    assert items["KB_TOP_K"]["overridden"] is True
    assert items["KB_TIMEOUT"]["overridden"] is False


def test_groups_follow_fixed_order(cfg):
    names = [group["name"] for group in rc.groups()]
    present = {spec.group for spec in rc.visible_specs() if not spec.pinned}
    assert names == [name for name in rc.GROUP_ORDER if name in present]
    # 默认 python 后端：只有 smart-bot 用的「上下文与压缩」「smart-bot 配置」不出现
    assert "上下文与压缩" not in names
    assert "smart-bot 配置" not in names
    # 总开关是置顶项，不进左侧分组
    assert "后端选择" not in names


def test_groups_partition_all_items(cfg):
    total = sum(len(group["items"]) for group in rc.groups())
    pinned = rc.pinned_group()
    assert pinned is not None
    assert total + len(pinned["items"]) == len(rc.visible_specs())



def test_hidden_items_are_not_in_snapshot(cfg):
    """KB_RERANK_* 后台保留、页面不放：不出现在接口返回里。"""
    keys = {item["key"] for item in rc.snapshot()}
    assert "KB_RERANK_ENABLE" not in keys
    assert "KB_RERANK_PROVIDER" not in keys
    assert "KB_RERANK_MODEL" not in keys
    assert "KB_TOP_K" in keys


def test_hidden_items_stay_configurable(cfg):
    """隐藏只是展示层的事：白名单和校验都还在，接口依然改得动。"""
    rc.set_many({"KB_RERANK_ENABLE": "0"})
    assert rc.get("KB_RERANK_ENABLE") == "0"
    assert rc.is_overridden("KB_RERANK_ENABLE") is True


def test_hidden_items_keep_validation(cfg):
    with pytest.raises(rc.ConfigError):
        rc.validate("KB_RERANK_ENABLE", "maybe")


# ============================================================
# 重建钩子
# ============================================================

def test_reload_targets_flags_llm_only():
    assert rc.reload_targets(["LLM_MODEL"]) == {rc.RELOAD_LLM}
    # Agent 后端开关是每轮实时读取的，不需要重建任何单例
    assert rc.reload_targets(["AGENT_BACKEND"]) == set()
    assert rc.reload_targets(["KB_TOP_K", "MCP_CALL_TIMEOUT"]) == set()


def test_agent_backend_specs():
    spec = rc._SPEC_BY_NAME["AGENT_BACKEND"]
    assert spec.kind == "enum"
    assert spec.options == ("python", "smart-bot")
    assert spec.default == "python"
    url = rc._SPEC_BY_NAME["SMART_BOT_AGENT_URL"]
    assert url.kind == "text"
    assert url.effect == rc.IMMEDIATE


def test_mcp_and_prompt_db_specs():
    """MCP 列表/地址/白名单与 smart-bot 提示词也走数据库运行时配置。"""
    assert rc._SPEC_BY_NAME["MCP_BASE_URL"].kind == "text"
    assert rc._SPEC_BY_NAME["MCP_BASE_URL"].group == "MCP 配置"
    servers_json = rc._SPEC_BY_NAME["MCP_SERVERS_JSON"]
    assert servers_json.kind == "json"
    assert servers_json.hidden is False
    assert rc._SPEC_BY_NAME["SMART_BOT_MCP_SERVERS"].kind == "text"
    assert rc._SPEC_BY_NAME["SMART_BOT_MCP_SERVERS"].hidden is False
    prompt = rc._SPEC_BY_NAME["SMART_BOT_SYSTEM_PROMPT"]
    assert prompt.kind == "text"
    assert prompt.group == "smart-bot 配置"
    assert prompt.hidden is False
    assert prompt.multiline is True


def test_mcp_and_prompt_visible_in_snapshot(cfg):
    rc.set_many({"AGENT_BACKEND": "smart-bot"})
    items = {item["key"]: item for item in rc.snapshot()}
    assert items["MCP_SERVERS_JSON"]["type"] == "json"
    assert items["MCP_SERVERS_JSON"]["multiline"] is False
    assert items["SMART_BOT_SYSTEM_PROMPT"]["multiline"] is True


def test_run_reload_hooks_calls_registered_hook(cfg):
    called = []
    rc.register_reload_hook("llm", lambda: called.append("llm"))

    try:
        assert rc.run_reload_hooks({"llm"}) == ["llm"]
        assert called == ["llm"]
    finally:
        rc._RELOAD_HOOKS.pop("llm", None)


def test_run_reload_hooks_tolerates_missing_hook(cfg):
    assert rc.run_reload_hooks({"no-such-hook"}) == []


def test_run_reload_hooks_tolerates_failing_hook(cfg):
    """配置已经落库生效了，重建失败不能让整个请求 500。"""
    def boom():
        raise RuntimeError("rebuild failed")

    rc.register_reload_hook("llm", boom)
    try:
        assert rc.run_reload_hooks({"llm"}) == []
    finally:
        rc._RELOAD_HOOKS.pop("llm", None)


# ============================================================
# 配置版本号（供"按需重建"的实例判断是否过期）
# ============================================================

def test_revision_increments_on_reload(cfg):
    before = rc.revision()
    rc.reload()
    assert rc.revision() > before


def test_revision_increments_after_save(cfg):
    before = rc.revision()
    rc.set_many({"KB_TOP_K": "8"})
    assert rc.revision() > before


def test_revision_increments_after_clear(cfg):
    rc.set_many({"KB_TOP_K": "8"})
    before = rc.revision()
    rc.clear("KB_TOP_K")
    assert rc.revision() > before


def test_kb_items_apply_on_next_turn():
    """KB_* 现在由管线按版本号懒重建，下一轮对话就生效，不该标成新会话生效。"""
    for spec in rc.SPECS:
        if spec.name.startswith("KB_"):
            assert spec.effect == rc.IMMEDIATE, spec.name


def test_llm_items_still_need_new_session():
    """LLM_* 仍标 new_session：旧图的 rag_pipeline 那一层要重连才换。"""
    for spec in rc.SPECS:
        if spec.name.startswith("LLM_"):
            assert spec.effect == rc.NEW_SESSION, spec.name


# ============================================================
# 变更日志（出事时要能直接看出哪一项从什么变成了什么）
# ============================================================

def test_save_logs_each_changed_item(cfg, caplog):
    with caplog.at_level(logging.INFO, logger="runtime_config"):
        rc.set_many({"KB_TOP_K": "8", "LOOP_TOOL_TIMEOUT": "45"})

    messages = [r.getMessage() for r in caplog.records]
    assert any("KB_TOP_K" in m and "->" in m for m in messages)
    assert any("LOOP_TOOL_TIMEOUT" in m and "->" in m for m in messages)


def test_save_log_shows_old_and_new_value(cfg, caplog):
    rc.set_many({"KB_TOP_K": "8"})

    with caplog.at_level(logging.INFO, logger="runtime_config"):
        rc.set_many({"KB_TOP_K": "12"})

    line = next(r.getMessage() for r in caplog.records if "配置变更 KB_TOP_K" in r.getMessage())
    assert "8" in line and "12" in line


def test_save_log_never_writes_secret_plaintext(cfg, caplog):
    with caplog.at_level(logging.INFO, logger="runtime_config"):
        rc.set_many({"LLM_API_KEY": "sk-super-secret-value"})

    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "sk-super-secret-value" not in joined
    assert "已配置" in joined


def test_save_log_marks_empty_as_cleared(cfg, caplog):
    with caplog.at_level(logging.INFO, logger="runtime_config"):
        rc.set_many({"KB_DATASET_IDS": ""})

    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "∅" in joined


def test_clear_logs_previous_value(cfg, caplog):
    rc.set_many({"KB_TOP_K": "8"})

    with caplog.at_level(logging.INFO, logger="runtime_config"):
        rc.clear("KB_TOP_K")

    line = next(r.getMessage() for r in caplog.records if "清除覆盖" in r.getMessage())
    assert "KB_TOP_K" in line and "8" in line


# ============================================================
# 选项与默认值
# ============================================================

def test_thinking_has_off_option_for_other_vendors():
    """enabled/disabled 是 DeepSeek 的 thinking 字段；off = 不传该字段（换服务商用）。"""
    assert rc._SPEC_BY_NAME["LLM_THINKING"].options == ("enabled", "disabled", "off")


def test_reasoning_effort_has_off_option():
    assert rc._SPEC_BY_NAME["LLM_REASONING_EFFORT"].options == ("low", "high", "max", "off")


def test_numeric_items_all_have_default():
    """数字类都必须给出厂默认值，页面上不能空着。"""
    for spec in rc.SPECS:
        if spec.kind in ("int", "float"):
            assert spec.default != "", spec.name


def test_enum_value_falls_back_to_default_in_snapshot(cfg):
    """枚举项没配置时页面显示默认值，但不算"已覆盖"。"""
    items = {item["key"]: item for item in rc.snapshot()}
    assert items["LLM_THINKING"]["value"] == "disabled"
    assert items["LLM_THINKING"]["overridden"] is False
    assert items["LLM_REASONING_EFFORT"]["value"] == "low"


def test_numeric_value_falls_back_to_default_in_snapshot(cfg):
    """数字项没配置时页面要显示数值，不能是空输入框。"""
    items = {item["key"]: item for item in rc.snapshot()}
    assert items["LLM_MAX_TOKENS"]["value"] == "8192"
    assert items["KB_TOP_K"]["value"] == "10"
    assert items["SESSION_TTL_SECONDS"]["value"] == "1800"
    # 展示值回落不等于被覆盖
    assert items["LLM_MAX_TOKENS"]["overridden"] is False
    # 上下文窗口只对 smart-bot 生效，python 后端的页面里不展示
    assert "LLM_CONTEXT_WINDOW" not in items
    rc.set_many({"AGENT_BACKEND": "smart-bot"})
    smart_items = {item["key"]: item for item in rc.snapshot()}
    assert smart_items["LLM_CONTEXT_WINDOW"]["value"] == "128000"


def test_text_and_secret_do_not_fall_back(cfg):
    """地址和密钥不回落：回落成默认会误导，密钥更不能凭空填。"""
    items = {item["key"]: item for item in rc.snapshot()}
    assert items["LLM_BASE_URL"]["value"] == ""
    assert items["LLM_API_KEY"]["value"] == "未配置"


# ============================================================
# 变更记录（t_runtime_config_log）
# ============================================================

def test_set_many_writes_change_log_with_client(cfg):
    rc.set_many({"KB_TOP_K": "8"}, client="10.1.2.3")
    rc.set_many({"KB_TOP_K": "12"}, client="10.1.2.4")
    rows = rc.recent_changes(name="KB_TOP_K")
    assert len(rows) == 2
    assert (rows[0]["old_value"], rows[0]["new_value"], rows[0]["client"]) == ("8", "12", "10.1.2.4")
    assert (rows[1]["old_value"], rows[1]["new_value"], rows[1]["client"]) == ("∅", "8", "10.1.2.3")
    assert rows[0]["action"] == "set"


def test_clear_writes_change_log(cfg):
    rc.set_many({"KB_TOP_K": "8"}, client="10.1.2.3")
    rc.clear("KB_TOP_K", client="10.9.9.9")
    rows = rc.recent_changes(name="KB_TOP_K")
    assert rows[0]["action"] == "clear"
    assert rows[0]["old_value"] == "8"
    assert rows[0]["client"] == "10.9.9.9"


def test_change_log_masks_secret_and_json_credentials(cfg):
    import json as _json

    rc.set_many({"LLM_API_KEY": "sk-top-secret"}, client="1.1.1.1")
    assert "sk-top-secret" not in str(rc.recent_changes())
    assert "已配置" in str(rc.recent_changes())

    payload = {
        "mcp_base_url": "http://mcp-sidecar:2223/mcp",
        "mcp_servers": {
            "ext": {"url": "http://ext.example/mcp", "headers": {"Authorization": "Bearer abc123", "X-Api-Key": "k-1"}}
        },
    }
    rc.set_many({"MCP_SERVERS_JSON": _json.dumps(payload)}, client="1.1.1.1")
    joined = str(rc.recent_changes(name="MCP_SERVERS_JSON"))
    assert "abc123" not in joined and "k-1" not in joined
    assert "mcp-sidecar" in joined


def test_log_effective_masks_secret_values(cfg, caplog):
    rc.set_many({"LLM_API_KEY": "sk-secret-value", "KB_TOP_K": "7"})
    with caplog.at_level(logging.INFO):
        rc.log_effective("测试")
    text = caplog.text
    assert "当前生效配置（测试" in text
    assert "KB_TOP_K=7" in text
    assert "LLM_API_KEY=已配置" in text
    assert "sk-secret-value" not in text


# ============================================================
# 按 Agent 后端过滤可见配置项
# ============================================================

def test_smart_bot_only_items_hidden_for_python_backend(cfg, monkeypatch):
    monkeypatch.delenv("AGENT_BACKEND", raising=False)
    keys = {item["key"] for item in rc.snapshot()}
    for key in (
        "LLM_CONTEXT_WINDOW",
        "SMART_BOT_COMPACTION_RESERVE_TOKENS",
        "SMART_BOT_COMPACTION_KEEP_RECENT_TOKENS",
        "SMART_BOT_AGENT_URL",
        "SMART_BOT_SYSTEM_PROMPT",
        "SMART_BOT_L1_ROUTING",
        "SMART_BOT_L1_ROUTE_MAX_SERVERS",
        "SMART_BOT_L1_SESSION_MAX_SERVERS",
        "SMART_BOT_L1_FALLBACK_SERVERS",
        "SMART_BOT_SESSION_TTL_SECONDS",
        "SMART_BOT_MCP_STARTUP_WAIT_MS",
        "SMART_BOT_MCP_SERVERS",
    ):
        assert key not in keys, key
        assert key in rc._SPEC_BY_NAME  # 只是页面不展示，白名单仍在
    # python 后端专属项都在
    assert {"LLM_THINKING", "LLM_REASONING_EFFORT", "LOOP_PROMPT_BUDGET", "LOOP_DISCOVER",
            "DEVICE_CACHE_TTL", "TOKEN_USAGE_STREAM_OPTIONS",
            "MCP_CONNECT_TIMEOUT", "LOOP_TOOL_TIMEOUT"} <= keys
    # 总开关是置顶项；smart-bot 专属分组整体不显示
    groups = {g["name"]: g["items"] for g in rc.groups()}
    assert [item["key"] for item in rc.pinned_group()["items"]] == ["AGENT_BACKEND"]
    assert "smart-bot 配置" not in groups


def test_python_only_items_hidden_for_smart_bot_backend(cfg):
    rc.set_many({"AGENT_BACKEND": "smart-bot"})
    keys = {item["key"] for item in rc.snapshot()}
    for key in (
        "LLM_THINKING",
        "LLM_REASONING_EFFORT",
        "MCP_CONNECT_TIMEOUT",
        "LOOP_TOOL_TIMEOUT",
        "DEVICE_CACHE_TTL",
        "LOOP_PROMPT_BUDGET",
        "LOOP_DISCOVER",
        "TOKEN_USAGE_STREAM_OPTIONS",
    ):
        assert key not in keys, key
    assert {
        "LLM_CONTEXT_WINDOW",
        "SMART_BOT_COMPACTION_RESERVE_TOKENS",
        "SMART_BOT_COMPACTION_KEEP_RECENT_TOKENS",
        "SMART_BOT_AGENT_URL",
        "SMART_BOT_SYSTEM_PROMPT",
        "SMART_BOT_L1_ROUTING",
        "SMART_BOT_L1_ROUTE_MAX_SERVERS",
        "SMART_BOT_L1_SESSION_MAX_SERVERS",
        "SMART_BOT_L1_FALLBACK_SERVERS",
        "SMART_BOT_SESSION_TTL_SECONDS",
        "SMART_BOT_MCP_STARTUP_WAIT_MS",
        "SMART_BOT_MCP_SERVERS",
    } <= keys
    # 共用项仍在（两个后端都读）
    assert {"AGENT_BACKEND", "LLM_MODEL", "MCP_CALL_TIMEOUT", "MCP_BASE_URL", "KB_TOP_K",
            "SESSION_TTL_SECONDS", "CHAT_HISTORY_MESSAGES", "SCENE_MCP_URL"} <= keys
    groups = {g["name"]: g["items"] for g in rc.groups()}
    assert "上下文与压缩" in groups
    assert [item["key"] for item in rc.pinned_group()["items"]] == ["AGENT_BACKEND"]
    assert len(groups["smart-bot 配置"]) == 8


def test_backend_hidden_items_stay_configurable(cfg):
    """按后端隐藏只是展示层：python 后端下改 SMART_BOT_* 仍然允许、照样存库。"""
    saved = rc.set_many({"SMART_BOT_L1_ROUTING": "0", "LLM_CONTEXT_WINDOW": "64000"})
    assert saved == ["SMART_BOT_L1_ROUTING", "LLM_CONTEXT_WINDOW"]
    assert rc.get("SMART_BOT_L1_ROUTING") == "0"
    rc.set_many({"AGENT_BACKEND": "smart-bot"})
    items = {item["key"]: item for item in rc.snapshot()}
    assert items["SMART_BOT_L1_ROUTING"]["value"] == "0"
    assert items["SMART_BOT_L1_ROUTING"]["overridden"] is True
    assert items["LLM_CONTEXT_WINDOW"]["value"] == "64000"


def test_backend_specs_cover_known_keys(cfg):
    """backend 字段只能是 both / python / smart-bot，且 python 后端不会同时是 smart-bot 专属。"""
    for spec in rc.SPECS:
        assert spec.backend in (rc.BACKEND_BOTH, rc.BACKEND_PYTHON, rc.BACKEND_SMART_BOT), spec.name
    assert rc.active_backend() == "python"
    rc.set_many({"AGENT_BACKEND": "smart-bot"})
    assert rc.active_backend() == "smart-bot"


def test_agent_backend_switch_is_pinned_above_groups(cfg):
    """AGENT_BACKEND 是总开关（决定后面哪些项适用），作为置顶项渲染在配置页最上方。"""
    pinned = rc.pinned_group()
    assert pinned is not None
    assert pinned["name"] == "后端选择"
    assert [item["key"] for item in pinned["items"]] == ["AGENT_BACKEND"]
    # 不进左侧分组；python 后端下第一组是知识库检索
    assert rc.groups()[0]["name"] == "知识库检索"
    assert all(g["name"] != "后端选择" for g in rc.groups())
    # smart-bot 后端下置顶项仍是开关本身，smart-bot 专属项成第一组
    rc.set_many({"AGENT_BACKEND": "smart-bot"})
    smart_pinned = rc.pinned_group()
    assert [item["key"] for item in smart_pinned["items"]] == ["AGENT_BACKEND"]
    smart_groups = rc.groups()
    assert smart_groups[0]["name"] == "smart-bot 配置"
    assert len(smart_groups[0]["items"]) == 8


# ============================================================
# 业务提示词默认显示 agentic-app 侧文件内容
# ============================================================

def test_system_prompt_shows_file_text_when_no_db_override(cfg, monkeypatch):
    monkeypatch.setenv("SMART_BOT_SYSTEM_PROMPT_FILE", "config/smart_bot_prompt.md")
    monkeypatch.setenv("AGENT_BACKEND", "smart-bot")
    rc.reload()
    expected = rc.system_prompt_file_text()
    assert expected  # 仓库里默认文件非空

    items = {item["key"]: item for item in rc.snapshot()}
    prompt = items["SMART_BOT_SYSTEM_PROMPT"]
    assert prompt["value"] == expected
    assert prompt["defaultValue"] == expected
    assert prompt["overridden"] is False


def test_system_prompt_shows_db_override_over_file(cfg, monkeypatch):
    monkeypatch.setenv("SMART_BOT_SYSTEM_PROMPT_FILE", "config/smart_bot_prompt.md")
    rc.set_many({"AGENT_BACKEND": "smart-bot", "SMART_BOT_SYSTEM_PROMPT": "数据库里的提示词"})
    items = {item["key"]: item for item in rc.snapshot()}
    prompt = items["SMART_BOT_SYSTEM_PROMPT"]
    assert prompt["value"] == "数据库里的提示词"
    assert prompt["overridden"] is True

    # 清除覆盖后回落显示文件内容
    rc.clear("SMART_BOT_SYSTEM_PROMPT")
    items = {item["key"]: item for item in rc.snapshot()}
    prompt = items["SMART_BOT_SYSTEM_PROMPT"]
    assert prompt["value"] == rc.system_prompt_file_text()
    assert prompt["overridden"] is False


def test_system_prompt_empty_when_file_missing_and_no_override(cfg, monkeypatch):
    monkeypatch.setenv("SMART_BOT_SYSTEM_PROMPT_FILE", "config/__no_such_prompt__.md")
    rc.set_many({"AGENT_BACKEND": "smart-bot"})
    items = {item["key"]: item for item in rc.snapshot()}
    prompt = items["SMART_BOT_SYSTEM_PROMPT"]
    assert prompt["value"] == ""
    assert prompt["defaultValue"] == ""

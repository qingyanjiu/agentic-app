# -*- coding: utf-8 -*-
"""`memory/runtime_config_store.py`：运行时配置的 SQLite 落库层。

只测「怎么存」。白名单 / 校验 / 内存缓存 / 回写 os.environ 是
`runtime_config.py` 的事，见 `tests/test_runtime_config.py`。

real-agent 分支的同类测试（`db/runtime_config_store.py`）大量断言
SQLAlchemy 生成的 MySQL / SQLite DDL，这里没有 ORM，改写为直接查
`sqlite_master` 与表内容。
"""
from __future__ import annotations

import sqlite3

import pytest

from memory import runtime_config_store as store


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    """指向临时库的干净 store：建表标记复位，teardown 再复位。"""
    path = tmp_path / "cfg.db"
    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(path))
    store.reset_for_tests()
    yield path
    store.reset_for_tests()


def _rows(path) -> dict[str, str]:
    conn = sqlite3.connect(str(path))
    try:
        return {name: value for name, value in conn.execute(
            "SELECT name, value FROM t_runtime_config"
        )}
    finally:
        conn.close()


def _tables(path) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


# ============================================================
# 建表
# ============================================================

def test_ensure_table_creates_all_main_tables(db_path):
    """main 库一次建齐 7 张表：配置 + 配置变更记录 + 四张埋点 + smart-bot skill。

    改造前每个 store 各自 `executescript` 建自己的表，同一库里有 5 份 DDL；
    现在统一走 `db/database.py` 的 `init_schema`，两方言共用一份模型，
    不会出现"SQLite 建过了、MySQL 少一列"这种漂移。
    """
    store.ensure_table()
    assert _tables(db_path) == {
        "t_runtime_config",
        "t_runtime_config_log",
        "t_chat_event",
        "t_token_usage",
        "t_intent_call",
        "t_conn_sample",
        "t_smart_bot_skill",
    }
    # 对话历史是另一个 kind（SQLite 下是独立文件），不能顺手建到 main 库里
    assert "chat_messages" not in _tables(db_path)


def test_ensure_table_is_idempotent(db_path):
    store.ensure_table()
    store.ensure_table()
    store.upsert("KB_TOP_K", "8")
    store.ensure_table()
    # 二次建表不能清空已有数据
    assert _rows(db_path) == {"KB_TOP_K": "8"}


def test_load_all_triggers_creation(db_path):
    """没显式建表也要能读——load_all 内部先 ensure_table。"""
    assert store.load_all() == {}
    assert "t_runtime_config" in _tables(db_path)


# ============================================================
# 写
# ============================================================

def test_upsert_inserts_then_updates(db_path):
    store.upsert("KB_TOP_K", "5")
    assert _rows(db_path) == {"KB_TOP_K": "5"}

    store.upsert("KB_TOP_K", "10")
    assert _rows(db_path) == {"KB_TOP_K": "10"}


def test_upsert_multiple_rows(db_path):
    store.upsert("KB_TOP_K", "10")
    store.upsert("LOOP_GRAY_RATIO", "0.3")
    assert _rows(db_path) == {"KB_TOP_K": "10", "LOOP_GRAY_RATIO": "0.3"}


def test_value_may_be_empty_string(db_path):
    """空串是合法值（表示显式置空），不能被当成「没配」丢掉。"""
    store.upsert("KB_SCORE_THRESHOLD", "")
    assert _rows(db_path) == {"KB_SCORE_THRESHOLD": ""}


def test_long_value_survives_roundtrip(db_path):
    """密钥 / 长文本不能被截断。"""
    value = "sk-" + "x" * 4000
    store.upsert("LLM_API_KEY", value)
    assert _rows(db_path) == {"LLM_API_KEY": value}


def test_updated_at_is_written(db_path):
    store.upsert("KB_TOP_K", "10")
    conn = sqlite3.connect(str(db_path))
    try:
        updated_at = conn.execute(
            "SELECT updated_at FROM t_runtime_config WHERE name='KB_TOP_K'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert updated_at and len(updated_at) >= 19  # YYYY-MM-DD HH:MM:SS
    assert updated_at[4] == "-" and updated_at[13] == ":"


# ============================================================
# 读 / 删
# ============================================================

def test_load_all_returns_str_mapping(db_path):
    store.upsert("KB_TOP_K", "10")
    loaded = store.load_all()
    assert loaded == {"KB_TOP_K": "10"}
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in loaded.items())


def test_remove_falls_back_to_env(db_path):
    store.upsert("KB_TOP_K", "10")
    store.remove("KB_TOP_K")
    assert store.load_all() == {}


def test_remove_missing_row_is_noop(db_path):
    store.upsert("KB_TOP_K", "10")
    store.remove("NOT_THERE")
    assert store.load_all() == {"KB_TOP_K": "10"}


def test_reset_for_tests_allows_path_switch(tmp_path, monkeypatch):
    """reset 之后换个库地址要能重新建表——测试隔离靠的就是这个。"""
    first = tmp_path / "a.db"
    second = tmp_path / "b.db"

    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(first))
    store.reset_for_tests()
    store.upsert("KB_TOP_K", "3")

    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(second))
    store.reset_for_tests()
    assert store.load_all() == {}

    store.reset_for_tests()


# ============================================================
# 配置变更记录（t_runtime_config_log）
# ============================================================

def test_append_log_and_load_logs_newest_first(db_path):
    store.append_log("KB_TOP_K", "10", "8", "set", "10.0.0.9")
    store.append_log("LLM_API_KEY", "未配置", "已配置", "set", "10.0.0.9")
    logs = store.load_logs(limit=10)
    assert [row["name"] for row in logs] == ["LLM_API_KEY", "KB_TOP_K"]
    assert logs[1]["old_value"] == "10" and logs[1]["new_value"] == "8"
    assert logs[1]["action"] == "set" and logs[1]["client"] == "10.0.0.9"
    assert logs[0]["changed_at"]


def test_load_logs_filters_by_name_and_caps_limit(db_path):
    for index in range(5):
        store.append_log("SESSION_TTL_SECONDS", str(index), str(index + 1), "set", "")
        store.append_log("KB_TOP_K", "10", "8", "set", "")
    only_ttl = store.load_logs(limit=2, name="SESSION_TTL_SECONDS")
    assert len(only_ttl) == 2
    assert all(row["name"] == "SESSION_TTL_SECONDS" for row in only_ttl)
    assert only_ttl[0]["new_value"] == "5"

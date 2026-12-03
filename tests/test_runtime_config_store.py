# -*- coding: utf-8 -*-
"""运行时配置表：建表 + 增删改查，同时验证 SQLite / MySQL 两种方言都能建。

测的是 `db/runtime_config_store.py` 这一层（只管落库），
白名单与校验在 `runtime_config.py`，本文件不涉及。
"""
from __future__ import annotations

import sys
import types

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.schema import CreateTable

from db import runtime_config_store as store
from db.models import RUNTIME_CONFIG_TABLE, RuntimeConfig


@pytest.fixture()
def sqlite_store(tmp_path, monkeypatch):
    """把配置表指向临时 sqlite 文件，避免污染项目根目录的 memory_store.db。"""
    db_file = tmp_path / "runtime_config.db"
    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(db_file))
    monkeypatch.setattr(
        store, "get_config", lambda: {"memory_persistor": {"type": "sqlite"}}
    )
    store.reset_for_tests()
    yield db_file
    store.reset_for_tests()


# ============================================================
# 建表
# ============================================================

def test_ensure_table_creates_only_config_table(sqlite_store):
    store.ensure_table()
    assert sqlite_store.exists()

    with store.get_engine().connect() as conn:
        names = {
            row[0]
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            )
        }
    assert RUNTIME_CONFIG_TABLE in names


def test_ensure_table_is_idempotent(sqlite_store):
    store.ensure_table()
    store.ensure_table()       # 第二次不能抛「表已存在」
    assert store.load_all() == {}


def test_create_all_only_touches_this_table(sqlite_store):
    """配置表不能顺手把同一个库里别的表也建出来。"""
    store.ensure_table()
    with store.get_engine().connect() as conn:
        names = {
            row[0]
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            )
        }
    assert names == {RUNTIME_CONFIG_TABLE}


# ============================================================
# 增删改查
# ============================================================

def test_upsert_inserts_then_updates(sqlite_store):
    store.upsert("KB_TOP_K", "5")
    assert store.load_all() == {"KB_TOP_K": "5"}

    store.upsert("KB_TOP_K", "8")
    # 同一 name 不能出现两行（uk_runtime_config_name 唯一约束）
    assert store.load_all() == {"KB_TOP_K": "8"}


def test_upsert_multiple_rows(sqlite_store):
    store.upsert("KB_TOP_K", "5")
    store.upsert("LOOP_TOOL_TIMEOUT", "45")
    assert store.load_all() == {"KB_TOP_K": "5", "LOOP_TOOL_TIMEOUT": "45"}


def test_remove_falls_back_to_env(sqlite_store):
    """删行的语义是「取消覆盖」，之后该值应回落到 .env / 默认。"""
    store.upsert("KB_TOP_K", "5")
    store.remove("KB_TOP_K")
    assert "KB_TOP_K" not in store.load_all()


def test_remove_missing_row_is_noop(sqlite_store):
    store.remove("NOT_THERE")          # 不该抛
    assert store.load_all() == {}


def test_value_may_be_empty_string(sqlite_store):
    """空串是合法值：它代表「本项覆盖为空」，不是「没配置」。"""
    store.upsert("LOOP_ROLLOUT_USERS", "")
    assert store.load_all() == {"LOOP_ROLLOUT_USERS": ""}


def test_long_value_survives_roundtrip(sqlite_store):
    """KB_DATASET_IDS 这类逗号串会很长，value 列必须存得住。"""
    long_value = ",".join(f"dataset-{i:04d}" for i in range(500))
    store.upsert("KB_DATASET_IDS", long_value)
    assert store.load_all()["KB_DATASET_IDS"] == long_value


def test_updated_at_is_written(sqlite_store):
    store.upsert("KB_TOP_K", "5")
    with store.get_engine().connect() as conn:
        value = conn.execute(
            text(f"SELECT updated_at FROM {RUNTIME_CONFIG_TABLE} WHERE name='KB_TOP_K'")
        ).scalar()
    assert value is not None


# ============================================================
# 方言兼容：不需要连 MySQL，只看生成的 DDL
# ============================================================

def _ddl(dialect) -> str:
    return str(CreateTable(RuntimeConfig.__table__).compile(dialect=dialect))


def test_sqlite_ddl_uses_rowid_primary_key():
    """SQLite 里 `INTEGER PRIMARY KEY` 就是 rowid 别名，天然自增，
    不会出现 AUTOINCREMENT 关键字（那是 `sqlite_autoincrement=True` 才加的）。"""
    ddl = _ddl(sqlite_dialect.dialect()).upper()
    assert "ID INTEGER NOT NULL" in ddl
    assert "PRIMARY KEY (ID)" in ddl


def test_mysql_ddl_uses_auto_increment():
    ddl = _ddl(mysql_dialect.dialect())
    assert "AUTO_INCREMENT" in ddl.upper()
    assert RUNTIME_CONFIG_TABLE in ddl


def test_mysql_ddl_has_no_sqlite_only_syntax():
    """确认没把 `INTEGER PRIMARY KEY AUTOINCREMENT` 这种 sqlite 写法漏到 mysql。"""
    ddl = _ddl(mysql_dialect.dialect()).upper()
    assert "AUTOINCREMENT" not in ddl.replace("AUTO_INCREMENT", "")


def test_mysql_ddl_has_value_column_wide_enough():
    ddl = _ddl(mysql_dialect.dialect()).upper()
    # value 必须是 TEXT；写成 VARCHAR 会让长配置值被静默截断
    assert "VALUE TEXT" in ddl or "VALUE  TEXT" in ddl


def test_both_dialects_share_same_unique_constraint():
    for dialect in (sqlite_dialect.dialect(), mysql_dialect.dialect()):
        ddl = _ddl(dialect).upper()
        assert "UK_RUNTIME_CONFIG_NAME" in ddl


# ============================================================
# 后端选择
# ============================================================

def test_mysql_backend_reuses_shared_engine(monkeypatch):
    """type=mysql 时必须复用 db/database.py 的连接池，而不是另开一个。"""
    class _FakeEngine:
        """只实现 reset_for_tests() 会用到的 dispose。"""

        def __init__(self) -> None:
            self.disposed = False

        def dispose(self) -> None:
            self.disposed = True

    fake_engine = _FakeEngine()

    # db.database 在导入期就要解析 mysql+pymysql 方言（本机没装 pymysql），
    # 直接往 sys.modules 塞假模块，避免触发真实的驱动导入。
    fake_database = types.ModuleType("db.database")
    fake_database.db = types.SimpleNamespace(engine=fake_engine)
    monkeypatch.setitem(sys.modules, "db.database", fake_database)
    monkeypatch.setattr(store, "_resolve_persistor_type", lambda: "mysql")
    store.reset_for_tests()

    try:
        # 关键断言：拿到的必须是共享连接池，不是配置表自己新开的
        assert store.get_engine() is fake_engine
    finally:
        store.reset_for_tests()


def test_json_backend_still_uses_sqlite(monkeypatch, tmp_path):
    """对话历史选 json 时，配置表仍要有落点，不能跟着失联。"""
    db_file = tmp_path / "cfg.db"
    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(db_file))
    monkeypatch.setattr(
        store, "get_config", lambda: {"memory_persistor": {"type": "json"}}
    )
    store.reset_for_tests()

    try:
        store.upsert("KB_TOP_K", "5")
        assert store.load_all() == {"KB_TOP_K": "5"}
    finally:
        store.reset_for_tests()


def test_missing_global_config_defaults_to_sqlite(monkeypatch, tmp_path):
    """部署包不带 global_config.json 时不能崩（pack.sh 会排除它）。"""
    db_file = tmp_path / "cfg.db"
    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(db_file))
    monkeypatch.setattr(store, "get_config", lambda: {})
    store.reset_for_tests()

    try:
        store.upsert("KB_TOP_K", "5")
        assert store.load_all() == {"KB_TOP_K": "5"}
    finally:
        store.reset_for_tests()

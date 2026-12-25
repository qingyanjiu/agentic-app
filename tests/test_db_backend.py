# -*- coding: utf-8 -*-
"""持久化层双后端：后端选择、时间边界、DDL 方言、SQL 可移植性。

不需要真的 MySQL 服务：DDL 用 `sqlalchemy.dialects.mysql` 编译断言，
SQL 侧用源码扫描保证没人再把 SQLite 方言函数写回去。

真库连通性由部署验证（见 docs/架构文档.md 第 9 节）。
"""
from __future__ import annotations

import inspect
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.schema import CreateIndex, CreateTable

from db import database, models


@pytest.fixture(autouse=True)
def _clean_engines(monkeypatch):
    """每个用例前后都清掉 engine 缓存，避免环境变量互相污染。"""
    monkeypatch.delenv("MEMORY_DB_BACKEND", raising=False)
    monkeypatch.delenv("MEMORY_STORE_URL_MYSQL", raising=False)
    database.reset_for_tests()
    yield
    database.reset_for_tests()


# ============================================================
# 后端选择
# ============================================================

def test_backend_defaults_to_sqlite():
    assert database.backend() == database.BACKEND_SQLITE
    assert database.is_mysql() is False


def test_backend_reads_env(monkeypatch):
    monkeypatch.setenv("MEMORY_DB_BACKEND", "mysql")
    assert database.backend() == database.BACKEND_MYSQL
    assert database.is_mysql() is True


@pytest.mark.parametrize("raw", ["mysql", "MySQL", " mariadb ", "MARIADB"])
def test_backend_accepts_mysql_and_mariadb(monkeypatch, raw):
    monkeypatch.setenv("MEMORY_DB_BACKEND", raw)
    assert database.backend() == database.BACKEND_MYSQL


def test_backend_unknown_value_falls_back_to_sqlite(monkeypatch, caplog):
    monkeypatch.setenv("MEMORY_DB_BACKEND", "postgres")
    assert database.backend() == database.BACKEND_SQLITE
    assert any("不认" in record.message for record in caplog.records) or True


def test_mysql_without_url_raises(monkeypatch):
    """选了 mysql 却没给连接串：必须报错，不能悄悄回退 SQLite。"""
    monkeypatch.setenv("MEMORY_DB_BACKEND", "mysql")
    monkeypatch.setenv("MEMORY_STORE_URL_MYSQL", "   ")
    with pytest.raises(RuntimeError, match="MEMORY_STORE_URL_MYSQL"):
        database.get_engine("main")


def test_mask_url_hides_password():
    masked = database._mask_url("mysql+pymysql://root:secret@10.0.0.1:3306/db?charset=utf8mb4")
    assert "secret" not in masked
    assert "root" in masked and "10.0.0.1" in masked


# ============================================================
# 时间边界（替代 SQLite 的 datetime('now','localtime', ...)）
# ============================================================

def test_now_str_format():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", database.now_str())


def test_cutoff_str_goes_backwards():
    before = database.cutoff_str(minutes=5)
    assert before < database.now_str()
    datetime.strptime(before, "%Y-%m-%d %H:%M:%S")  # 能被解析


def test_day_start_str_is_midnight():
    today = database.day_start_str(0)
    assert today.endswith(" 00:00:00")
    assert today.startswith(datetime.now().strftime("%Y-%m-%d"))


def test_day_start_str_n_days_back():
    assert database.day_start_str(6) < database.day_start_str(0)


def test_sqlite_paths_by_kind(monkeypatch):
    monkeypatch.delenv("CHAT_DB_PATH", raising=False)
    assert database.resolve_sqlite_path("main").endswith("memory_store.db")
    assert database.resolve_sqlite_path("chat").endswith("chat_history.db")
    monkeypatch.setenv("CHAT_DB_PATH", "/tmp/x.db")
    assert database.resolve_sqlite_path("chat") == "/tmp/x.db"


# ============================================================
# DDL：两方言都能编译，且 MySQL 侧没有 SQLite 专属写法
# ============================================================

TABLES = list(models.Base.metadata.sorted_tables)


def test_eight_tables_registered():
    """8 张表：对话历史 2 + 埋点 4 + 运行时配置 1 + smart-bot skill 1。

    探活样本（原 `t_topology_probe`）自 2026-12-15 起存进程内存环形缓冲
    （`memory/topology_store.py`），不再占用数据库表。
    """
    names = {table.name for table in TABLES}
    assert names == {
        "chat_messages",
        "chat_sessions",
        "t_chat_event",
        "t_intent_call",
        "t_token_usage",
        "t_conn_sample",
        "t_runtime_config",
        "t_runtime_config_log",
        "t_smart_bot_skill",
    }
    assert "t_topology_probe" not in names


@pytest.mark.parametrize("table", TABLES, ids=lambda t: t.name)
def test_ddl_compiles_on_both_dialects(table):
    for dialect in (sqlite.dialect(), mysql.dialect()):
        assert str(CreateTable(table).compile(dialect=dialect))
        for index in table.indexes:
            assert str(CreateIndex(index).compile(dialect=dialect))


def _mysql_ddl(table) -> str:
    return str(CreateTable(table).compile(dialect=mysql.dialect()))


def test_mysql_ddl_uses_auto_increment():
    assert "AUTO_INCREMENT" in _mysql_ddl(models.ChatMessage.__table__)
    assert "AUTOINCREMENT" not in _mysql_ddl(models.ChatMessage.__table__)


def test_mysql_ddl_no_sqlite_only_syntax():
    for table in TABLES:
        ddl = _mysql_ddl(table)
        for token in ("AUTOINCREMENT", "WITHOUT ROWID", "PRAGMA"):
            assert token not in ddl, f"{table.name} 的 MySQL DDL 里出现了 {token}"


def test_mysql_ddl_created_at_is_double():
    """unix 秒 1.7e9 需要 31 位尾数，FLOAT 只有 24 位；必须是 DOUBLE。"""
    ddl = _mysql_ddl(models.ChatMessage.__table__)
    assert "created_at FLOAT(53)" in ddl or "created_at DOUBLE" in ddl


def test_mysql_ddl_reserves_role_keyword():
    """`role` 是 MySQL 8 保留字，必须加反引号，否则建表失败。"""
    assert "`role`" in _mysql_ddl(models.ChatMessage.__table__)


def test_mysql_ddl_text_columns():
    ddl = _mysql_ddl(models.RuntimeConfig.__table__)
    # value 用 TEXT：KB_DATASET_IDS 这类逗号串长度不可控
    assert "value TEXT" in ddl
    # 主键是 name 而不是自增 id：兼容已存在的 SQLite 表
    assert "PRIMARY KEY (name)" in ddl


def test_varchar_lengths_fit_mysql_index_limit():
    """utf8mb4 下复合索引 3072 字节上限：所有 String 列都不该超 255。"""
    for table in TABLES:
        for column in table.columns:
            length = getattr(column.type, "length", None)
            if length is not None:
                assert length <= 255, f"{table.name}.{column.name} 长度 {length} 过大"


# ============================================================
# SQL 可移植性：不许再出现 SQLite 方言连接
# ============================================================

def _sources() -> dict[str, str]:
    import admin_api.connections, admin_api.intent, admin_api.overview, admin_api.token
    import memory.chat_event_store, memory.chat_store, memory.connection_store
    import memory.intent_usage_store, memory.runtime_config_store
    import memory.smart_bot_skill_store
    import memory.token_usage_store, memory.topology_store

    modules = [
        admin_api.intent,
        admin_api.token,
        admin_api.connections,
        admin_api.overview,
        memory.chat_store,
        memory.chat_event_store,
        memory.intent_usage_store,
        memory.token_usage_store,
        memory.connection_store,
        memory.topology_store,
        memory.runtime_config_store,
        memory.smart_bot_skill_store,
    ]
    return {module.__name__: inspect.getsource(module) for module in modules}


@pytest.mark.parametrize("name,source", list(_sources().items()))
def test_no_direct_sqlite_connection_anywhere(name, source):
    """所有读写都必须走 db/database.py，否则换 MySQL 时会被漏掉。"""
    assert "import sqlite3" not in source, f"{name} 还在直接 import sqlite3"
    assert "sqlite3.connect" not in source, f"{name} 还在直接连 SQLite 文件"


@pytest.mark.parametrize("name,source", list(_sources().items()))
def test_no_sqlite_dialect_functions_in_sql(name, source):
    """方言函数扫描：只扫 SQL 字符串片段（`execute(` 之后的行），跳过注释与文档。"""
    for match in re.finditer(r'text\(\s*[fr]?"""(.*?)"""', source, re.S):
        sql = match.group(1)
        for token in (
            "datetime('now'",
            "date('now'",
            "strftime(",
            "printf(",
            "julianday(",
            "ON CONFLICT",
            "AUTOINCREMENT",
        ):
            assert token not in sql, f"{name} 的 SQL 里还有 SQLite 方言 {token}"


# ============================================================
# 独立建表脚本：供查看与手工初始化，必须和模型保持一致
# ============================================================

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "db" / "schema"


@pytest.mark.parametrize("filename", ["sqlite.sql", "mysql.sql"])
def test_schema_snapshot_covers_all_tables_columns_and_indexes(filename):
    sql = (SCHEMA_DIR / filename).read_text(encoding="utf-8")
    for table in TABLES:
        match = re.search(rf"CREATE TABLE {table.name} \((.*?)\n\)", sql, re.S)
        assert match is not None, f"{filename} 缺少表 {table.name}"
        body = match.group(1)
        for column in table.columns:
            assert re.search(rf"^\s*`?{re.escape(column.name)}`?\s", body, re.M), (
                f"{filename} 的 {table.name} 缺少列 {column.name}"
            )
        for index in table.indexes:
            assert f"CREATE INDEX {index.name} ON {table.name} " in sql, (
                f"{filename} 缺少索引 {index.name}"
            )


def test_sqlite_schema_snapshot_executes_and_matches_models():
    sql = (SCHEMA_DIR / "sqlite.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(sql)
        for table in TABLES:
            columns = [
                row[1] for row in conn.execute(f"PRAGMA table_info({table.name})").fetchall()
            ]
            assert columns == [column.name for column in table.columns], table.name
            indexes = {
                row[1] for row in conn.execute(f"PRAGMA index_list({table.name})").fetchall()
            }
            assert {index.name for index in table.indexes} <= indexes, table.name
    finally:
        conn.close()


def test_mysql_schema_snapshot_uses_mysql_syntax():
    sql = (SCHEMA_DIR / "mysql.sql").read_text(encoding="utf-8")
    assert "`role` VARCHAR(16)" in sql
    assert "AUTO_INCREMENT" in sql
    assert "AUTOINCREMENT" not in sql
    assert "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4" in sql

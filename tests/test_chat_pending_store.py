# -*- coding: utf-8 -*-
"""追问态落库测试（`chat_sessions` 表 + ws_bridge 的读写接点）。

覆盖：
  1. 建表：`chat_sessions` 与 `chat_messages` 同库，主键是 (user_id, session_id)
  2. save_pending / load_pending 往返，覆盖写（一行一个会话，不是追加）
  3. pending=None 清空
  4. 会话隔离
  5. delete_session 连追问态一起删
  6. prune 按 updated_at 清会话行
  7. 坏 JSON / 字段对不上 → 按无追问态处理（不抛）
  8. NullChatStore（`:memory:`）不落盘
  9. ws_bridge：restore_pending 只读一次库、persist_pending 每轮覆盖写
"""
import json
import sqlite3
import time

from agent.loop import ws_bridge
from agent.loop.pipeline import Session
from agent.loop.router import Pending
from memory import chat_store


def _store(tmp_path, monkeypatch, name="chat.db") -> chat_store.ChatStore:
    """造一个指向 tmp_path 的真 SQLite store，并接管进程单例。"""
    path = str(tmp_path / name)
    monkeypatch.setenv("CHAT_DB_PATH", path)
    chat_store.reset_store()
    store = chat_store.get_store()
    assert store.path == path
    return store


def _schema(path: str) -> dict[str, list[str]]:
    conn = sqlite3.connect(path)
    try:
        tables = [
            row[0]
            for row in conn.execute("select name from sqlite_master where type='table'")
        ]
        columns = {}
        for table in tables:
            columns[table] = [
                row[1] for row in conn.execute(f"pragma table_info({table})")
            ]
        return columns
    finally:
        conn.close()


def _raw_pending(path: str) -> str | None:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute("select pending from chat_sessions").fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def _age_session_rows(path: str, days: float) -> None:
    """把会话行的 updated_at 改成 N 天前，用来触发 prune。"""
    stamp = time.time() - days * 86400
    conn = sqlite3.connect(path)
    try:
        conn.execute("update chat_sessions set updated_at = ?", (stamp,))
        conn.commit()
    finally:
        conn.close()


# ============================================================
# 1. 建表
# ============================================================
def test_chat_sessions_table_is_created(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    schema = _schema(store.path)
    assert "chat_sessions" in schema
    assert schema["chat_sessions"] == [
        "user_id",
        "session_id",
        "pending",
        "title",
        "created_at",
        "updated_at",
    ]
    # 消息表照旧存在，两张表在同一个库里
    assert "chat_messages" in schema


# ============================================================
# 2. 读写 / 覆盖写
# ============================================================
def test_save_and_load_pending_roundtrip(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    payload = {
        "tool": "person_status",
        "args": {"date": "today"},
        "missing": ["person_name"],
        "domain": "person",
        "original_query": "张三在哪",
    }
    store.save_pending("u1", "s1", payload)

    loaded = store.load_pending("u1", "s1")
    assert loaded == payload
    # 落库的是 JSON 文本，不是 Python repr
    assert json.loads(_raw_pending(store.path))["tool"] == "person_status"


def test_save_pending_overwrites_instead_of_appending(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})
    store.save_pending("u1", "s1", {"tool": "b", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})

    assert store.load_pending("u1", "s1")["tool"] == "b"
    schema = _schema(store.path)  # 仍然只有一行
    assert "chat_sessions" in schema
    conn = sqlite3.connect(store.path)
    try:
        assert conn.execute("select count(*) from chat_sessions").fetchone()[0] == 1
    finally:
        conn.close()


def test_save_pending_none_clears_the_column(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})
    store.save_pending("u1", "s1", None)

    assert store.load_pending("u1", "s1") is None
    assert _raw_pending(store.path) is None


def test_pending_is_isolated_per_session(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q1"})
    store.save_pending("u1", "s2", {"tool": "b", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q2"})
    store.save_pending("u2", "s1", {"tool": "c", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q3"})

    assert store.load_pending("u1", "s1")["tool"] == "a"
    assert store.load_pending("u1", "s2")["tool"] == "b"
    assert store.load_pending("u2", "s1")["tool"] == "c"
    assert store.load_pending("u2", "s2") is None


def test_load_pending_missing_session_returns_none(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    assert store.load_pending("nobody", "nosession") is None


# ============================================================
# 3. 清理
# ============================================================
def test_delete_session_also_removes_pending(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.append_messages("u1", "s1", [{"role": "user", "content": "在吗"}])
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})

    removed = store.delete_session("u1", "s1")
    assert removed == 1
    assert store.load_pending("u1", "s1") is None
    assert store.load("u1", "s1") == []


def test_prune_removes_stale_session_rows(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})
    _age_session_rows(store.path, days=40)

    assert store.prune() == 0          # 没有过期消息
    assert store.load_pending("u1", "s1") is None


def test_prune_keeps_fresh_session_rows(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})
    store.prune()
    assert store.load_pending("u1", "s1")["tool"] == "a"


# ============================================================
# 4. 坏数据不抛
# ============================================================
def test_load_pending_with_broken_json_returns_none(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})
    conn = sqlite3.connect(store.path)
    try:
        conn.execute("update chat_sessions set pending = '{not json'")
        conn.commit()
    finally:
        conn.close()

    assert store.load_pending("u1", "s1") is None


def test_load_pending_with_json_scalar_returns_none(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.save_pending("u1", "s1", {"tool": "a", "args": {}, "missing": [],
                                    "domain": "d", "original_query": "q"})
    conn = sqlite3.connect(store.path)
    try:
        conn.execute("update chat_sessions set pending = '\"just a string\"'")
        conn.commit()
    finally:
        conn.close()

    assert store.load_pending("u1", "s1") is None


# ============================================================
# 5. 不落盘实现
# ============================================================
def test_null_store_does_not_persist_pending(monkeypatch):
    monkeypatch.setenv("CHAT_DB_PATH", ":memory:")
    chat_store.reset_store()
    store = chat_store.get_store()
    assert isinstance(store, chat_store.NullChatStore)

    store.save_pending("u1", "s1", {"tool": "a"})
    assert store.load_pending("u1", "s1") is None


# ============================================================
# 6. ws_bridge 接点
# ============================================================
def _pending(tool: str = "person_status") -> Pending:
    return Pending(
        tool=tool,
        args={"date": "today"},
        missing=["person_name"],
        domain="person",
        original_query="张三在哪",
    )


def test_restore_pending_roundtrip(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    original = _pending()
    store.save_pending("u1", "s1", ws_bridge.asdict(original))

    session = Session(user_id="u1", session_id="s1")
    assert ws_bridge.restore_pending(session) is True
    assert session.pending == original
    assert session.pending_loaded is True


def test_restore_pending_without_data_returns_false(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch)
    session = Session(user_id="u1", session_id="s1")

    assert ws_bridge.restore_pending(session) is False
    assert session.pending is None
    # 没数据也算"读过"，不能每轮重复查库
    assert session.pending_loaded is True


def test_restore_pending_reads_db_only_once(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    session = Session(user_id="u1", session_id="s1")

    calls = {"n": 0}
    real = store.load_pending

    def counting(user_id, session_id):
        calls["n"] += 1
        return real(user_id, session_id)

    monkeypatch.setattr(store, "load_pending", counting)

    assert ws_bridge.restore_pending(session) is False
    assert ws_bridge.restore_pending(session) is False
    assert calls["n"] == 1


def test_restore_pending_ignores_unknown_shape(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    conn = sqlite3.connect(store.path)
    try:
        conn.execute(
            "insert into chat_sessions"
            " (user_id, session_id, pending, title, created_at, updated_at)"
            " values ('u1', 's1', ?, '', 1.0, 1.0)",
            (json.dumps({"unexpected_field": 1}),),
        )
        conn.commit()
    finally:
        conn.close()

    session = Session(user_id="u1", session_id="s1")
    assert ws_bridge.restore_pending(session) is False
    assert session.pending is None


def test_persist_pending_writes_then_clears(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    session = Session(user_id="u1", session_id="s1")

    session.pending = _pending()
    assert ws_bridge.persist_pending(session) == 1
    assert store.load_pending("u1", "s1")["tool"] == "person_status"

    # answered / aborted 之后 pipeline 会 clear_pending()，这一写要把库里的旧值清掉
    session.pending = None
    assert ws_bridge.persist_pending(session) == 0
    assert store.load_pending("u1", "s1") is None


def test_handle_path_persists_pending_across_store_reload(tmp_path, monkeypatch):
    """模拟重启：内存 Session 换了新的，追问态仍能从库里补回来。"""
    store = _store(tmp_path, monkeypatch)
    session = Session(user_id="u1", session_id="s1")
    session.pending = _pending()
    ws_bridge.persist_pending(session)

    restarted = Session(user_id="u1", session_id="s1")
    assert ws_bridge.restore_pending(restarted) is True
    assert restarted.pending.tool == "person_status"
    assert restarted.pending.missing == ["person_name"]

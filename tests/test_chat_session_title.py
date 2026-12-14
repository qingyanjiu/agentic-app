# -*- coding: utf-8 -*-
"""会话标题（T21 的 first_message 档）：`derive_title` + 写入时机。

规则：取会话首条 user 消息，去掉口语前缀、折叠空白、截到 20 字。
不调模型（那档留作以后可选项），所以天然可预期、可测。

覆盖：
  1. derive_title：去前缀 / 没前缀原样 / 超长截断 + 省略号 / 全是前缀退回原文 / 空
  2. append_messages 建会话行并把标题写进去
  3. 已有标题不再被后续轮次改写
  4. updated_at 跟着最后一条消息走；save_pending 不碰它
  5. 老库（没有 title 列）启动时自动 ALTER TABLE 补列
"""
import sqlite3
import time

from memory import chat_store

_PREFIX = "帮我查一下"


# ============================================================
# 1. derive_title
# ============================================================
def test_derive_title_strips_leading_chitchat():
    assert chat_store.derive_title("帮我查一下 5 楼有哪些监控设备") == "5 楼有哪些监控设备"
    assert chat_store.derive_title("请问，现在园区有多少人") == "现在园区有多少人"
    assert chat_store.derive_title("看看 14 楼的能耗") == "14 楼的能耗"


def test_derive_title_keeps_text_without_prefix():
    assert chat_store.derive_title("现在园区有多少人") == "现在园区有多少人"
    assert chat_store.derive_title("5楼有哪些监控") == "5楼有哪些监控"


def test_derive_title_collapses_whitespace():
    # 折叠空白后再去前缀：帮我 / 查一下 都被吃掉，只剩 "a b"
    assert chat_store.derive_title("  帮我   查一下  a\n b  ") == "a b"


def test_derive_title_truncates_to_limit():
    long_text = "帮我看一下" + "很" * 40
    out = chat_store.derive_title(long_text)
    assert out.endswith("…")
    assert len(out) == chat_store.TITLE_MAX_CHARS + 1


def test_derive_title_falls_back_when_only_prefix():
    # 只说了「帮我」：去掉前缀就空了 → 退回原文，不能产出空标题
    assert chat_store.derive_title("帮我") == "帮我"
    assert chat_store.derive_title("请问") == "请问"


def test_derive_title_empty_input():
    assert chat_store.derive_title("") == ""
    assert chat_store.derive_title("   \n ") == ""


# ============================================================
# 2. 写入时机
# ============================================================
def _store(tmp_path, monkeypatch, name="chat.db") -> chat_store.ChatStore:
    path = str(tmp_path / name)
    monkeypatch.setenv("CHAT_DB_PATH", path)
    chat_store.reset_store()
    store = chat_store.get_store()
    assert store.path == path
    return store


def _session_row(path: str):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "select user_id, session_id, title, updated_at from chat_sessions"
        ).fetchone()
    finally:
        conn.close()


def test_append_messages_sets_title_from_first_user_message(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.append_messages("u1", "s1", [
        {"role": "user", "content": "帮我查一下 5 楼有哪些监控设备"},
        {"role": "assistant", "content": "5 楼共 14 台。"},
    ])

    row = _session_row(store.path)
    assert row[2] == "5 楼有哪些监控设备"


def test_title_is_not_overwritten_on_later_turns(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.append_messages("u1", "s1", [
        {"role": "user", "content": "园区有多少人"},
        {"role": "assistant", "content": "753 人。"},
    ])
    store.append_messages("u1", "s1", [
        {"role": "user", "content": "那今天进了多少"},
        {"role": "assistant", "content": "472 人。"},
    ])

    assert _session_row(store.path)[2] == "园区有多少人"


def test_title_is_filled_when_first_write_has_no_user_message(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    # 只有 assistant（比如手工回填）：先建行、标题空
    store.append_messages("u1", "s1", [{"role": "assistant", "content": "只有回答"}])
    assert _session_row(store.path)[2] == ""

    # 后面来了 user 消息 → 把空标题补上
    store.append_messages("u1", "s1", [
        {"role": "user", "content": "请问园区有多少人"},
        {"role": "assistant", "content": "753 人。"},
    ])
    assert _session_row(store.path)[2] == "园区有多少人"


def test_updated_at_follows_last_message(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.append_messages("u1", "s1", [{"role": "user", "content": "第一轮"}])
    first_ts = _session_row(store.path)[3]

    time.sleep(0.01)
    store.append_messages("u1", "s1", [{"role": "user", "content": "第二轮"}])
    assert _session_row(store.path)[3] > first_ts


def test_save_pending_does_not_touch_updated_at(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.append_messages("u1", "s1", [{"role": "user", "content": "第一轮"}])
    before = _session_row(store.path)[3]

    time.sleep(0.01)
    store.save_pending("u1", "s1", {"tool": "person_status", "args": {},
                                    "missing": ["person_name"], "domain": "person",
                                    "original_query": "张三在哪"})
    assert _session_row(store.path)[3] == before


# ============================================================
# 3. 老库补列
# ============================================================
def test_old_db_without_title_gets_column_added(tmp_path, monkeypatch):
    from db import database

    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE chat_sessions ("
        " user_id VARCHAR(64) NOT NULL,"
        " session_id VARCHAR(64) NOT NULL,"
        " pending TEXT,"
        " created_at FLOAT NOT NULL,"
        " updated_at FLOAT NOT NULL,"
        " PRIMARY KEY (user_id, session_id))"
    )
    now = time.time()
    conn.execute(
        "INSERT INTO chat_sessions VALUES ('u1','s1',NULL,?,?)", (now, now)
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("CHAT_DB_PATH", path)
    chat_store.reset_store()
    database.reset_for_tests()
    store = chat_store.get_store()

    conn = sqlite3.connect(store.path)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(chat_sessions)")]
    finally:
        conn.close()
    assert "title" in cols

    # 老数据还在，新列默认空串
    assert _session_row(store.path) == ("u1", "s1", "", now)

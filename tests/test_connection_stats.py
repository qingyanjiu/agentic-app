# -*- coding: utf-8 -*-
"""在线连接计数：ConnectionManager 的口径与 `/admin/api/connections` 聚合。

这些用例直接调函数，不起 HTTP 服务；数据库一律指向 tmp_path，
绝不动仓库里的 `memory_store.db`。
"""
from __future__ import annotations

import re

import pytest

from memory import connection_store
from utils.connection_manager import ConnectionManager


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """采样表指到临时库，并重置建表标记。"""
    path = tmp_path / "conn.db"
    monkeypatch.setattr(connection_store, "MEMORY_STORE_PATH_SQLITE", str(path))
    monkeypatch.setattr(connection_store, "_ready", False)
    from admin_api import connections as conn_api

    monkeypatch.setattr(conn_api, "MEMORY_STORE_PATH_SQLITE", str(path))
    return path


@pytest.fixture
def fresh_manager(monkeypatch):
    """接口用独立的 manager，避免和其他用例共享进程内状态。"""
    from admin_api import connections as conn_api

    m = ConnectionManager()
    monkeypatch.setattr(conn_api, "manager", m)
    return m


# ============================================================
# ConnectionManager
# ============================================================

def test_register_counts_connections_and_dedupes_users():
    m = ConnectionManager()
    a = m.register("u1")
    b = m.register("u1")      # 同一用户第二个标签页
    c = m.register("u2")

    stats = m.stats()
    assert stats["connections"] == 3
    assert stats["users"] == 2          # 按 user_id 去重
    assert stats["opened_total"] == 3   # 累计建立过 3 条

    m.unregister(b)
    stats = m.stats()
    assert stats["connections"] == 2
    assert stats["users"] == 2          # u1 还有一条连接
    assert stats["opened_total"] == 3   # 注销不回退累计

    m.unregister("not-exist")           # 重复/未知 id 不报错
    m.unregister(c)
    assert m.stats()["users"] == 1


def test_register_rolls_over_at_new_day():
    m = ConnectionManager()
    m.register("u1")
    m.register("u2")
    assert m.stats()["opened_total"] == 2

    # 模拟跨天：日期变了，今日累计要从 0 重新算
    m._day = "2000-01-01"
    m.register("u3")
    assert m.stats()["opened_total"] == 1


def test_restore_opened_total_only_increases():
    m = ConnectionManager()
    m.restore_opened_total(9)
    assert m.stats()["opened_total"] == 9

    # 库里旧值不能把进程内已经更靠后的计数拉回去
    m.restore_opened_total(3)
    assert m.stats()["opened_total"] == 9

    m.restore_opened_total(None)
    assert m.stats()["opened_total"] == 9


# ============================================================
# /admin/api/connections
# ============================================================

def test_endpoint_reports_live_peak_and_curve(temp_db, fresh_manager):
    from admin_api import connections as conn_api

    fresh_manager.register("u1")
    fresh_manager.register("u2")
    connection_store.record_sample(connections=2, users=2, opened_total=2)
    connection_store.record_sample(connections=5, users=3, opened_total=9)

    payload = conn_api.connections(minutes=120)
    data = payload["data"]

    assert payload["msg"] == "ok"
    assert data["connections"] == 2            # 当前实时值
    assert data["users"] == 2
    assert data["today_peak"] == 5             # 采样峰值
    assert data["today_total"] == 9            # 按累计（库里的值更大）
    assert data["window_minutes"] == 120
    assert max(point["connections"] for point in data["curve"]) == 5
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", data["curve"][0]["ts"])


def test_endpoint_peak_falls_back_to_live_without_samples(temp_db, fresh_manager):
    from admin_api import connections as conn_api

    fresh_manager.register("u1")
    fresh_manager.register("u1")
    fresh_manager.register("u2")

    data = conn_api.connections()["data"]

    assert data["connections"] == 3
    assert data["today_peak"] == 3
    assert data["today_total"] == 3
    assert data["curve"] == []


def test_endpoint_works_when_table_missing(tmp_path, monkeypatch, fresh_manager):
    """刚部署还没采到第一个点：当前值照常返回，曲线为空。"""
    from admin_api import connections as conn_api

    monkeypatch.setattr(
        conn_api, "MEMORY_STORE_PATH_SQLITE", str(tmp_path / "nope.db")
    )
    fresh_manager.register("u1")

    payload = conn_api.connections()
    data = payload["data"]

    assert payload["msg"] == "no data"
    assert data["connections"] == 1
    assert data["today_peak"] == 1
    assert data["curve"] == []


def test_latest_opened_total_today(temp_db):
    assert connection_store.latest_opened_total_today() == 0

    connection_store.record_sample(connections=1, users=1, opened_total=7)
    connection_store.record_sample(connections=2, users=1, opened_total=11)

    assert connection_store.latest_opened_total_today() == 11

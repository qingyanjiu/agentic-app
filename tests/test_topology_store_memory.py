"""逐跳探活样本改内存环形缓冲后的单测（`memory/topology_store.py`）。

2026-12-15：`t_topology_probe` 表删除，样本存进程内存；顺带覆盖
`TOPOLOGY_PROBE_ENABLED` 开关与 `/system/topology` 的 `instance` 字段。
"""
import asyncio
import socket

import pytest

from admin_api import topology as topo
from memory import topology_store as store
from utils import topology_probe as probe


@pytest.fixture(autouse=True)
def _clean_rings():
    store.clear()
    yield
    store.clear()


# ----------------------------------------------------------------------
# 写入 / 读取
# ----------------------------------------------------------------------


def test_record_then_latest_server_roundtrip():
    assert store.record(hop="agent", ok=True, latency_ms=12, detail={"url": "http://a/"}) is True
    row = store.latest_server("agent", 60)
    assert row is not None
    assert row["hop"] == "agent"
    assert row["ok"] == 1
    assert row["latency_ms"] == 12
    assert row["detail"] == '{"url":"http://a/"}'
    assert len(row["ts"]) == 19
    assert row["id"] >= 1
    assert "_epoch" not in row


def test_latest_server_none_when_empty():
    assert store.latest_server("mcp", 60) is None


def test_latest_server_uses_newest_row():
    store.record(hop="sidecar", ok=True, latency_ms=10)
    store.record(hop="sidecar", ok=True, latency_ms=20)
    assert store.latest_server("sidecar", 60)["latency_ms"] == 20


def test_latest_server_expires_out_of_window():
    store.record(hop="agent", ok=True, latency_ms=5)
    store._rings[("agent", "server")][0]["_epoch"] -= 3600
    assert store.latest_server("agent", 30) is None


def test_latest_server_ignores_non_server_source():
    store.record(hop="platform", ok=True, latency_ms=5, source="sidecar")
    assert store.latest_server("platform", 60) is None


def test_sources_are_isolated():
    store.record(hop="platform", ok=True, latency_ms=1, source="server")
    store.record(hop="platform", ok=False, source="sidecar")
    assert store.latest_server("platform", 60)["latency_ms"] == 1
    rows = store.recent_samples("platform", source="sidecar")
    assert len(rows) == 1 and rows[0]["ok"] == 0


# ----------------------------------------------------------------------
# 批量 / 窗口 / 容量
# ----------------------------------------------------------------------


def test_record_many_keeps_failed_samples_without_latency():
    written = store.record_many(
        [(True, 30), (False, 99)], hop="platform", source="sidecar", detail={"batch": True}
    )
    assert written == 2
    rows = store.recent_samples("platform", source="sidecar", minutes=5, limit=10)
    assert len(rows) == 2
    # 新的在前：最后写的 (False, 99) 排第一，且失败样本不带 latency
    assert rows[0]["ok"] == 0
    assert rows[0]["latency_ms"] is None
    assert rows[1]["ok"] == 1
    assert rows[1]["latency_ms"] == 30
    assert rows[0]["detail"] == '{"batch":true}'


def test_record_many_respects_max_rows():
    assert store.record_many([(True, 1)] * 5, hop="platform", source="sidecar", max_rows=2) == 2
    assert len(store.recent_samples("platform", source="sidecar", limit=100)) == 2


def test_record_many_empty_returns_zero():
    assert store.record_many([], hop="platform", source="sidecar") == 0


def test_recent_samples_window_filters_old_rows():
    store.record(hop="platform", ok=True, latency_ms=5, source="sidecar")
    store.record(hop="platform", ok=True, latency_ms=6, source="sidecar")
    store._rings[("platform", "sidecar")][0]["_epoch"] -= 600  # 10 分钟前，出 5 分钟窗口
    rows = store.recent_samples("platform", source="sidecar", minutes=5, limit=10)
    assert [r["latency_ms"] for r in rows] == [6]


def test_recent_samples_limit_and_newest_first():
    for i in range(5):
        store.record(hop="frontend", ok=True, latency_ms=i, source="server")
    rows = store.recent_samples("frontend", source="server", limit=2)
    assert [r["latency_ms"] for r in rows] == [4, 3]


def test_recent_samples_unknown_hop_empty():
    assert store.recent_samples("nope", source="server") == []


def test_ring_capacity_caps_rows_and_drops_oldest():
    for i in range(store.RING_CAPACITY + 5):
        store.record(hop="sidecar", ok=True, latency_ms=i)
    ring = store._rings[("sidecar", "server")]
    assert len(ring) == store.RING_CAPACITY
    assert ring[0]["latency_ms"] == 5  # 前 5 条被挤掉


def test_cleanup_is_noop():
    store.record(hop="agent", ok=True, latency_ms=1)
    assert store.cleanup() == 0
    assert store.latest_server("agent", 60) is not None


def test_clear_empties_every_ring():
    store.record(hop="agent", ok=True, latency_ms=1)
    store.record(hop="sidecar", ok=True, latency_ms=1)
    store.clear()
    assert store.latest_server("agent", 60) is None
    assert store._rings == {}


# ----------------------------------------------------------------------
# 坏数据 / 静默
# ----------------------------------------------------------------------


def test_record_swallows_unserializable_detail():
    """detail 序列化不了时只返回 False（记 debug），不能抛出去影响主链路。"""
    assert store.record(hop="agent", ok=True, latency_ms=1, detail={"x": object()}) is False
    assert store.latest_server("agent", 60) is None


def test_detail_none_stays_none():
    store.record(hop="agent", ok=True, latency_ms=1)
    assert store.latest_server("agent", 60)["detail"] is None


# ----------------------------------------------------------------------
# 开关 + instance
# ----------------------------------------------------------------------


def test_probe_enabled_default_on(monkeypatch):
    monkeypatch.delenv("TOPOLOGY_PROBE_ENABLED", raising=False)
    assert probe.probe_enabled() is True


def test_probe_enabled_blank_counts_as_on(monkeypatch):
    monkeypatch.setenv("TOPOLOGY_PROBE_ENABLED", "   ")
    assert probe.probe_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "off", "no", " FALSE "])
def test_probe_enabled_off_values(monkeypatch, value):
    monkeypatch.setenv("TOPOLOGY_PROBE_ENABLED", value)
    assert probe.probe_enabled() is False


def test_start_sampler_skips_when_disabled(monkeypatch):
    monkeypatch.setenv("TOPOLOGY_PROBE_ENABLED", "0")
    monkeypatch.setattr(probe, "_sampler_task", None)
    assert probe.start_sampler() is None


def test_instance_id_prefers_env(monkeypatch):
    monkeypatch.setenv("INSTANCE_ID", "agent-1")
    assert topo.instance_id() == "agent-1"


def test_instance_id_falls_back_to_hostname(monkeypatch):
    monkeypatch.delenv("INSTANCE_ID", raising=False)
    assert topo.instance_id() == socket.gethostname()


def test_system_topology_exposes_instance(monkeypatch):
    monkeypatch.setenv("INSTANCE_ID", "agent-9")
    monkeypatch.setattr(topo, "recent_samples", lambda *a, **kw: [])
    monkeypatch.setattr(topo, "latest_server", lambda *a, **kw: None)
    data = asyncio.run(topo.system_topology())["data"]
    assert data["instance"] == "agent-9"
    assert data["interval_s"] > 0
    assert len(data["hops"]) == 5

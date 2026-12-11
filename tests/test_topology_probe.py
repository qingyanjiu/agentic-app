# -*- coding: utf-8 -*-
"""逐跳探活：前端站点服务端探测 + client 跳兜底。

重点验证一件事：页面没人打开时，client 跳不该被显示成「链路故障」。
覆盖三条路径 ——
  1. 有浏览器上报：优先用浏览器数据，不被兜底覆盖；
  2. 无上报但配了 TOPOLOGY_FRONTEND_URL：用服务端探前端站点的结果兜底；
  3. 无上报且没配地址：如实标 no-samples，不拿旧数字或 0 冒充。
"""
import asyncio

import pytest

import admin_api.topology as topo
import utils.topology_probe as probe


# ----------------------------------------------------------------------
# utils/topology_probe.py：地址读取 + 探测结果
# ----------------------------------------------------------------------
def test_frontend_url_reads_env(monkeypatch):
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "  http://fe.local/  ")
    assert probe.frontend_url() == "http://fe.local/"


def test_frontend_url_blank_when_unset(monkeypatch):
    monkeypatch.delenv("TOPOLOGY_FRONTEND_URL", raising=False)
    assert probe.frontend_url() == ""


def test_probe_frontend_unconfigured(monkeypatch):
    """没配地址：返回 unconfigured，不拿 0ms 冒充。"""
    monkeypatch.delenv("TOPOLOGY_FRONTEND_URL", raising=False)
    ok, ms, detail = asyncio.run(probe._probe_frontend())
    assert ok is False
    assert ms is None
    assert detail == {"mode": "unconfigured"}


def _install_fake_httpx(monkeypatch, status_code: int):
    class _Response:
        def __init__(self, status: int) -> None:
            self.status_code = status

    class _Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return _Response(status_code)

    monkeypatch.setattr(probe.httpx, "AsyncClient", _Client)


def test_probe_frontend_ok(monkeypatch):
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "http://fe.local/")
    _install_fake_httpx(monkeypatch, 200)

    ok, ms, detail = asyncio.run(probe._probe_frontend())
    assert ok is True
    assert ms is not None and ms >= 0
    assert detail["mode"] == "server-probe"
    assert detail["status"] == 200


def test_probe_frontend_4xx_counts_as_reachable(monkeypatch):
    """根路径要求登录回 401 是正常的，站点本身可达。"""
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "http://fe.local/")
    _install_fake_httpx(monkeypatch, 401)

    ok, _, detail = asyncio.run(probe._probe_frontend())
    assert ok is True
    assert detail["status"] == 401


def test_probe_frontend_5xx_is_failure(monkeypatch):
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "http://fe.local/")
    _install_fake_httpx(monkeypatch, 502)

    ok, _, detail = asyncio.run(probe._probe_frontend())
    assert ok is False
    assert detail["status"] == 502


# ----------------------------------------------------------------------
# admin_api/topology.py：client 跳的三条路径
# ----------------------------------------------------------------------
def _client_hop_of(data: dict) -> dict:
    return next(h for h in data["hops"] if h["id"] == "client")


def _stub_hops(monkeypatch, *, client_rows, frontend_row=None, latest_default=None):
    """把读库的三处都换掉，避免测试碰到真实 SQLite。"""
    monkeypatch.setattr(topo, "client_samples", lambda *a, **kw: client_rows)
    monkeypatch.setattr(topo, "recent_samples", lambda *a, **kw: [])

    def fake_latest(hop: str, max_age: int):
        if hop == "frontend":
            return frontend_row
        return latest_default

    monkeypatch.setattr(topo, "latest_server", fake_latest)


def test_client_hop_prefers_browser_samples(monkeypatch):
    """有浏览器上报时，兜底不能覆盖真实数据。"""
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "http://fe.local/")
    _stub_hops(
        monkeypatch,
        client_rows=[{"latency_ms": 42, "detail": '{"ttfb_ms": 42}'}],
        frontend_row={"ok": 1, "latency_ms": 999, "detail": None},
    )

    hop = _client_hop_of(asyncio.run(topo.system_topology())["data"])
    assert hop["latency_ms"] == 42
    assert hop["source"] == "client"


def test_client_hop_falls_back_to_frontend_probe(monkeypatch):
    """没有浏览器上报，但配了前端地址：用服务端探测兜底并标明来源。"""
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "http://fe.local/")
    _stub_hops(
        monkeypatch,
        client_rows=[],
        frontend_row={
            "ok": 1,
            "latency_ms": 88,
            "detail": '{"url": "http://fe.local/", "status": 200, "mode": "server-probe"}',
        },
    )

    hop = _client_hop_of(asyncio.run(topo.system_topology())["data"])
    assert hop["latency_ms"] == 88
    assert hop["source"] == "server-probe"
    assert hop["detail"]["mode"] == "server-probe-fallback"
    assert hop["detail"]["url"] == "http://fe.local/"


def test_client_hop_reports_no_samples_when_nothing_available(monkeypatch):
    """既没上报也没配地址：如实标 no-samples。"""
    monkeypatch.delenv("TOPOLOGY_FRONTEND_URL", raising=False)
    _stub_hops(monkeypatch, client_rows=[])

    hop = _client_hop_of(asyncio.run(topo.system_topology())["data"])
    assert hop["latency_ms"] is None
    assert hop["status"] == "down"
    assert hop["source"] == "client"
    assert hop["detail"]["mode"] == "no-samples"


def test_client_hop_ignores_stale_frontend_failure(monkeypatch):
    """前端探测失败（ok=0）时不兜底，避免把失败当延迟展示。"""
    monkeypatch.setenv("TOPOLOGY_FRONTEND_URL", "http://fe.local/")
    _stub_hops(
        monkeypatch,
        client_rows=[],
        frontend_row={"ok": 0, "latency_ms": None, "detail": '{"mode": "server-probe"}'},
    )

    hop = _client_hop_of(asyncio.run(topo.system_topology())["data"])
    assert hop["latency_ms"] is None
    assert hop["detail"]["mode"] == "no-samples"

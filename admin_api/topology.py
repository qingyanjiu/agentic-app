"""逐跳探活：客户端上报 + 大屏合并读取。

大屏只画 5 跳：浏览器 / nginx / Agent / MCP / 业务平台。

- 浏览器、nginx 只有前端能测：tf_park_ue 每 10 秒打一次 `/admin/api/ping`
  （带 `cache: no-store`），用 `PerformanceResourceTiming` 和 `Server-Timing`
  取分段耗时，再 POST 到 `/admin/api/client-probe`；
- Agent、MCP、业务平台由 `utils/topology_probe.py` 后台探测。

三个端点：

    GET  /admin/api/ping             客户端探针目标，204 + Server-Timing
    POST /admin/api/client-probe     浏览器上报，写 t_topology_probe
    GET  /admin/api/system/topology  合并 5 跳，供大屏 10s 轮询

鉴权：

- `ping` / `client-probe` 只校验服务令牌 `X-Admin-Token`（由 tf_park_ue 的
  nginx 在服务端注入，浏览器不持有）；
- `system/topology` 与大屏其它接口一致：服务令牌 + 大屏口令。

状态阈值统一在这里算：`<150ms` ok、`150–400ms` warn、`≥400ms` 或失败 down。
前端不再各算一套，避免三端口径漂移。
"""
from __future__ import annotations

import asyncio
import json
import statistics
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from admin_api.auth import require_admin_token, require_screen_access
from memory.topology_store import client_samples, latest_server, record
from utils.topology_probe import probe_interval

router = APIRouter(prefix="/admin/api", tags=["admin"])

STATUS_OK_MS = 150
STATUS_WARN_MS = 400
CLIENT_WINDOW_MINUTES = 5
CLIENT_SAMPLE_LIMIT = 200
CLIENT_RATE_LIMIT_SECONDS = 5.0

# 同一 client_id 5 秒内只收一条；字典定期清掉一分钟没上报的客户端
_last_seen: dict[str, float] = {}
_last_seen_lock = threading.Lock()


class ClientProbe(BaseModel):
    """浏览器上报体：只含耗时，不含 token、会话内容或页面地址。"""

    client_id: str = Field(default="", max_length=64)
    ttfb_ms: float | None = None
    dns_ms: float | None = None
    tcp_ms: float | None = None
    tls_ms: float | None = None
    queue_ms: float | None = None
    # tf_park_ue 从 Server-Timing 解析出的原始值：
    # request_ms = nginx $request_time（整段请求，已含上游）；
    # upstream_ms = $upstream_response_time
    server: dict[str, float | None] | None = None


def _clamp_ms(value: Any) -> int | None:
    """把上报值收敛到 0–60000 的整数；非法/负数/NaN 一律当没采到。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0:  # NaN / 负数
        return None
    return int(min(number, 60000))


def _status_of(latency_ms: int | None) -> str:
    if latency_ms is None:
        return "down"
    if latency_ms < STATUS_OK_MS:
        return "ok"
    if latency_ms < STATUS_WARN_MS:
        return "warn"
    return "down"


def _parse_detail(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _rate_limited(client_id: str) -> bool:
    now = time.monotonic()
    with _last_seen_lock:
        last = _last_seen.get(client_id)
        if last is not None and now - last < CLIENT_RATE_LIMIT_SECONDS:
            return True
        _last_seen[client_id] = now
        if len(_last_seen) > 5000:
            cutoff = now - 60
            for key in [k for k, v in _last_seen.items() if v < cutoff]:
                _last_seen.pop(key, None)
    return False


@router.get("/ping", dependencies=[Depends(require_admin_token)])
def ping() -> Response:
    """客户端探针目标：只回 204 和一个自耗时头，不做任何业务。"""
    started = time.perf_counter()
    elapsed = max(0.0, (time.perf_counter() - started) * 1000)
    return Response(
        status_code=204,
        headers={"Server-Timing": f"agent;dur={elapsed:.1f}"},
    )


@router.post(
    "/client-probe",
    status_code=204,
    dependencies=[Depends(require_admin_token)],
)
async def client_probe(body: ClientProbe) -> Response:
    """接收浏览器上报；按 client_id 限频，字段做范围校验后落库。"""
    client_id = (body.client_id or "").strip()[:64] or "anonymous"
    if _rate_limited(client_id):
        return Response(status_code=204)

    server = body.server or {}
    ttfb = _clamp_ms(body.ttfb_ms)
    request_ms = _clamp_ms(server.get("request_ms"))
    upstream_ms = _clamp_ms(server.get("upstream_ms"))

    # nginx 段 = 整个请求耗时 − 上游耗时。
    # 注意 $request_time 已经包含上游，不能直接拿它当 nginx 段，否则会重复扣减。
    nginx_ms = (
        max(0, request_ms - upstream_ms)
        if request_ms is not None and upstream_ms is not None
        else None
    )

    detail = {
        "ttfb_ms": ttfb,
        "dns_ms": _clamp_ms(body.dns_ms),
        "tcp_ms": _clamp_ms(body.tcp_ms),
        "tls_ms": _clamp_ms(body.tls_ms),
        "queue_ms": _clamp_ms(body.queue_ms),
        "request_ms": request_ms,
        "nginx_ms": nginx_ms,
        "upstream_ms": upstream_ms,
    }

    # 浏览器段 = 总 TTFB − nginx 整段请求耗时（request_ms 已包含上游）
    browser_ms = None
    if ttfb is not None:
        browser_ms = max(0, ttfb - request_ms) if request_ms is not None else ttfb

    if browser_ms is not None:
        await asyncio.to_thread(
            record,
            hop="browser",
            ok=True,
            latency_ms=browser_ms,
            source="client",
            detail=detail,
        )
    if nginx_ms is not None:
        await asyncio.to_thread(
            record,
            hop="nginx",
            ok=True,
            latency_ms=nginx_ms,
            source="client",
            detail=detail,
        )
    return Response(status_code=204)


@router.get("/system/topology", dependencies=[Depends(require_screen_access)])
async def system_topology() -> dict[str, Any]:
    """合并 5 跳：客户端近 5 分钟 P50 + 服务端最新样本。"""
    interval = probe_interval()
    max_age = max(int(interval * 3), 30)

    browser_rows = await asyncio.to_thread(
        client_samples, "browser", CLIENT_WINDOW_MINUTES, CLIENT_SAMPLE_LIMIT
    )
    nginx_rows = await asyncio.to_thread(
        client_samples, "nginx", CLIENT_WINDOW_MINUTES, CLIENT_SAMPLE_LIMIT
    )

    def _client_hop(hop: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        values = [
            int(row["latency_ms"])
            for row in rows
            if row.get("latency_ms") is not None
        ]
        latency = int(statistics.median(values)) if values else None
        return {
            "id": hop,
            "latency_ms": latency,
            "status": _status_of(latency),
            "source": "client",
            "detail": _parse_detail(rows[0].get("detail")) if rows else None,
        }

    hops: list[dict[str, Any]] = [
        _client_hop("browser", browser_rows),
        _client_hop("nginx", nginx_rows),
    ]

    for hop in ("agent", "mcp", "platform"):
        row = await asyncio.to_thread(latest_server, hop, max_age)
        ok = bool(row and row.get("ok"))
        latency = (
            int(row["latency_ms"])
            if ok and row is not None and row.get("latency_ms") is not None
            else None
        )
        hops.append(
            {
                "id": hop,
                "latency_ms": latency,
                "status": _status_of(latency) if ok else "down",
                "source": "server",
                "detail": _parse_detail(row.get("detail")) if row else None,
            }
        )

    data = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "interval_s": interval,
        "thresholds": {"ok": STATUS_OK_MS, "warn": STATUS_WARN_MS},
        "client_samples_5m": len(browser_rows),
        "hops": hops,
    }
    return {"code": 0, "data": data, "msg": "ok"}

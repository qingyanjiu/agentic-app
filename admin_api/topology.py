"""逐跳探活：客户端上报 + 大屏合并读取。

大屏只画 5 跳：客户端 / sidecar / Agent / MCP / 业务平台。

- 客户端只有前端能测：tf_park_ue 每 10 秒打一次 `/admin/api/ping`
  （带 `cache: no-store`），用 `PerformanceResourceTiming` 和 `Server-Timing`
  取分段耗时，再 POST 到 `/admin/api/client-probe`。页面没人打开就没有样本，
  此时回退到服务端对前端站点的主动探测（`TOPOLOGY_FRONTEND_URL`）；
- sidecar、Agent、MCP 由 `utils/topology_probe.py` 后台探测；
- 业务平台有两路数据，优先真实流量：
  1. mcp-sidecar 每次调用平台都记耗时，每 10 秒打包 POST 到
     `/admin/api/platform-probe`，大屏取近 5 分钟 P50；
  2. 没人用业务功能时，sidecar 的 `PlatformProbeScheduler` 每 10 秒探一次
     认证接口（空凭据，4xx 即算可达），同样走 platform-probe 上报；
  3. 两路都没有时才回退到 agent 侧的合成探针 `TOPOLOGY_PLATFORM_URL`。

四个端点：

    GET  /admin/api/ping              客户端探针目标，204 + Server-Timing
    POST /admin/api/client-probe      客户端上报，写 t_topology_probe
    POST /admin/api/platform-probe    sidecar 真实平台调用样本批量上报
    GET  /admin/api/system/topology   合并 5 跳，供大屏 10s 轮询

鉴权：

- `ping` / `client-probe` / `platform-probe` 只校验服务令牌 `X-Admin-Token`
  （由 tf_park_ue 的 nginx 在服务端注入，浏览器不持有；sidecar 在容器网络内
  直接带该头上报）；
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
from memory.topology_store import (
    client_samples,
    latest_server,
    recent_samples,
    record,
    record_many,
)
from utils.topology_probe import frontend_url, platform_url, probe_interval

router = APIRouter(prefix="/admin/api", tags=["admin"])

STATUS_OK_MS = 150
STATUS_WARN_MS = 400
CLIENT_WINDOW_MINUTES = 5
CLIENT_SAMPLE_LIMIT = 200
CLIENT_RATE_LIMIT_SECONDS = 5.0
PLATFORM_WINDOW_MINUTES = 5
PLATFORM_SAMPLE_LIMIT = 1000
PLATFORM_BATCH_LIMIT = 500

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


class PlatformProbeSample(BaseModel):
    """sidecar 记下的单次平台调用：只有成败和耗时，不含 URL / 参数 / 响应。"""

    ok: bool = True
    latency_ms: float | None = None


class PlatformProbeReport(BaseModel):
    """sidecar 每 10 秒打包一次；单批上限在 handler 里截断，防止误配打爆库。"""

    samples: list[PlatformProbeSample] = Field(default_factory=list)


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


def _p95(values: list[int]) -> int:
    """最近秩 P95（样本量小，不引入额外依赖）。"""
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return ordered[index]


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
    """接收客户端上报；按 client_id 限频，字段做范围校验后落库。"""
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

    # 客户端段 = 总 TTFB − nginx 整段请求耗时（request_ms 已包含上游）。
    # 大屏不再单列 nginx 节点：nginx 自身耗时只写进 detail，不单独落 hop。
    client_ms = None
    if ttfb is not None:
        client_ms = max(0, ttfb - request_ms) if request_ms is not None else ttfb

    if client_ms is not None:
        await asyncio.to_thread(
            record,
            hop="client",
            ok=True,
            latency_ms=client_ms,
            source="client",
            detail=detail,
        )
    return Response(status_code=204)


@router.post(
    "/platform-probe",
    status_code=204,
    dependencies=[Depends(require_admin_token)],
)
async def platform_probe(body: PlatformProbeReport) -> Response:
    """mcp-sidecar 上报真实平台调用样本。

    sidecar 在每次调用业务平台时计时，每 10 秒把这一窗口的样本打包发过来；
    这里只做范围校验和批量落库，状态阈值仍由 `system/topology` 统一计算。
    失败样本保留 `ok=0, latency_ms=null`，用于区分「没有流量」和「调用全失败」。
    """
    rows: list[tuple[bool, int | None]] = []
    for sample in body.samples[-PLATFORM_BATCH_LIMIT:]:
        latency = _clamp_ms(sample.latency_ms)
        ok = bool(sample.ok) and latency is not None
        rows.append((ok, latency if ok else None))

    if rows:
        await asyncio.to_thread(
            record_many,
            rows,
            hop="platform",
            source="sidecar",
            max_rows=PLATFORM_BATCH_LIMIT,
        )
    return Response(status_code=204)


async def _platform_hop(max_age: int) -> dict[str, Any]:
    """业务平台跳：真实调用样本优先，合成探针只在窗口内无流量时兜底。"""
    rows = await asyncio.to_thread(
        recent_samples,
        "platform",
        "sidecar",
        PLATFORM_WINDOW_MINUTES,
        PLATFORM_SAMPLE_LIMIT,
    )
    total = len(rows)
    values = [
        int(row["latency_ms"])
        for row in rows
        if row.get("latency_ms") is not None
    ]
    failed = sum(1 for row in rows if not row.get("ok"))

    if total:
        detail: dict[str, Any] = {
            "mode": "sidecar-traffic",
            "window_minutes": PLATFORM_WINDOW_MINUTES,
            "samples": total,
            "failed": failed,
        }
        if not values:
            # 窗口内有调用但全失败：边是通的，平台接口挂了
            return {
                "id": "platform",
                "latency_ms": None,
                "status": "down",
                "source": "sidecar",
                "detail": detail,
            }
        latency = int(statistics.median(values))
        # 失败过半直接判 down；零星失败只留在 detail，不把 P50 拖成红色
        status = "down" if failed * 2 >= total else _status_of(latency)
        detail.update({"p50_ms": latency, "p95_ms": _p95(values)})
        return {
            "id": "platform",
            "latency_ms": latency,
            "status": status,
            "source": "sidecar",
            "detail": detail,
        }

    # 近 5 分钟没有真实业务调用：只有显式配了合成探针才回退
    if platform_url():
        row = await asyncio.to_thread(latest_server, "platform", max_age)
        ok = bool(row and row.get("ok"))
        latency = (
            int(row["latency_ms"])
            if ok and row is not None and row.get("latency_ms") is not None
            else None
        )
        return {
            "id": "platform",
            "latency_ms": latency,
            "status": _status_of(latency) if ok else "down",
            "source": "server",
            "detail": _parse_detail(row.get("detail")) if row else {"mode": "probe-fallback"},
        }

    # 既没真实流量也没兜底探针：按无数据处理，不用旧数字冒充
    return {
        "id": "platform",
        "latency_ms": None,
        "status": "down",
        "source": "sidecar",
        "detail": {"mode": "no-traffic", "window_minutes": PLATFORM_WINDOW_MINUTES},
    }


@router.get("/system/topology", dependencies=[Depends(require_screen_access)])
async def system_topology() -> dict[str, Any]:
    """合并 5 跳：客户端 / 平台取近期样本 P50，其余取服务端最新样本。"""
    interval = probe_interval()
    max_age = max(int(interval * 3), 30)

    client_rows = await asyncio.to_thread(
        client_samples, "client", CLIENT_WINDOW_MINUTES, CLIENT_SAMPLE_LIMIT
    )

    async def _client_hop(hop: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        values = [
            int(row["latency_ms"])
            for row in rows
            if row.get("latency_ms") is not None
        ]
        latency = int(statistics.median(values)) if values else None

        if latency is not None:
            return {
                "id": hop,
                "latency_ms": latency,
                "status": _status_of(latency),
                "source": "client",
                "detail": _parse_detail(rows[0].get("detail")) if rows else None,
            }

        # 没有浏览器上报（页面没人打开）：用服务端对前端站点的主动探测兜底，
        # 否则大屏会把「没有样本」显示成「链路故障」。
        #
        # 两者测的不是一回事：client 是「用户浏览器 → 前端」的真实体感，
        # frontend 是「服务器 → 前端站点」的可达性。所以这里把 source 和
        # detail.mode 都标出来，看板上能一眼看出这条数字是哪来的。
        if frontend_url():
            row = await asyncio.to_thread(latest_server, "frontend", max_age)
            if row is not None and row.get("ok") and row.get("latency_ms") is not None:
                fe_latency = int(row["latency_ms"])
                detail = _parse_detail(row.get("detail"))
                detail = dict(detail) if isinstance(detail, dict) else {}
                detail.update(
                    {
                        "mode": "server-probe-fallback",
                        "note": "无浏览器上报，改用服务端探测前端站点",
                    }
                )
                return {
                    "id": hop,
                    "latency_ms": fe_latency,
                    "status": _status_of(fe_latency),
                    "source": "server-probe",
                    "detail": detail,
                }

        return {
            "id": hop,
            "latency_ms": None,
            "status": "down",
            "source": "client",
            "detail": {
                "mode": "no-samples",
                "window_minutes": CLIENT_WINDOW_MINUTES,
            },
        }

    hops: list[dict[str, Any]] = [await _client_hop("client", client_rows)]

    for hop in ("sidecar", "agent", "mcp"):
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

    hops.append(await _platform_hop(max_age))

    data = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "interval_s": interval,
        "thresholds": {"ok": STATUS_OK_MS, "warn": STATUS_WARN_MS},
        "client_samples_5m": len(client_rows),
        "hops": hops,
    }
    return {"code": 0, "data": data, "msg": "ok"}

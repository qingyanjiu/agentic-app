"""逐跳探活：五跳快照的读取与 sidecar 采样上报。

大屏只画 5 跳：客户端 / sidecar / Agent / MCP / 业务平台。

- 客户端（前端站点）：只有服务端探 —— 浏览器心跳上报已于 2026-12-11 下线，
  探活不该依赖被监控对象的用户行为。服务端 GET `TOPOLOGY_FRONTEND_URL`，
  4xx 算可达、5xx 与连接失败算失败；
- sidecar、Agent、MCP 由 `utils/topology_probe.py` 后台探测（`source='server'`）；
- 业务平台有两路数据，优先真实流量：
  1. mcp-sidecar 每次调用平台都记耗时，每 10 秒打包 POST 到
     `/admin/api/platform-probe`，大屏取近 5 分钟 P50；
  2. 没人用业务功能时，sidecar 的 `PlatformProbeScheduler` 每 10 秒探一次
     认证接口（空凭据，4xx 即算可达），同样走 platform-probe 上报；
  3. 两路都没有时才回退到 agent 侧的合成探针 `TOPOLOGY_PLATFORM_URL`。

三个端点：

    GET  /admin/api/ping              客户端探针目标，204 + Server-Timing
    POST /admin/api/platform-probe    sidecar 真实平台调用样本批量上报
    GET  /admin/api/system/topology   合并 5 跳，供大屏 10s 轮询（带 instance）

样本存进程内存环形缓冲（`memory/topology_store.py`，**不落库**）：只看秒级窗口，
写与读都在本进程；多实例时看到的是「收到请求那台」的视角，响应里的 `instance`
（`INSTANCE_ID` 或 hostname）标出是谁。多实例部署时只开一台的
`TOPOLOGY_PROBE_ENABLED`，并把 `/admin/api/system/topology`、
`/admin/api/platform-probe` 固定路由到那台。

鉴权：

- `ping` / `platform-probe` 只校验服务令牌 `X-Admin-Token`
  （由 tf_park_ue 的 nginx 在服务端注入，浏览器不持有；sidecar 在容器网络内
  直接带该头上报）；
- `system/topology` 与大屏其它接口一致：服务令牌 + 大屏口令。

状态阈值统一在这里算：`<150ms` ok、`150–400ms` warn、`≥400ms` 或失败 down。
前端不再各算一套，避免三端口径漂移。
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import statistics
import time
from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from admin_api.auth import require_admin_token, require_screen_access
from memory.topology_store import (
    latest_server,
    recent_samples,
    record,
    record_many,
)
from utils.topology_probe import frontend_url, platform_url, probe_interval

router = APIRouter(prefix="/admin/api", tags=["admin"])

STATUS_OK_MS = 150
STATUS_WARN_MS = 400
PLATFORM_WINDOW_MINUTES = 5
PLATFORM_SAMPLE_LIMIT = 1000
PLATFORM_BATCH_LIMIT = 500


def instance_id() -> str:
    """本实例的名字：`INSTANCE_ID` 优先，否则 hostname（容器里是容器 id）。

    集群下 `/admin/api/system/topology` 看到的是「收到请求那台」的视角，
    响应里带上它，免得被当成全局状态。
    """
    return (os.getenv("INSTANCE_ID") or "").strip() or socket.gethostname()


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
    """合并 5 跳：客户端取前端站点探测结果，其余取服务端最新样本。"""
    interval = probe_interval()
    max_age = max(int(interval * 3), 30)

    async def _client_hop(hop: str) -> dict[str, Any]:
        # 浏览器上报（hop='client'、source='client'）已于 2026-12-11 下线。
        # 这一跳现在只有服务端探测：「服务器 → 前端站点」的可达性，
        # 测不到用户那一侧的网络，所以不再有「优先用浏览器数据」的分支。
        if frontend_url():
            row = await asyncio.to_thread(latest_server, "frontend", max_age)
            if row is not None and row.get("ok") and row.get("latency_ms") is not None:
                fe_latency = int(row["latency_ms"])
                detail = _parse_detail(row.get("detail"))
                detail = dict(detail) if isinstance(detail, dict) else {}
                detail["mode"] = "server-probe"
                return {
                    "id": hop,
                    "latency_ms": fe_latency,
                    "status": _status_of(fe_latency),
                    "source": "server-probe",
                    "detail": detail,
                }

        # 没配 TOPOLOGY_FRONTEND_URL，或探测失败：如实标无样本
        return {
            "id": hop,
            "latency_ms": None,
            "status": "down",
            "source": "server-probe",
            "detail": {"mode": "no-samples"},
        }

    hops: list[dict[str, Any]] = [await _client_hop("client")]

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
        "instance": instance_id(),
        "interval_s": interval,
        "thresholds": {"ok": STATUS_OK_MS, "warn": STATUS_WARN_MS},
        "hops": hops,
    }
    return {"code": 0, "data": data, "msg": "ok"}

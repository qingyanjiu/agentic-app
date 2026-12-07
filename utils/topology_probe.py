"""逐跳探活：agent 侧主动探测，默认每 10 秒一轮。

大屏只画 5 跳：浏览器 / nginx / Agent / MCP / 业务平台。其中

- 浏览器、nginx 由 tf_park_ue 前端上报（见 `admin_api/topology.py`）；
- Agent、MCP、业务平台由本模块探测。

Agent 节点按「sidecar + FastAPI」合计：sidecar HTTP 探针的 RTT
（默认取 `MCP_BASE_URL` 的 origin + `/`，可用 `TOPOLOGY_SIDECAR_URL` 覆盖）
加上 agent `/admin/api/ping` 的 RTT。两者同机（回环/容器内网），所以这个和
就是这一跳的真实处理开销；分段值写进 `detail`，以后要拆开画也有数据。

所有探测失败只记 debug，不影响对话；写库失败同样静默。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_INTERVAL = 10.0
_MIN_INTERVAL = 5.0
_MAX_INTERVAL = 300.0
_TIMEOUT = 2.0

_DEFAULT_SIDECAR_URL = "http://127.0.0.1:2222/"
_DEFAULT_AGENT_URL = "http://127.0.0.1:8001/admin/api/ping"
# 本地/容器常见端口：靠 auto-detect 找正在跑的本进程，显式配置优先
_AGENT_FALLBACK_URLS = (
    _DEFAULT_AGENT_URL,
    "http://127.0.0.1:8000/admin/api/ping",
)
_ping_url_ok: str | None = None


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or "").strip() or default


def probe_interval() -> float:
    """采样间隔（秒），环境变量 `TOPOLOGY_PROBE_INTERVAL`，限制在 5–300。"""
    raw = _env("TOPOLOGY_PROBE_INTERVAL")
    try:
        value = float(raw) if raw else _DEFAULT_INTERVAL
    except ValueError:
        value = _DEFAULT_INTERVAL
    return min(max(value, _MIN_INTERVAL), _MAX_INTERVAL)


def _sidecar_url() -> str:
    """sidecar 探测地址。

    显式配置优先；否则取 `MCP_BASE_URL` 的 origin + `/`。不能默认用
    `/actuator/health`：sidecar 的 actuator 只绑在容器内 127.0.0.1:9970，
    agent 跨容器访问不到。2223 的根路径会返回 404/401，`<500` 就算可达，
    RTT 足以反映 sidecar 的 HTTP 栈开销。
    """
    explicit = _env("TOPOLOGY_SIDECAR_URL")
    if explicit:
        return explicit
    base = _env("MCP_BASE_URL")
    if base:
        parsed = urlparse(base)
        if parsed.hostname:
            scheme = parsed.scheme or "http"
            port = parsed.port or (443 if scheme == "https" else 80)
            return f"{scheme}://{parsed.hostname}:{port}/"
    return _DEFAULT_SIDECAR_URL


def _agent_candidates() -> list[str]:
    """本进程 ping 的候选地址：显式配置 > APP_PORT/PORT > 8001/8000。"""
    explicit = _env("TOPOLOGY_AGENT_URL")
    if explicit:
        return [explicit]
    urls: list[str] = []
    for name in ("APP_PORT", "PORT", "UVICORN_PORT"):
        port = _env(name)
        if port.isdigit():
            urls.append(f"http://127.0.0.1:{port}/admin/api/ping")
    urls.extend(_AGENT_FALLBACK_URLS)
    return list(dict.fromkeys(urls))


async def _probe_agent() -> tuple[bool, int | None]:
    """探测本进程的 `/admin/api/ping`。

    端口不写死：本地常见 8000，容器/默认启动是 8001。先看 APP_PORT/PORT，
    再依次试 8001/8000，成功一次就缓存。必须返回 204 才认，避免把别的
    服务（404/401）当成自己。
    """
    global _ping_url_ok
    explicit = _env("TOPOLOGY_AGENT_URL")
    candidates = _agent_candidates()
    if _ping_url_ok and _ping_url_ok in candidates:
        candidates = [_ping_url_ok] + [u for u in candidates if u != _ping_url_ok]

    for url in candidates:
        ok, elapsed = await _time_http(url, _agent_headers(), expect_status=204)
        if ok:
            _ping_url_ok = url
            return True, elapsed
        if explicit:
            # 显式配置失败就直接报错，不偷偷换端口
            break
    _ping_url_ok = None
    return False, None


def _platform_url() -> str:
    return _env("TOPOLOGY_PLATFORM_URL")


def _safe_url(url: str) -> str:
    """去掉 userinfo / query（可能带凭据），只留 scheme://host:port/path。"""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}{parsed.path}"
    except Exception:
        return "<invalid>"


def _agent_headers() -> dict[str, str] | None:
    token = _env("ADMIN_API_TOKEN")
    return {"X-Admin-Token": token} if token else None


def _mcp_target() -> tuple[str | None, int | None]:
    base = _env("MCP_BASE_URL")
    if not base:
        return None, None
    parsed = urlparse(base)
    if not parsed.hostname:
        return None, None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.hostname, port


async def _time_http(
    url: str,
    headers: dict[str, str] | None = None,
    *,
    expect_status: int | None = None,
) -> tuple[bool, int | None]:
    """GET 计时。

    - `expect_status` 为空：4xx 也算服务可达（ok=True），5xx / 网络错误算失败；
    - 指定状态码：必须精确匹配，用于辨认「这就是本进程的 /admin/api/ping」。
    """
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
            response = await client.get(url, headers=headers)
        elapsed = max(0, int((time.perf_counter() - started) * 1000))
        if expect_status is not None:
            return response.status_code == expect_status, elapsed
        return response.status_code < 500, elapsed
    except Exception as exc:
        logger.debug("[topo] 探测失败 %s: %s", url, exc)
        return False, None


async def _tcp_probe(host: str, port: int) -> tuple[bool, int | None]:
    """TCP connect 计时；MCP ping 不可用时的兜底。"""
    started = time.perf_counter()
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=_TIMEOUT
        )
        elapsed = max(0, int((time.perf_counter() - started) * 1000))
        return True, elapsed
    except Exception as exc:
        logger.debug("[topo] TCP 探测失败 %s:%s: %s", host, port, exc)
        return False, None
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


async def _probe_platform() -> tuple[bool, int | None, dict[str, Any]]:
    """业务平台探测；失败原因写进 detail，方便在大屏接口里直接看。"""
    url = _platform_url()
    if not url:
        return False, None, {"mode": "unconfigured"}
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
            response = await client.get(url)
        elapsed = max(0, int((time.perf_counter() - started) * 1000))
        ok = response.status_code < 500
        return ok, elapsed, {"url": _safe_url(url), "status": response.status_code}
    except Exception as exc:
        logger.debug("[topo] 平台探测失败 %s: %s", url, exc)
        return False, None, {
            "url": _safe_url(url),
            "error": f"{type(exc).__name__}: {exc}",
        }


async def _probe_mcp() -> tuple[bool, int | None, str]:
    """MCP 探测：优先 JSON-RPC ping，失败退化 TCP connect。"""
    base = _env("MCP_BASE_URL")
    host, port = _mcp_target()
    if not base or not host or not port:
        return False, None, "unconfigured"

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    api_key = _env("MCP_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
            response = await client.post(
                base,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers=headers,
            )
        elapsed = max(0, int((time.perf_counter() - started) * 1000))
        # 4xx 说明服务在、但当前 ping 形态不被接受；连通性判断仍算可达
        return response.status_code < 500, elapsed, "ping"
    except Exception as exc:
        logger.debug("[topo] MCP ping 失败，退化 TCP connect: %s", exc)
        ok, elapsed = await _tcp_probe(host, port)
        return ok, elapsed, "tcp"


async def _record(**kwargs: Any) -> None:
    from memory.topology_store import record

    await asyncio.to_thread(record, **kwargs)


async def _sample_once() -> None:
    sidecar_ok, sidecar_ms = await _time_http(_sidecar_url())
    agent_ok, agent_ms = await _probe_agent()

    # Agent 节点 = sidecar + FastAPI；任一段失败就不给总耗时，避免拿半截数字冒充
    if sidecar_ok and agent_ok and sidecar_ms is not None and agent_ms is not None:
        await _record(
            hop="agent",
            ok=True,
            latency_ms=sidecar_ms + agent_ms,
            source="server",
            detail={"sidecar_ms": sidecar_ms, "agent_ms": agent_ms},
        )
    else:
        await _record(
            hop="agent",
            ok=False,
            latency_ms=None,
            source="server",
            detail={
                "sidecar_ok": sidecar_ok,
                "agent_ok": agent_ok,
                "sidecar_ms": sidecar_ms,
                "agent_ms": agent_ms,
            },
        )

    mcp_ok, mcp_ms, mode = await _probe_mcp()
    await _record(
        hop="mcp",
        ok=mcp_ok,
        latency_ms=mcp_ms,
        source="server",
        detail={"mode": mode},
    )

    # 没配地址时也写一行，大屏能显示「未配置」而不是永远停在旧数据
    platform_ok, platform_ms, platform_detail = await _probe_platform()
    await _record(
        hop="platform",
        ok=platform_ok,
        latency_ms=platform_ms,
        source="server",
        detail=platform_detail,
    )


async def _sample_loop(interval: float) -> None:
    while True:
        try:
            await _sample_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 埋点失败绝不能影响服务
            logger.debug("[topo] 本轮探测失败（已忽略）: %s", exc)
        await asyncio.sleep(interval)


_sampler_task: asyncio.Task | None = None


def start_sampler() -> asyncio.Task | None:
    """启动后台探测任务；进程内只允许一个。"""
    global _sampler_task
    if _sampler_task is not None and not _sampler_task.done():
        return _sampler_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("[topo] 没有运行中的事件循环，跳过逐跳探活")
        return None
    _sampler_task = loop.create_task(_sample_loop(probe_interval()))
    logger.info("[topo] 逐跳探活已启动，间隔 %.0f 秒", probe_interval())
    return _sampler_task


def stop_sampler() -> None:
    global _sampler_task
    if _sampler_task is not None and not _sampler_task.done():
        _sampler_task.cancel()
    _sampler_task = None

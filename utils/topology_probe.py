"""逐跳探活：agent 侧主动探测，默认每 10 秒一轮。

大屏只画 5 跳：客户端 / sidecar / Agent / MCP / 业务平台。其中

- 客户端由 tf_park_ue 前端上报（见 `admin_api/topology.py`）；
- sidecar、Agent、MCP 由本模块探测；
- 业务平台优先用 mcp-sidecar 上报的真实调用样本（`source='sidecar'`），
  `TOPOLOGY_PLATFORM_URL` 只是近 5 分钟没有真实流量时的合成兜底。

sidecar 和 Agent 分开两跳：

- sidecar：HTTP 探针 RTT（默认取 `MCP_BASE_URL` 的 origin + `/`，
  可用 `TOPOLOGY_SIDECAR_URL` 覆盖）；
- Agent：`/admin/api/ping` 的 RTT，端口自动识别。

两跳各自写一行，大屏分别显示，不再把 sidecar 加进 Agent。

所有探测失败只记 debug，不影响对话；样本写进进程内存环形缓冲（不落库），写入失败同样静默。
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


def probe_enabled() -> bool:
    """是否启动后台探活：`TOPOLOGY_PROBE_ENABLED`，默认开（空串也按开）。

    多实例部署时除一台外其余设 `0`：探活样本存进程内存，只有开着的那台有数据，
    `/admin/api/system/topology` 与 `/admin/api/platform-probe` 要固定路由到那台。
    """
    raw = _env("TOPOLOGY_PROBE_ENABLED", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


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


def platform_url() -> str:
    """业务平台合成探针地址；未配置时平台跳只认 sidecar 的真实调用样本。"""
    return _env("TOPOLOGY_PLATFORM_URL")


def frontend_url() -> str:
    """前端站点（UE 大屏）地址。

    配了之后服务端每轮主动 GET 一次，结果写入 `hop='frontend'`。

    为什么要它：`hop='client'` 只能由浏览器上报，页面没人打开就没有样本，
    大屏上会一直显示 down —— 监控不该依赖被监控对象的用户行为。这条服务端
    探测回答的是「前端站点本身是否活着」。

    注意两者语义不同，不能互相替代：
    - `client`：用户浏览器 → 前端的真实体感（DNS/TLS/排队都算在内）；
    - `frontend`：服务器 → 前端站点的可达性，测不到用户那一侧的网络。
    """
    return _env("TOPOLOGY_FRONTEND_URL")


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
    """业务平台的合成探针（兜底）。

    平台跳的数据优先来自 sidecar 上报的真实业务调用样本（见
    `admin_api/topology.py` 的 `POST /admin/api/platform-probe`）。只有配了
    `TOPOLOGY_PLATFORM_URL` 且近 5 分钟没有任何真实调用时，大屏才回退到
    这里写的 `source='server'` 样本。失败原因写进 detail，方便直接定位。
    """
    url = platform_url()
    if not url:
        return False, None, {"mode": "unconfigured"}
    started = time.perf_counter()
    try:
        # 同 _probe_frontend：内网 https 普遍是自签证书，httpx 默认校验证书会让
        # 探测恒失败。这里只判"接口活着没"，http 地址不受该参数影响。
        async with httpx.AsyncClient(
            timeout=_TIMEOUT, follow_redirects=False, verify=False
        ) as client:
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


async def _probe_frontend() -> tuple[bool, int | None, dict[str, Any]]:
    """前端站点的服务端合成探针。

    与 `_probe_platform` 同一套写法：未配置时返回 `unconfigured`，不拿 0ms 冒充。
    4xx 也算站点可达（ok=True）—— 根路径要求登录而回 401/403 是正常的；
    只有 5xx 和网络错误才算这一跳失败。
    """
    url = frontend_url()
    if not url:
        return False, None, {"mode": "unconfigured"}
    started = time.perf_counter()
    try:
        # 内网站点通常是自签证书（https://10.204.156.30/…），httpx 默认校验证书会
        # 直接抛 SSLCertVerificationError，探测恒失败（现象：配了 https 就是 down，
        # 换 http 才通）。这条探针只判"站点活着没"，不判信任链，关掉校验。
        async with httpx.AsyncClient(
            timeout=_TIMEOUT, follow_redirects=False, verify=False
        ) as client:
            response = await client.get(url)
        elapsed = max(0, int((time.perf_counter() - started) * 1000))
        ok = response.status_code < 500
        return ok, elapsed, {
            "url": _safe_url(url),
            "status": response.status_code,
            "mode": "server-probe",
        }
    except Exception as exc:
        logger.debug("[topo] 前端站点探测失败 %s: %s", url, exc)
        return False, None, {
            "url": _safe_url(url),
            "mode": "server-probe",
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
    # 前端站点：服务端主动探，不依赖有没有人打开大屏。
    # 写入独立的 frontend 跳，不去动 client 跳的样本 —— 两者语义不同，
    # 合并展示的事情交给 admin_api/topology.py 决定。
    fe_ok, fe_ms, fe_detail = await _probe_frontend()
    await _record(
        hop="frontend",
        ok=fe_ok,
        latency_ms=fe_ms,
        source="server",
        detail=fe_detail,
    )

    sidecar_ok, sidecar_ms = await _time_http(_sidecar_url())
    agent_ok, agent_ms = await _probe_agent()

    await _record(
        hop="sidecar",
        ok=sidecar_ok,
        latency_ms=sidecar_ms if sidecar_ok else None,
        source="server",
        detail={"url": _safe_url(_sidecar_url())},
    )
    await _record(
        hop="agent",
        ok=agent_ok,
        latency_ms=agent_ms if agent_ok else None,
        source="server",
        detail={"url": _ping_url_ok} if _ping_url_ok else None,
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


async def _sample_loop() -> None:
    """后台采样：开关与间隔每轮现读（TOPOLOGY_PROBE_ENABLED / TOPOLOGY_PROBE_INTERVAL），改完无需重启。"""
    while True:
        if probe_enabled():
            try:
                await _sample_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 埋点失败绝不能影响服务
                logger.debug("[topo] 本轮探测失败（已忽略）: %s", exc)
        await asyncio.sleep(probe_interval())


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
    _sampler_task = loop.create_task(_sample_loop())
    if probe_enabled():
        logger.info("[topo] 逐跳探活已启动，间隔 %.0f 秒", probe_interval())
    else:
        logger.info("[topo] TOPOLOGY_PROBE_ENABLED=0，采样任务空转（运行时可再开启）")
    return _sampler_task


def stop_sampler() -> None:
    global _sampler_task
    if _sampler_task is not None and not _sampler_task.done():
        _sampler_task.cancel()
    _sampler_task = None

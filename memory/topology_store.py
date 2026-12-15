"""逐跳探活样本的进程内存储：内存环形缓冲，**不落库**（2026-12-15 改）。

原来写 `t_topology_probe`（SQLite / MySQL），但读它的地方看的时间窗只有秒级：

- 服务端每个 hop 只取**最新一条**（超过 `max(3 × 采样间隔, 30)` 秒没更新算 down）；
- `platform` 跳只看近 5 分钟 P50。

写进去（`utils/topology_probe.py` 后台任务、sidecar 上报）和读出来
（`admin_api/topology.py`）都在同一个进程，落库换来的是：写放大（每实例每轮 5 行）、
多实例混写（`order by id desc limit 1` 看到的既不是全局也不是单实例）、
以及清理负担（`cleanup()` 只在启动时跑过一次，常驻进程永远不清理）。
改成内存环形缓冲后零写库、零清理、天然按实例隔离。

结构：`_RINGS[(hop, source)] = deque(maxlen=RING_CAPACITY)`，每行
`{"id", "hop", "ok", "latency_ms", "detail", "ts", "_epoch"}`。
`ts` 仍是本地时间 `YYYY-MM-DD HH:MM:SS`（与接口返回一致），`_epoch` 只给窗口过滤用。

对外 API 与落库版完全一致（`record` / `record_many` / `latest_server` /
`recent_samples` / `ensure_table` / `cleanup`），调用方不感知存储方式。

**集群注意**：内存只属于本进程 —— 大屏请求落到哪台看哪台的视角，
sidecar 上报的 platform 样本也只进收到 POST 的那台。多实例部署时除一台外
其余设 `TOPOLOGY_PROBE_ENABLED=0`，并让 `/admin/api/system/topology` 与
`/admin/api/platform-probe` 固定路由到那台；响应里的 `instance` 标出是谁的视角。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from typing import Any

from db.database import now_str

logger = logging.getLogger(__name__)

# 每个 (hop, source) 最多保留多少条：platform 窗口上限 PLATFORM_SAMPLE_LIMIT=1000
RING_CAPACITY = 1000

_lock = threading.Lock()
_rings: dict[tuple[str, str], deque[dict[str, Any]]] = {}
_seq = 0
_ready_logged = False


def ensure_table() -> None:
    """兼容旧调用：内存实现没有表要建，最多打一条启动日志。"""
    global _ready_logged
    if _ready_logged:
        return
    with _lock:
        if _ready_logged:
            return
        _ready_logged = True
    logger.info(
        "[topo] 探活样本存进程内存（环形缓冲，每 hop/source 最多 %d 条，不落库）",
        RING_CAPACITY,
    )


def _dumps(detail: Any) -> str | None:
    if detail is None:
        return None
    return json.dumps(detail, ensure_ascii=False, separators=(",", ":"))


def _ring_locked(hop: str, source: str) -> deque[dict[str, Any]]:
    """取某个 (hop, source) 的环形缓冲；调用方必须持有 `_lock`。"""
    key = (str(hop), str(source))
    ring = _rings.get(key)
    if ring is None:
        ring = deque(maxlen=RING_CAPACITY)
        _rings[key] = ring
    return ring


def _append_locked(
    hop: str,
    ok: bool,
    latency_ms: int | float | None,
    source: str,
    detail: Any,
) -> dict[str, Any]:
    """追加一行采样；调用方必须持有 `_lock`。"""
    global _seq
    _seq += 1
    row = {
        "id": _seq,
        "hop": str(hop),
        "ok": 1 if ok else 0,
        "latency_ms": int(latency_ms) if latency_ms is not None else None,
        "detail": detail,
        "ts": now_str(),
        "_epoch": time.time(),
    }
    _ring_locked(hop, source).append(row)
    return row


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """去掉内部字段 `_epoch`，形状与原来从表里读出来的行一致。"""
    return {key: value for key, value in row.items() if key != "_epoch"}


def record(
    *,
    hop: str,
    ok: bool,
    latency_ms: int | None = None,
    source: str = "server",
    detail: Any = None,
) -> bool:
    """写一个采样点；失败只记 debug，不影响主链路。"""
    try:
        ensure_table()
        payload = _dumps(detail)
        with _lock:
            _append_locked(hop, ok, latency_ms, source, payload)
        return True
    except Exception as exc:  # 埋点失败绝不能影响服务
        logger.debug("[topo] 采样写入失败（已忽略）: %s", exc)
        return False


def record_many(
    rows: list[tuple[bool, int | None]],
    *,
    hop: str,
    source: str,
    detail: Any = None,
    max_rows: int = 1000,
) -> int:
    """批量写同一 hop/source 的采样点；返回写入行数，失败静默返回 0。

    mcp-sidecar 每 10 秒把这一窗口内真实调用平台的耗时打包上报，一次落内存，
    不用逐条入库。
    """
    data = list(rows[: max(1, int(max_rows))])
    if not data:
        return 0
    try:
        ensure_table()
        payload = _dumps(detail)
        with _lock:
            for ok, latency_ms in data:
                _append_locked(hop, ok, latency_ms if ok else None, source, payload)
        return len(data)
    except Exception as exc:  # 埋点失败绝不能影响服务
        logger.debug("[topo] 批量采样写入失败（已忽略）: %s", exc)
        return 0


def latest_server(hop: str, max_age_seconds: int) -> dict[str, Any] | None:
    """取某个 hop 最新一条服务端采样；超过 max_age 秒没有新样本时返回 None。"""
    try:
        ensure_table()
        cutoff = time.time() - max(1, int(max_age_seconds))
        with _lock:
            ring = _rings.get((str(hop), "server"))
            if not ring:
                return None
            for row in reversed(ring):
                if row["_epoch"] >= cutoff:
                    return _public(row)
        return None
    except Exception as exc:
        logger.warning("[topo] 读取服务端采样失败（按无数据处理）: %s", exc)
        return None


def recent_samples(
    hop: str,
    source: str = "client",
    minutes: int = 5,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """取某个 hop 近 N 分钟某个来源的样本，新的在前，最多 limit 条。

    业务平台跳传 `source='sidecar'`，保留失败样本（`latency_ms` 为空），
    让合并接口能区分「没有流量」和「调用全失败」。
    """
    try:
        ensure_table()
        cutoff = time.time() - max(1, int(minutes)) * 60
        cap = max(1, int(limit))
        out: list[dict[str, Any]] = []
        with _lock:
            ring = _rings.get((str(hop), str(source)))
            if not ring:
                return []
            for row in reversed(ring):
                if row["_epoch"] < cutoff:
                    break
                out.append(_public(row))
                if len(out) >= cap:
                    break
        return out
    except Exception as exc:
        logger.warning("[topo] 读取采样失败（按无数据处理）: %s", exc)
        return []


def cleanup(days: int = 7) -> int:
    """兼容旧调用：环形缓冲自带容量上限，不按天清理，永远返回 0。"""
    del days  # 参数只为兼容旧签名
    return 0


def clear() -> None:
    """清空所有环形缓冲（测试用）。"""
    global _seq, _ready_logged
    with _lock:
        _rings.clear()
        _seq = 0
        _ready_logged = False


if __name__ == "__main__":
    ensure_table()
    print(f"topology sample ring in memory, capacity={RING_CAPACITY} (no table)")

"""`t_topology_probe`：逐跳探活采样，一行一个采样点。

数据来源三类：

- `server`：agent 后台任务每 `TOPOLOGY_PROBE_INTERVAL` 秒探测写入
  （sidecar / agent / mcp / platform 兜底）；
- `sidecar`：mcp-sidecar 把真实业务调用平台的耗时批量上报写入（platform 跳）。

大屏的 `GET /admin/api/system/topology` 合并这张表：

- 服务端每个 hop 取最新一行，超过 3 个采样周期没更新视为 down；
- client 跳取近 5 分钟样本的 P50（服务端探前端站点的结果）；
- 业务平台优先取 sidecar 上报的近 5 分钟真实调用样本 P50，窗口内没有
  真实样本时才回退到 `server` 的合成探针（`TOPOLOGY_PLATFORM_URL`）。

落点由 `db/database.py` 决定（SQLite 默认 / MySQL 可选），表结构见
`db/models.py` 的 `TopologyProbe`。时间窗口的边界用
`db.database.cutoff_str()` 在 Python 侧算好——改造前写的是
`datetime('now','localtime', '-N minutes')`，那是 SQLite 方言。

写库失败静默：埋点不能影响对话。
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any

from sqlalchemy import delete, select

from db import database
from db.models import TopologyProbe
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_ready = False
_ready_lock = threading.Lock()


def ensure_table() -> None:
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        database.init_schema(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE)
        _ready = True
        logger.info("[topo] 表 t_topology_probe 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


def _dumps(detail: Any) -> str | None:
    if detail is None:
        return None
    return json.dumps(detail, ensure_ascii=False, separators=(",", ":"))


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
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            session.add(
                TopologyProbe(
                    hop=str(hop),
                    ok=1 if ok else 0,
                    latency_ms=int(latency_ms) if latency_ms is not None else None,
                    source=str(source),
                    detail=_dumps(detail),
                )
            )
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

    mcp-sidecar 每 10 秒把这一窗口内真实调用平台的耗时打包上报，一次事务
    落库，避免逐条 INSERT 把写锁打散。
    """
    data = list(rows[: max(1, int(max_rows))])
    if not data:
        return 0
    try:
        ensure_table()
        payload = _dumps(detail)
        values = [
            TopologyProbe(
                hop=str(hop),
                ok=1 if ok else 0,
                latency_ms=int(latency_ms) if ok and latency_ms is not None else None,
                source=str(source),
                detail=payload,
            )
            for ok, latency_ms in data
        ]
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            session.add_all(values)
        return len(values)
    except Exception as exc:  # 埋点失败绝不能影响服务
        logger.debug("[topo] 批量采样写入失败（已忽略）: %s", exc)
        return 0


_COLUMNS = (
    TopologyProbe.id,
    TopologyProbe.hop,
    TopologyProbe.ok,
    TopologyProbe.latency_ms,
    TopologyProbe.detail,
    TopologyProbe.ts,
)


def _row_to_dict(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row[0],
        "hop": row[1],
        "ok": row[2],
        "latency_ms": row[3],
        "detail": row[4],
        "ts": row[5],
    }


def latest_server(hop: str, max_age_seconds: int) -> dict[str, Any] | None:
    """取某个 hop 最新一条服务端采样；超过 max_age 秒没有新样本时返回 None。"""
    try:
        ensure_table()
        cutoff = database.cutoff_str(seconds=max(1, int(max_age_seconds)))
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            row = session.execute(
                select(*_COLUMNS)
                .where(
                    TopologyProbe.hop == str(hop),
                    TopologyProbe.source == "server",
                    TopologyProbe.ts >= cutoff,
                )
                .order_by(TopologyProbe.id.desc())
                .limit(1)
            ).first()
        return _row_to_dict(row)
    except Exception as exc:
        logger.warning("[topo] 读取服务端采样失败（按无数据处理）: %s", exc)
        return None


def recent_samples(
    hop: str,
    source: str = "client",
    minutes: int = 5,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """取某个 hop 近 N 分钟某个来源的样本。

    `source='client'` 时沿用旧口径（只含 latency 非空的点），供客户端跳使用；
    业务平台跳传 `source='sidecar'`，这里保留失败样本（`latency_ms` 为空），
    让合并接口能区分「没有流量」和「调用全失败」。
    """
    try:
        ensure_table()
        cutoff = database.cutoff_str(minutes=max(1, int(minutes)))
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            rows = session.execute(
                select(*_COLUMNS)
                .where(
                    TopologyProbe.hop == str(hop),
                    TopologyProbe.source == str(source),
                    TopologyProbe.ts >= cutoff,
                )
                .order_by(TopologyProbe.id.desc())
                .limit(max(1, int(limit)))
            ).all()
        return [_row_to_dict(row) or {} for row in rows]
    except Exception as exc:
        logger.warning("[topo] 读取采样失败（按无数据处理）: %s", exc)
        return []


def cleanup(days: int = 7) -> int:
    """删除超过保留期的样本；返回删除行数。"""
    try:
        ensure_table()
        cutoff = database.cutoff_str(days=max(1, int(days)))
        with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
            result = session.execute(
                delete(TopologyProbe).where(TopologyProbe.ts < cutoff)
            )
            return int(result.rowcount or 0)
    except Exception as exc:
        logger.debug("[topo] 清理旧样本失败（已忽略）: %s", exc)
        return 0


if __name__ == "__main__":
    ensure_table()
    print(f"t_topology_probe ready -> {MEMORY_STORE_PATH_SQLITE}")

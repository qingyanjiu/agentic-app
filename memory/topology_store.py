"""`t_topology_probe`：逐跳探活采样，一行一个采样点。

数据来源三类：

- `server`：agent 后台任务每 10 秒探测写入（sidecar / agent / mcp / platform 兜底）；
- `client`：tf_park_ue 页面每 10 秒上报写入（client）；
- `sidecar`：mcp-sidecar 把真实业务调用平台的耗时批量上报写入（platform）。

大屏的 `GET /admin/api/system/topology` 合并这张表：

- 服务端每个 hop 取最新一行，超过 3 个采样周期没更新视为 down；
- 客户端取近 5 分钟样本的 P50，没有样本就返回 `null` + down；
- 业务平台优先取 sidecar 上报的近 5 分钟真实调用样本 P50，窗口内没有
  真实样本时才回退到 `server` 的合成探针（`TOPOLOGY_PLATFORM_URL`）。

写库失败静默：埋点不能影响对话。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from typing import Any

from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS t_topology_probe (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hop TEXT NOT NULL,          -- client / sidecar / agent / mcp / platform
    ok INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER,         -- NULL = 未采到或失败
    source TEXT NOT NULL DEFAULT 'server',  -- server / client / sidecar
    detail TEXT,                -- JSON：sidecar_ms / agent_ms / dns_ms ...
    ts TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_topology_hop_ts
    ON t_topology_probe(hop, ts);
"""

_ready = False
_ready_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(MEMORY_STORE_PATH_SQLITE, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_table() -> None:
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        conn = _connect()
        try:
            conn.executescript(_CREATE_SQL)
            conn.commit()
        finally:
            conn.close()
        _ready = True
        logger.info("[topo] 表 t_topology_probe 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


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
        payload = None
        if detail is not None:
            payload = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO t_topology_probe
                    (hop, ok, latency_ms, source, detail)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(hop),
                    1 if ok else 0,
                    int(latency_ms) if latency_ms is not None else None,
                    str(source),
                    payload,
                ),
            )
            conn.commit()
        finally:
            conn.close()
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
    落库，避免逐条 INSERT 把 SQLite 写锁打散。
    """
    data = list(rows[: max(1, int(max_rows))])
    if not data:
        return 0
    try:
        ensure_table()
        payload = None
        if detail is not None:
            payload = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
        values = [
            (
                str(hop),
                1 if ok else 0,
                int(latency_ms) if ok and latency_ms is not None else None,
                str(source),
                payload,
            )
            for ok, latency_ms in data
        ]
        conn = _connect()
        try:
            conn.executemany(
                """
                INSERT INTO t_topology_probe
                    (hop, ok, latency_ms, source, detail)
                VALUES (?, ?, ?, ?, ?)
                """,
                values,
            )
            conn.commit()
        finally:
            conn.close()
        return len(values)
    except Exception as exc:  # 埋点失败绝不能影响服务
        logger.debug("[topo] 批量采样写入失败（已忽略）: %s", exc)
        return 0


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def latest_server(hop: str, max_age_seconds: int) -> dict[str, Any] | None:
    """取某个 hop 最新一条服务端采样；超过 max_age 秒没有新样本时返回 None。"""
    try:
        ensure_table()
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                """
                SELECT id, hop, ok, latency_ms, detail, ts
                FROM t_topology_probe
                WHERE hop = ?
                  AND source = 'server'
                  AND ts >= datetime('now','localtime', ?)
                ORDER BY id DESC
                LIMIT 1
                """,
                (str(hop), f"-{max(1, int(max_age_seconds))} seconds"),
            ).fetchone()
        finally:
            conn.close()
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
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT id, hop, ok, latency_ms, detail, ts
                FROM t_topology_probe
                WHERE hop = ?
                  AND source = ?
                  AND ts >= datetime('now','localtime', ?)
                ORDER BY id DESC
                LIMIT ?
                """,
                (
                    str(hop),
                    str(source),
                    f"-{max(1, int(minutes))} minutes",
                    max(1, int(limit)),
                ),
            ).fetchall()
        finally:
            conn.close()
        return [_row_to_dict(row) or {} for row in rows]
    except Exception as exc:
        logger.warning("[topo] 读取采样失败（按无数据处理）: %s", exc)
        return []


def client_samples(
    hop: str,
    minutes: int = 5,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """取某个 hop 近 N 分钟的客户端样本（只含 latency 非空的点）。"""
    return [
        row
        for row in recent_samples(hop, "client", minutes, limit)
        if row.get("latency_ms") is not None
    ]


def cleanup(days: int = 7) -> int:
    """删除超过保留期的样本；返回删除行数。"""
    try:
        ensure_table()
        conn = _connect()
        try:
            cursor = conn.execute(
                "DELETE FROM t_topology_probe "
                "WHERE ts < datetime('now','localtime', ?)",
                (f"-{max(1, int(days))} days",),
            )
            conn.commit()
            return int(cursor.rowcount or 0)
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("[topo] 清理旧样本失败（已忽略）: %s", exc)
        return 0


if __name__ == "__main__":
    ensure_table()
    print(f"t_topology_probe ready -> {MEMORY_STORE_PATH_SQLITE}")

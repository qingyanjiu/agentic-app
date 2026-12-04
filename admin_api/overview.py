"""运营概览：`GET /admin/api/overview`。

数据源是 `t_chat_event`（`memory/chat_event_store.py` 写入，一轮对话一行）：
- 会话数 / 新增会话数：包含 L0 规则直出、不调模型的轮次；
- 首字时长、总时长：平均 + P50/P95，只统计 `status='ok'`；
- 报告生成没有 `answer` 事件，`first_token_ms` 为空，只计入总时长。

时间口径、鉴权与 `/admin/api/token` 一致。
"""
from __future__ import annotations

import logging
import math
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query

from admin_api.auth import require_screen_access
from admin_api.ranges import FIRST_SEEN_SQL, RANGE_SQL
from utils.connection_manager import manager
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/api",
    tags=["admin"],
    dependencies=[Depends(require_screen_access)],
)


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(
        f"file:{MEMORY_STORE_PATH_SQLITE}?mode=ro", uri=True, timeout=5
    )


def _percentile(values: list[int], p: float) -> int | None:
    if not values:
        return None
    values = sorted(values)
    if len(values) == 1:
        return values[0]
    k = (len(values) - 1) * p
    low = int(math.floor(k))
    high = int(math.ceil(k))
    if low == high:
        return values[low]
    return int(round(values[low] + (values[high] - values[low]) * (k - low)))


def _average(values: list[int]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 1)


def _empty(range_name: str, live: dict[str, Any] | None = None) -> dict[str, Any]:
    live = live or {}
    return {
        "range": range_name,
        "turns": 0,
        "requests": 0,
        "sessions": 0,
        "new_sessions": 0,
        "errors": 0,
        "ok_rate": None,
        "avg_first_token_ms": None,
        "p50_first_token_ms": None,
        "p95_first_token_ms": None,
        "avg_total_ms": None,
        "p50_total_ms": None,
        "p95_total_ms": None,
        # 实时量，和 range 无关；概览页顶部 KPI 直接取这两个字段
        "online_connections": int(live.get("connections") or 0),
        "online_users": int(live.get("users") or 0),
    }


@router.get("/overview")
def overview(
    range: str = Query(default="today", pattern="^(today|7d|30d|all)$"),
) -> dict[str, Any]:
    where = RANGE_SQL[range]
    first_seen_where = FIRST_SEEN_SQL[range]

    try:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            summary = conn.execute(
                f"""
                SELECT
                    COUNT(*)            AS turns,
                    COUNT(DISTINCT request_id) AS requests,
                    SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_turns,
                    SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS errors
                FROM t_chat_event
                WHERE {where}
                """
            ).fetchone()

            # 会话数取「事件表 ∪ Token 表」：t_chat_event 是本次新增的，
            # 历史轮次只有 t_token_usage 里有 session_id，不能因此显示 0。
            activity_cte = """
                WITH activity AS (
                    SELECT session_id, ts FROM t_chat_event
                    WHERE session_id IS NOT NULL
                    UNION ALL
                    SELECT session_id, ts FROM t_token_usage
                    WHERE session_id IS NOT NULL
                )
            """
            sessions = conn.execute(
                f"""
                {activity_cte}
                SELECT COUNT(DISTINCT session_id) FROM activity WHERE {where}
                """
            ).fetchone()[0]

            new_sessions = conn.execute(
                f"""
                {activity_cte}
                SELECT COUNT(*) FROM (
                    SELECT session_id, MIN(ts) AS first_seen
                    FROM activity
                    GROUP BY session_id
                )
                WHERE {first_seen_where}
                """
            ).fetchone()[0]

            latency_rows = conn.execute(
                f"""
                SELECT first_token_ms, total_ms
                FROM t_chat_event
                WHERE {where} AND status = 'ok'
                """
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("[admin] 概览查询失败（可能表还没建）: %s", exc)
        # 连接数是进程内实时值，不依赖表，表坏了也照样返回
        return {"code": 0, "data": _empty(range, manager.stats()), "msg": "no data"}

    first_values = [
        int(row["first_token_ms"])
        for row in latency_rows
        if row["first_token_ms"] is not None
    ]
    total_values = [
        int(row["total_ms"]) for row in latency_rows if row["total_ms"] is not None
    ]

    turns = int(summary["turns"] or 0)
    ok_turns = int(summary["ok_turns"] or 0)
    live = manager.stats()

    data = {
        "range": range,
        "turns": turns,
        "requests": int(summary["requests"] or 0),
        "sessions": int(sessions or 0),
        "new_sessions": int(new_sessions or 0),
        "errors": int(summary["errors"] or 0),
        "ok_rate": round(ok_turns / turns, 4) if turns else None,
        "avg_first_token_ms": _average(first_values),
        "p50_first_token_ms": _percentile(first_values, 0.50),
        "p95_first_token_ms": _percentile(first_values, 0.95),
        "avg_total_ms": _average(total_values),
        "p50_total_ms": _percentile(total_values, 0.50),
        "p95_total_ms": _percentile(total_values, 0.95),
        # 实时连接：顶部 KPI「在线人数」直接用，不必再调 /connections
        "online_connections": int(live["connections"]),
        "online_users": int(live["users"]),
    }
    return {"code": 0, "data": data, "msg": "ok"}

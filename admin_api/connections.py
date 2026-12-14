"""`GET /admin/api/connections`：在线人数曲线、今日峰值、今日累计。

数据源是 `t_conn_sample`（写入端见 `memory/connection_store.py`），
实时数字直接取进程内的 `manager.stats()`。

改造前曲线分桶写的是 SQLite 方言（`strftime` + `printf`），换 MySQL 跑不了。
现在 SQL 只做「窗口内明细」，5 分钟分桶与取最大值放到 Python 侧——
采样间隔 60 秒、窗口最长 1440 分钟（≈1440 行），聚合开销可以忽略。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from admin_api.auth import require_screen_access
from db import database
from utils.connection_manager import manager
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/api",
    tags=["admin"],
    dependencies=[Depends(require_screen_access)],
)

# 曲线 5 分钟一个点
BUCKET_MINUTES = 5


def _fetch_all(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        return [dict(row) for row in session.execute(text(sql), params).mappings().all()]


def _fetch_one(sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        row = session.execute(text(sql), params).mappings().first()
    return dict(row) if row else None


def _bucket_key(ts: Any, minutes: int = BUCKET_MINUTES) -> str:
    """把 `YYYY-MM-DD HH:MM:SS` 向下取整到 N 分钟。

    输出 `YYYY-MM-DD HH:MM`——与改造前 `strftime('%Y-%m-%d %H:') || printf('%02d', …)`
    的字符串逐字符一致，前端不用改。
    """
    try:
        dt = datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(ts)
    floored = dt.replace(minute=(dt.minute // minutes) * minutes, second=0)
    return floored.strftime("%Y-%m-%d %H:%M")


def _bucket_curve(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 5 分钟分桶取桶内 MAX(connections) / MAX(users)，按时间正序返回。"""
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = _bucket_key(row.get("ts"))
        current = buckets.setdefault(key, {"ts": key, "connections": 0, "users": 0})
        current["connections"] = max(current["connections"], int(row.get("connections") or 0))
        current["users"] = max(current["users"], int(row.get("users") or 0))
    return [buckets[key] for key in sorted(buckets)]


def _empty(minutes: int, live: dict[str, Any]) -> dict[str, Any]:
    return {
        "connections": live["connections"],
        "users": live["users"],
        # 还没采样时，峰值至少等于当前连接数
        "today_peak": live["connections"],
        "today_total": live["opened_total"],
        "window_minutes": minutes,
        "curve": [],
    }


@router.get("/connections")
def connections(
    minutes: int = Query(default=120, ge=5, le=1440),
) -> dict[str, Any]:
    live = manager.stats()

    try:
        peak_row = _fetch_one(
            """
            SELECT MAX(connections) AS peak,
                   MAX(opened_total) AS opened_total
            FROM t_conn_sample
            WHERE ts >= :today_start
            """,
            {"today_start": database.day_start_str()},
        )
        rows = _fetch_all(
            """
            SELECT ts, connections, users
            FROM t_conn_sample
            WHERE ts >= :cutoff
            ORDER BY ts
            """,
            {"cutoff": database.cutoff_str(minutes=int(minutes))},
        )
        curve = _bucket_curve(rows)
    except Exception as exc:
        logger.warning("[admin] 连接采样查询失败（可能表还没建）: %s", exc)
        return {"code": 0, "data": _empty(minutes, live), "msg": "no data"}

    peak = int((peak_row or {}).get("peak") or 0)
    sampled_total = int((peak_row or {}).get("opened_total") or 0)

    data = {
        "connections": live["connections"],
        "users": live["users"],
        # 采样点之间可能有更高的瞬时连接；取两者较大值
        "today_peak": max(peak, live["connections"]),
        # 累计只会增长：进程内计数（已从库恢复）与库里最后一条取大
        "today_total": max(sampled_total, live["opened_total"]),
        "window_minutes": minutes,
        "curve": curve,
    }
    return {"code": 0, "data": data, "msg": "ok"}

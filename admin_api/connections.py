"""实时连接：`GET /admin/api/connections`。

数据分两部分：

- **当前值**（连接数 / 在线用户数 / 今日累计）来自进程内 `ConnectionManager`，
  是实时的，不查库；
- **今日峰值 / 并发曲线**来自 `t_conn_sample` 采样表（默认 60 秒一行），
  曲线按 5 分钟分桶取桶内最大值。

口径：

- `connections` 是 WS 连接数（标签页数），`users` 是 `user_id` 去重人数；
- `today_total` 是**当日累计建立过的连接数**（人次），不是当前在线数；
- 表还没建（刚部署、还没采到第一个点）时，峰值回落到当前连接数，
  曲线为空数组，前端画空图即可。

鉴权与 `/admin/api/token` 一致；只读连接，不建表、不写库。
多副本部署时每个副本只统计自己的连接，需要大屏汇总多个实例（见文档 4.8）。

    GET /admin/api/connections?minutes=120
    Header: X-Admin-Token / X-Screen-Token
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query

from admin_api.auth import require_screen_access
from utils.connection_manager import manager
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/api",
    tags=["admin"],
    dependencies=[Depends(require_screen_access)],
)

# 曲线 5 分钟一个点：把 ts 向下取整到 5 分钟
_BUCKET_SQL = (
    "strftime('%Y-%m-%d %H:', ts) || "
    "printf('%02d', (CAST(strftime('%M', ts) AS INTEGER) / 5) * 5)"
)


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(
        f"file:{MEMORY_STORE_PATH_SQLITE}?mode=ro", uri=True, timeout=5
    )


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
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            peak_row = conn.execute(
                """
                SELECT MAX(connections) AS peak,
                       MAX(opened_total) AS opened_total
                FROM t_conn_sample
                WHERE date(ts) = date('now','localtime')
                """
            ).fetchone()

            curve = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT {_BUCKET_SQL} AS ts,
                           MAX(connections) AS connections,
                           MAX(users)       AS users
                    FROM t_conn_sample
                    WHERE ts >= datetime('now','localtime', ?)
                    GROUP BY ts
                    ORDER BY ts
                    """,
                    (f"-{minutes} minutes",),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("[admin] 连接采样查询失败（可能表还没建）: %s", exc)
        return {"code": 0, "data": _empty(minutes, live), "msg": "no data"}

    peak = int(peak_row["peak"] or 0) if peak_row else 0
    sampled_total = int(peak_row["opened_total"] or 0) if peak_row else 0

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

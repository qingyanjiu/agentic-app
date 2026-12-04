"""业务域调用统计：`GET /admin/api/intent`。

数据源是 `t_intent_call`（`memory/intent_usage_store.py` 写入）：
**每次工具调用一行**。大屏只要四样东西——总调用、业务域数、超时率、
按域调用数，这里就只返回这四样，不提供 L0/L1/L2 分流、query_type 分布等
（表里仍然记着，需要时再加字段即可）。

口径：
- 只统计业务域，`scene`（L0 场景指令）和空域不计入总数与业务域数；
- `timeouts` 是 `status='timeout'` 的调用（接口/工具超时，不含普通失败）；
- 覆盖范围是 loop 链路（L0/L1/L2）；灰度外走旧图的轮次没有 intent 埋点。

时间口径、鉴权与 `/admin/api/token` 一致；只读连接，不建表、不写库。
表还没建（首次部署、还没产生调用）时返回空数据，前端显示 `--`。

    GET /admin/api/intent?range=today|7d|30d|all
    Header: X-Admin-Token / X-Screen-Token
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query

from admin_api.auth import require_screen_access
from admin_api.ranges import RANGE_SQL
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/api",
    tags=["admin"],
    dependencies=[Depends(require_screen_access)],
)

# 业务域过滤：场景指令和空域不是"业务域"，不能进大屏的柱状图。
_BUSINESS_DOMAIN = "COALESCE(domain, '') NOT IN ('', 'scene')"


def _connect() -> sqlite3.Connection:
    # mode=ro：统计查询绝不能阻塞或修改写入端
    return sqlite3.connect(
        f"file:{MEMORY_STORE_PATH_SQLITE}?mode=ro", uri=True, timeout=5
    )


def _empty(range_name: str) -> dict[str, Any]:
    return {
        "range": range_name,
        "summary": {
            "calls": 0,
            "domains": 0,
            "timeouts": 0,
            "timeout_rate": None,
        },
        "by_domain": [],
    }


@router.get("/intent")
def intent_stats(
    range: str = Query(default="today", pattern="^(today|7d|30d|all)$"),
) -> dict[str, Any]:
    where = RANGE_SQL[range]

    try:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            summary = conn.execute(
                f"""
                SELECT
                    COUNT(*)                    AS calls,
                    COUNT(DISTINCT domain)      AS domains,
                    SUM(CASE WHEN status = 'timeout' THEN 1 ELSE 0 END) AS timeouts
                FROM t_intent_call
                WHERE {where} AND {_BUSINESS_DOMAIN}
                """
            ).fetchone()

            by_domain = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT domain, COUNT(*) AS calls
                    FROM t_intent_call
                    WHERE {where} AND {_BUSINESS_DOMAIN}
                    GROUP BY domain
                    ORDER BY calls DESC
                    """
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # 表还不存在（首次部署、还没人提问）时给空数据，让大屏显示 --
        logger.warning("[admin] 业务域统计查询失败（可能表还没建）: %s", exc)
        return {"code": 0, "data": _empty(range), "msg": "no data"}

    calls = int(summary["calls"] or 0)
    timeouts = int(summary["timeouts"] or 0)

    data = {
        "range": range,
        "summary": {
            "calls": calls,
            "domains": int(summary["domains"] or 0),
            "timeouts": timeouts,
            # 无调用时返回 null，大屏显示 --，不要显示 0%
            "timeout_rate": round(timeouts / calls, 4) if calls else None,
        },
        "by_domain": by_domain,
    }
    return {"code": 0, "data": data, "msg": "ok"}

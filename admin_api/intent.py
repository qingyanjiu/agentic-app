"""`GET /admin/api/intent`：业务域调用统计（按专题/子模块的调用次数）。

数据源是 `t_intent_call`（写入端见 `memory/intent_usage_store.py`）。
改造前这里是裸 sqlite3 只读连接 + SQLite 方言函数；现在走
`db/database.py`，SQLite / MySQL 同一套 SQL。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from admin_api import ranges
from admin_api.auth import require_screen_access
from db import database
from utils.domain_labels import map_domain_rows
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/api",
    tags=["admin"],
    dependencies=[Depends(require_screen_access)],
)

# 业务域过滤：场景指令和空域不是"业务域"，不能进大屏的柱状图。
_BUSINESS_DOMAIN = "COALESCE(domain, '') NOT IN ('', 'scene')"


def _fetch_all(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        return [dict(row) for row in session.execute(text(sql), params).mappings().all()]


def _fetch_one(sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        row = session.execute(text(sql), params).mappings().first()
    return dict(row) if row else None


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
    where, params = ranges.where(range)

    try:
        summary = _fetch_one(
            f"""
            SELECT
                COUNT(*)                    AS calls,
                COUNT(DISTINCT domain)      AS domains,
                SUM(CASE WHEN status = 'timeout' THEN 1 ELSE 0 END) AS timeouts
            FROM t_intent_call
            WHERE {where} AND {_BUSINESS_DOMAIN}
            """,
            params,
        )
        by_domain = _fetch_all(
            f"""
            SELECT domain, COUNT(*) AS calls
            FROM t_intent_call
            WHERE {where} AND {_BUSINESS_DOMAIN}
            GROUP BY domain
            ORDER BY calls DESC
            """,
            params,
        )
    except Exception as exc:
        # 表还不存在（首次部署、还没人提问）时给空数据，让大屏显示 --
        logger.warning("[admin] 业务域统计查询失败（可能表还没建）: %s", exc)
        return {"code": 0, "data": _empty(range), "msg": "no data"}

    summary = summary or {}
    calls = int(summary.get("calls") or 0)
    timeouts = int(summary.get("timeouts") or 0)
    # 统计仍按 key（domain）分组；这里只补中文展示名，不把多个 key 合并成一行
    labeled = map_domain_rows(by_domain)

    data = {
        "range": range,
        "summary": {
            "calls": calls,
            # 业务域数 = 有调用的 key 数（与 SQL COUNT(DISTINCT domain) 一致）
            "domains": int(summary.get("domains") or len(labeled)),
            "timeouts": timeouts,
            # 无调用时返回 null，大屏显示 --，不要显示 0%
            "timeout_rate": round(timeouts / calls, 4) if calls else None,
        },
        "by_domain": labeled,
    }
    return {"code": 0, "data": data, "msg": "ok"}

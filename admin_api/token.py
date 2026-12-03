"""Token 用量只读统计：`GET /admin/api/token`。

数据源是 `t_token_usage`（`memory/token_usage_store.py` 写入），与对话
共用 `memory_store.db`。这里只读、不写、不建表；表还没建时返回空数据，
让大屏显示 `--` 而不是报错。

给独立大屏项目的调用方式：

    GET /admin/api/token?range=today
    Header: X-Admin-Token: <ADMIN_API_TOKEN>

返回统一 `{code, data, msg}`，时间口径为本地时区（与写入端
`datetime('now','localtime')` 一致）。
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

def _connect() -> sqlite3.Connection:
    # mode=ro：统计查询绝不能阻塞或修改写入端
    return sqlite3.connect(
        f"file:{MEMORY_STORE_PATH_SQLITE}?mode=ro", uri=True, timeout=5
    )


def _rows(conn: sqlite3.Connection, sql: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql).fetchall()]


def _empty(range_name: str) -> dict[str, Any]:
    return {
        "range": range_name,
        "summary": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "calls": 0,
            "requests": 0,
            "sessions": 0,
            "estimated_tokens": 0,
            "estimated_ratio": 0.0,
            "tokens_per_request": None,
            "tokens_per_session": None,
        },
        "by_source": [],
        "by_model": [],
        "trend": [],
    }


@router.get("/token")
def token_stats(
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
                    COALESCE(SUM(prompt_tokens), 0)     AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0)      AS total_tokens,
                    COUNT(*)                            AS calls,
                    COUNT(DISTINCT request_id)          AS requests,
                    COUNT(DISTINCT session_id)          AS sessions,
                    COALESCE(SUM(CASE WHEN estimated = 1
                                      THEN total_tokens ELSE 0 END), 0)
                                                        AS estimated_tokens
                FROM t_token_usage
                WHERE {where}
                """
            ).fetchone()

            per_request = conn.execute(
                f"""
                SELECT SUM(total_tokens) * 1.0 / NULLIF(COUNT(DISTINCT request_id), 0)
                FROM t_token_usage
                WHERE {where} AND request_id IS NOT NULL
                """
            ).fetchone()[0]

            per_session = conn.execute(
                f"""
                SELECT SUM(total_tokens) * 1.0 / NULLIF(COUNT(DISTINCT session_id), 0)
                FROM t_token_usage
                WHERE {where} AND session_id IS NOT NULL
                """
            ).fetchone()[0]

            by_source = _rows(
                conn,
                f"""
                SELECT COALESCE(source, '') AS source,
                       COUNT(*)             AS calls,
                       COALESCE(SUM(prompt_tokens), 0)     AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                       COALESCE(SUM(total_tokens), 0)      AS total_tokens,
                       COALESCE(SUM(CASE WHEN estimated = 1
                                         THEN total_tokens ELSE 0 END), 0)
                                            AS estimated_tokens
                FROM t_token_usage
                WHERE {where}
                GROUP BY source
                ORDER BY total_tokens DESC
                """,
            )

            by_model = _rows(
                conn,
                f"""
                SELECT COALESCE(model, '') AS model,
                       COUNT(*)            AS calls,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM t_token_usage
                WHERE {where}
                GROUP BY model
                ORDER BY total_tokens DESC
                """,
            )

            trend = _rows(
                conn,
                f"""
                SELECT date(ts) AS day,
                       COUNT(*) AS calls,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM t_token_usage
                WHERE {where}
                GROUP BY date(ts)
                ORDER BY day ASC
                """,
            )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # 数据库/表还不存在（首次部署、还没产生调用）时给空数据，前端显示 --
        logger.warning("[admin] Token 统计查询失败（可能表还没建）: %s", exc)
        return {"code": 0, "data": _empty(range), "msg": "no data"}

    data = dict(summary)
    total = int(data.get("total_tokens") or 0)
    estimated = int(data.get("estimated_tokens") or 0)
    data["estimated_ratio"] = round(estimated / total, 4) if total else 0.0
    data["tokens_per_request"] = round(float(per_request), 1) if per_request else None
    data["tokens_per_session"] = round(float(per_session), 1) if per_session else None

    return {
        "code": 0,
        "data": {
            "range": range,
            "summary": data,
            "by_source": by_source,
            "by_model": by_model,
            "trend": trend,
        },
        "msg": "ok",
    }

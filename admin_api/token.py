"""`GET /admin/api/token`：Token 用量、模型/来源分摊、按天趋势。

数据源是 `t_token_usage`（写入端见 `memory/token_usage_store.py`）。
改造前是裸 sqlite3 只读连接 + SQLite 方言函数（`date(ts)`）；现在走
`db/database.py`，按天分组改用 `substr(ts, 1, 10)`——两方言都支持。

表还没建（首次部署、还没产生调用）时返回空数据，前端显示 `--`。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from admin_api import ranges
from admin_api.auth import require_screen_access
from db import database
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/api",
    tags=["admin"],
    dependencies=[Depends(require_screen_access)],
)


def _fetch_all(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        return [dict(row) for row in session.execute(text(sql), params).mappings().all()]


def _fetch_one(sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        row = session.execute(text(sql), params).mappings().first()
    return dict(row) if row else None


def _fetch_scalar(sql: str, params: dict[str, Any]) -> Any:
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        row = session.execute(text(sql), params).first()
    return row[0] if row else None


# 需要强制转 int 的列：MySQL 的 SUM()/COALESCE(SUM()) 返回 DECIMAL，
# pymysql 把它当字符串给出来（"15"），而 SQLite 给的是 int。
# 大屏拿字符串做算术或比较会出错，这里统一转一次。
_INT_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "calls",
    "requests",
    "sessions",
    "estimated_tokens",
)


def _intify(row: dict[str, Any]) -> dict[str, Any]:
    """把 DECIMAL/字符串形式的计数字段转成 int；其它字段原样保留。"""
    out = dict(row)
    for field in _INT_FIELDS:
        if field in out and out[field] is not None:
            out[field] = int(out[field])
    return out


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
    where, params = ranges.where(range)

    try:
        summary = _fetch_one(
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
            """,
            params,
        )

        per_request = _fetch_scalar(
            f"""
            SELECT SUM(total_tokens) * 1.0 / NULLIF(COUNT(DISTINCT request_id), 0)
            FROM t_token_usage
            WHERE {where} AND request_id IS NOT NULL
            """,
            params,
        )

        per_session = _fetch_scalar(
            f"""
            SELECT SUM(total_tokens) * 1.0 / NULLIF(COUNT(DISTINCT session_id), 0)
            FROM t_token_usage
            WHERE {where} AND session_id IS NOT NULL
            """,
            params,
        )

        by_source = _fetch_all(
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
            params,
        )

        by_model = _fetch_all(
            f"""
            SELECT COALESCE(model, '') AS model,
                   COUNT(*)            AS calls,
                   COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM t_token_usage
            WHERE {where}
            GROUP BY model
            ORDER BY total_tokens DESC
            """,
            params,
        )

        # 按天趋势：ts 是 `YYYY-MM-DD HH:MM:SS`，取前 10 位即日期，
        # substr 两种方言都支持（SQLite substr / MySQL SUBSTR），
        # 比 date(ts) 更保险——MySQL 的 DATE() 对 TEXT 列的隐式转换依赖 sql_mode。
        trend = _fetch_all(
            f"""
            SELECT substr(ts, 1, 10) AS day,
                   COUNT(*) AS calls,
                   COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM t_token_usage
            WHERE {where}
            GROUP BY substr(ts, 1, 10)
            ORDER BY day ASC
            """,
            params,
        )
    except Exception as exc:
        # 数据库/表还不存在（首次部署、还没产生调用）时给空数据，前端显示 --
        logger.warning("[admin] Token 统计查询失败（可能表还没建）: %s", exc)
        return {"code": 0, "data": _empty(range), "msg": "no data"}

    data = _intify(summary or {})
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
            "by_source": [_intify(row) for row in by_source],
            "by_model": [_intify(row) for row in by_model],
            "trend": [_intify(row) for row in trend],
        },
        "msg": "ok",
    }

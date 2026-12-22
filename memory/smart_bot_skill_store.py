"""smart-bot agent 级 skill 的持久化层（SQLite / MySQL 双后端）。

上传的 skill 以元数据 + 规范化文件内容存进 `t_smart_bot_skill`，由
`agent/smart_bot_config.py` 组装进 smart-bot 配置响应。smart-bot 拉取后写入
自己的 `<agentDir>/skills/`，所以这里不依赖共享宿主机目录。
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Iterable

from sqlalchemy import delete, select

from db import database
from db.models import SmartBotSkill
from utils.static import MEMORY_STORE_PATH_SQLITE

logger = logging.getLogger(__name__)

_table_ready = False
_ready_lock = threading.Lock()


def ensure_table() -> None:
    """建表（幂等）。"""
    global _table_ready
    if _table_ready:
        return
    with _ready_lock:
        if _table_ready:
            return
        database.init_schema(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE)
        _table_ready = True
        logger.info("[skills] 表 t_smart_bot_skill 已就绪: %s", MEMORY_STORE_PATH_SQLITE)


def reset_for_tests() -> None:
    """测试钩子：丢掉建表标记，下次调用重新建。"""
    global _table_ready
    with _ready_lock:
        _table_ready = False


def list_skills() -> list[dict[str, Any]]:
    """按名称排序列出 skill 元数据（不返回文件正文）。"""
    ensure_table()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        rows = session.execute(
            select(SmartBotSkill).order_by(SmartBotSkill.name)
        ).scalars().all()
    return [_metadata(row) for row in rows]


def get_skill_meta(name: str) -> dict[str, Any] | None:
    """按名称读取 skill 元数据；不存在返回 None。"""
    ensure_table()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        row = session.get(SmartBotSkill, str(name))
        return None if row is None else _metadata(row)


def config_skills() -> list[dict[str, Any]]:
    """组装下发到 smart-bot 的 skills 列表：名称、描述和规范化文件内容。"""
    ensure_table()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        rows = session.execute(
            select(SmartBotSkill).order_by(SmartBotSkill.name)
        ).scalars().all()
    return [
        {
            "name": row.name,
            "description": row.description,
            "files": _decode_files(row.files_json),
            "version": int(row.version or 1),
            "revision": row.revision,
        }
        for row in rows
    ]


def upsert_skill(
    *,
    name: str,
    description: str,
    files: Iterable[dict[str, str]],
    revision: str,
    original_filename: str,
    zip_sha256: str,
    zip_size: int,
    uploaded_by: str,
) -> dict[str, Any]:
    """新增或覆盖一个 skill；覆盖时 version 递增，返回最新元数据。"""
    ensure_table()
    normalized_files = list(files)
    files_json = json.dumps(normalized_files, ensure_ascii=False, separators=(",", ":"))
    now = database.now_str()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        row = session.get(SmartBotSkill, str(name))
        if row is None:
            row = SmartBotSkill(
                name=str(name),
                description=description,
                files_json=files_json,
                revision=revision,
                original_filename=original_filename,
                zip_sha256=zip_sha256,
                zip_size=int(zip_size),
                version=1,
                uploaded_by=uploaded_by,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            row.description = description
            row.files_json = files_json
            row.revision = revision
            row.original_filename = original_filename
            row.zip_sha256 = zip_sha256
            row.zip_size = int(zip_size)
            row.version = int(row.version or 0) + 1
            row.uploaded_by = uploaded_by
            row.updated_at = now
        result = _metadata(row)
    return result


def delete_skill(name: str) -> bool:
    """删除一个 skill；返回是否真的删掉了记录。"""
    ensure_table()
    with database.session_scope(database.KIND_MAIN, MEMORY_STORE_PATH_SQLITE) as session:
        result = session.execute(
            delete(SmartBotSkill).where(SmartBotSkill.name == str(name))
        )
        return bool(result.rowcount)


def _metadata(row: SmartBotSkill) -> dict[str, Any]:
    files = _decode_files(row.files_json)
    return {
        "name": row.name,
        "description": row.description,
        "files": [str(item.get("path") or "") for item in files],
        "file_count": len(files),
        "version": int(row.version or 1),
        "original_filename": row.original_filename,
        "zip_sha256": row.zip_sha256,
        "zip_size": int(row.zip_size or 0),
        "uploaded_by": row.uploaded_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _decode_files(raw: str) -> list[dict[str, str]]:
    try:
        parsed = json.loads(raw or "[]")
    except (TypeError, ValueError):
        logger.warning("[skills] files_json 无法解析，按空文件列表处理")
        return []
    if not isinstance(parsed, list):
        return []
    files: list[dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        content = item.get("content")
        encoding = item.get("encoding")
        if not path or not isinstance(content, str) or encoding not in ("utf8", "base64"):
            continue
        files.append({"path": path, "content": content, "encoding": encoding})
    return files

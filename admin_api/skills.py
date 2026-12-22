"""smart-bot agent 级 skill 管理接口（配置页独立 Skill 管理页调用）。

接口（沿用运营后台两层鉴权）：

- `GET    /admin/api/skills`             列出已上传的 skill 元数据
- `POST   /admin/api/skills?filename=...` 上传 zip（请求体为原始 zip 字节；`overwrite=1` 允许覆盖）
- `DELETE /admin/api/skills/{name}`      删除 skill

上传在 agentic-app 完成解压校验并落库；smart-bot 通过现有的
`GET /internal/smart-bot/config` 拉取 skill 内容写入自己的 agentDir/skills，
不需要页面或 agentic-app 访问 smart-bot。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from admin_api.auth import require_config_access, require_config_write
from agent.skill_package import MAX_SKILL_ZIP_BYTES, SkillPackageError, parse_skill_zip
from memory import smart_bot_skill_store as store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/api", tags=["admin"])


def _ok(data: Any, msg: str = "ok") -> dict[str, Any]:
    return {"code": 0, "data": data, "msg": msg}


def _client_of(request: Request) -> str:
    return "unknown" if request.client is None else request.client.host


def _clean_filename(raw: str) -> str:
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name[:255] if name else "skill.zip"


@router.get("/skills", dependencies=[Depends(require_config_access)])
def read_skills() -> dict[str, Any]:
    """列出已上传的 skill（名称、描述、文件列表、上传信息、版本）。"""
    skills = store.list_skills()
    return _ok({"skills": skills, "count": len(skills)})


@router.post("/skills", dependencies=[Depends(require_config_write)])
async def upload_skill(
    request: Request,
    filename: str = "",
    overwrite: bool = False,
) -> dict[str, Any]:
    """上传一个 skill zip；默认同名返回 409，带 `overwrite=true` 才覆盖。"""
    if request.headers.get("content-length"):
        try:
            declared = int(request.headers["content-length"])
        except ValueError:
            declared = 0
        if declared > MAX_SKILL_ZIP_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"zip 不能超过 {MAX_SKILL_ZIP_BYTES // 1024} KB",
            )

    data = await request.body()
    try:
        parsed = parse_skill_zip(data)
    except SkillPackageError as exc:
        raise HTTPException(
            status_code=422,
            detail={"key": "skill_package", "message": str(exc)},
        ) from None

    existing = store.get_skill_meta(parsed.name)
    if existing is not None and not overwrite:
        raise HTTPException(
            status_code=409,
            detail={
                "key": "skill_conflict",
                "message": f"skill {parsed.name!r} 已存在（当前版本 v{existing.get('version')}）",
                "skill": existing,
            },
        )

    saved = store.upsert_skill(
        name=parsed.name,
        description=parsed.description,
        files=parsed.files,
        revision=parsed.revision,
        original_filename=_clean_filename(filename),
        zip_sha256=parsed.zip_sha256,
        zip_size=parsed.zip_size,
        uploaded_by=_client_of(request)[:64],
    )
    logger.info(
        "[skills-api] %s 上传 skill %s version=%s files=%s zip=%s",
        _client_of(request),
        saved["name"],
        saved["version"],
        saved["file_count"],
        saved["original_filename"],
    )
    return _ok({"skill": saved, "updated": existing is not None})


@router.delete("/skills/{name}", dependencies=[Depends(require_config_write)])
def delete_skill(name: str, request: Request) -> dict[str, Any]:
    """删除一个 skill；同时从下一次配置下发中移除。"""
    if not store.delete_skill(name):
        raise HTTPException(status_code=404, detail=f"skill {name!r} 不存在")
    logger.info("[skills-api] %s 删除 skill %s", _client_of(request), name)
    return _ok({"deleted": name})

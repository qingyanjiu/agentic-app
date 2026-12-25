"""运行时配置的读写接口（运营后台配置中心用）。

与 `admin_api/` 里其它模块不同，这里带**写**操作：页面一保存就要落库并热更新。
鉴权沿用同一个 `X-Admin-Token`（见 `admin_api/auth.py`），不引入第二套用户体系。

响应格式与其它接口一致：`{"code": 0, "data": ..., "msg": "ok"}`。

## 端点

- `GET    /admin/api/config`         读全部配置（分组 + 元数据 + 当前值）
- `PUT    /admin/api/config`         批量保存（同时写 t_runtime_config_log 变更记录）
- `DELETE /admin/api/config/{key}`   清除某项覆盖，回落到 .env
- `GET    /admin/api/config/logs`    最近的配置变更记录（谁在什么时候改了什么）

密钥类在返回里只有「已配置 / 未配置」，原文永远不出服务端。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from admin_api.auth import require_config_access, require_config_write
import runtime_config

logger = logging.getLogger(__name__)

# 读和写的门槛不同（读要 CONFIG_TOKEN，写还要求它必须已配置），
# 所以依赖挂在单条路由上，不放在 router 级。
router = APIRouter(
    prefix="/admin/api",
    tags=["admin"],
)


def _ok(data: Any, msg: str = "ok") -> dict[str, Any]:
    return {"code": 0, "data": data, "msg": msg}


@router.get("/config", dependencies=[Depends(require_config_access)])
def read_config() -> dict[str, Any]:
    """返回分组后的全部配置项。

    前端直接按 `groups` 渲染左侧导航和表单，不需要在前端硬编码任何字段。
    """
    return _ok({
        "groups": runtime_config.groups(),
        # 置顶项（AGENT_BACKEND 总开关）：不进左侧分组，页面固定渲染在最上方
        "pinned": runtime_config.pinned_group(),
        "count": len(runtime_config.visible_specs()),
        # 当前生效的 Agent 后端：页面按它只展示对应后端的配置项
        "backend": runtime_config.active_backend(),
    })


def _client_of(request: Request) -> str:
    """调用方地址，写进日志和变更表方便追"谁改的"。

    经 sidecar / nginx 反代时 `request.client.host` 是代理地址，优先取
    反代透传的真实客户端 IP。
    """
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    return request.client.host if request.client else "unknown"


@router.put("/config", dependencies=[Depends(require_config_write)])
def update_config(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """批量保存。

    请求体两种写法都接受：
        {"items": {"KB_TOP_K": "8"}}
        {"KB_TOP_K": "8"}

    整批校验，任何一项不合法就整批拒绝（422），不做部分成功——
    前端弹一次错就能说清楚，不用处理"改了两项成功一项失败"的半成品状态。
    """
    items = payload.get("items") if isinstance(payload.get("items"), dict) else payload
    if not isinstance(items, dict) or not items:
        logger.warning("[config-api] %s 提交了空配置", _client_of(request))
        raise HTTPException(status_code=400, detail="请求体里没有配置项")
    try:
        saved = runtime_config.set_many({str(k): v for k, v in items.items()}, client=_client_of(request))
    except runtime_config.ConfigError as exc:
        # 带上具体是哪一项不合法，页面可以直接定位到那个输入框
        raise HTTPException(
            status_code=422,
            detail={"key": exc.name, "message": exc.message},
        ) from None

    # 值已经生效了；持有旧快照的单例（LLM）按需重建
    targets = runtime_config.reload_targets(saved)
    reloaded = runtime_config.run_reload_hooks(targets)

    new_session = [
        name for name in saved
        if getattr(runtime_config._SPEC_BY_NAME.get(name), "effect", "") == runtime_config.NEW_SESSION
    ]

    logger.info(
        "[config-api] %s 保存 %d 项，重建 %s，需要新会话生效 %s",
        _client_of(request), len(saved), reloaded or "无", new_session or "无",
    )
    return _ok({
        "saved": saved,
        "reloaded": reloaded,
        # 提示页面：这些项的值已经变了，但要等新会话才用得上
        "newSessionOnly": new_session,
    })


@router.get("/config/logs", dependencies=[Depends(require_config_access)])
def read_config_logs(limit: int = 100, key: str | None = None) -> dict[str, Any]:
    """最近的配置变更记录（新的在前），可按配置项过滤。"""
    items = runtime_config.recent_changes(limit=limit, name=key)
    return _ok({"items": items, "count": len(items)})


@router.delete("/config/{key}", dependencies=[Depends(require_config_write)])
def reset_config(key: str, request: Request) -> dict[str, Any]:
    """清除某一项的覆盖值，回落到 .env / 代码默认。"""
    try:
        runtime_config.clear(key, client=_client_of(request))
    except runtime_config.ConfigError as exc:
        raise HTTPException(
            status_code=404,
            detail={"key": exc.name, "message": exc.message},
        ) from None

    targets = runtime_config.reload_targets([key])
    reloaded = runtime_config.run_reload_hooks(targets)

    logger.info(
        "[config-api] %s 清除覆盖 %s，重建 %s",
        _client_of(request), key, reloaded or "无",
    )
    return _ok({"cleared": key, "reloaded": reloaded})

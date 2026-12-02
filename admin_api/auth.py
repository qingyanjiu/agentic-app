"""运营后台接口的服务间鉴权。

大屏是独立项目，通过内部网络调用 `/admin/api/*`。最轻量的方式是共享一个
服务令牌：大屏后端请求时带 `X-Admin-Token`，与 `ADMIN_API_TOKEN` 比对。

- 设置了 `ADMIN_API_TOKEN`：令牌不一致直接 401；
- 没设置：退化为「仅依赖内网隔离」，应用启动时会打 warning 提醒。

不在这里做用户登录/角色，那属于后台页面自身的账号体系（见
docs/运营后台大屏开发计划.md 的 t_admin_user / t_admin_session）。
"""
from __future__ import annotations

import os
import secrets

from fastapi import Header, HTTPException


def require_admin_token(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    expected = (os.getenv("ADMIN_API_TOKEN") or "").strip()
    if not expected:
        return
    provided = (x_admin_token or "").strip()
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="invalid admin token")

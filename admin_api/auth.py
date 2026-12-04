"""运营后台接口的鉴权。

分两层，各管一件事：

1. **服务令牌** `X-Admin-Token`（`ADMIN_API_TOKEN`）
   由 nginx / vite 代理在**服务端**注入，证明"请求来自我们自己的前端"。
   浏览器永远不持有它，所以它挡不住直接 curl —— nginx 会替 curl 也加上。

2. **页面口令**（大屏 `X-Screen-Token` / 配置 `X-Config-Token`）
   用户在页面上输入、浏览器记住、每次请求带上。这一层才是区分"谁能进哪个页面"：
   只看大屏的人没有配置口令，绕过页面直接 curl 也拿不到。

两层都要满足。缺第二层就是 401，缺第一层也是 401。

## 未配置时的行为

- `ADMIN_API_TOKEN` 没配：跳过（沿用既有行为，启动时 app.py 会打 warning）
- `SCREEN_TOKEN` 没配：跳过（大屏是只读统计，漏配只是回到改造前的状态）
- `CONFIG_TOKEN` 没配：**写接口直接 503 拒绝**。改配置风险高，宁可让运维先配上，
  也不能因为漏配一个环境变量就把 LLM 密钥、知识库地址敞开。
"""
from __future__ import annotations

import os
import secrets

from fastapi import Header, HTTPException


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _check(env_name: str, provided: str | None, detail: str) -> None:
    """比对；对应环境变量为空时跳过（= 该层不启用）。"""
    expected = _env(env_name)
    if not expected:
        return
    if not secrets.compare_digest((provided or "").strip(), expected):
        raise HTTPException(status_code=401, detail=detail)


def require_admin_token(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    """第一层：服务令牌。由反代注入，浏览器不持有。"""
    _check("ADMIN_API_TOKEN", x_admin_token, "invalid admin token")


def require_screen_access(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_screen_token: str | None = Header(default=None, alias="X-Screen-Token"),
) -> None:
    """大屏只读接口：服务令牌 + 大屏口令。"""
    require_admin_token(x_admin_token)
    _check("SCREEN_TOKEN", x_screen_token, "invalid screen token")


def require_config_access(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_config_token: str | None = Header(default=None, alias="X-Config-Token"),
) -> None:
    """配置中心的读接口：服务令牌 + 配置口令。"""
    require_admin_token(x_admin_token)
    _check("CONFIG_TOKEN", x_config_token, "invalid config token")


def require_config_write(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_config_token: str | None = Header(default=None, alias="X-Config-Token"),
) -> None:
    """配置中心的写接口：比读多一条——`CONFIG_TOKEN` 没配就直接禁用写入。

    这和 `_check` 的"没配就跳过"是反的，故意的：读接口漏配最多是多露点统计，
    写接口漏配等于把改密钥的能力完全敞开，不能靠运维记性。
    """
    require_admin_token(x_admin_token)

    expected = _env("CONFIG_TOKEN")
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="CONFIG_TOKEN 未配置，配置写入已禁用（在 .env 里配一个随机串后重启）",
        )
    if not secrets.compare_digest((x_config_token or "").strip(), expected):
        raise HTTPException(status_code=401, detail="invalid config token")

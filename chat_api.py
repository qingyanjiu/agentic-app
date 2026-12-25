"""会话历史的**只读** HTTP 接口（默认挂载，可用 CHAT_READ_API=0 关闭）。

## 鉴权

复用运营后台那两层（`admin_api/auth.py` 的 `require_screen_access`）：

- `X-Admin-Token`：服务令牌，由 sidecar / nginx 在**服务端**注入，浏览器不持有；
- `X-Screen-Token`：页面口令（`SCREEN_TOKEN`），由调用方带上。

`SCREEN_TOKEN` 没配时这一层跳过（与 `/admin/api` 的只读统计行为一致）。

## 对外入口

浏览器打不到 8001（只在 compose 网络里 `expose`）：经 nginx → sidecar 的
`/chat/sessions/**` 转发（`ChatHistoryProxyController`），sidecar 注入服务令牌、
透传页面口令。

路由默认挂载；真正的访问边界是 sidecar/nginx 是否代理 `/chat/sessions/**` 以及下面两层鉴权。显式 `CHAT_READ_API=0` 可以不注册。

## 接口

```
GET /chat/sessions/{user_id}/{session_id}/messages?limit=200&before_id=<int>
```

响应：

```json
{
  "user_id": "u1",
  "session_id": "s1",
  "messages": [
    {"id": 12, "role": "user",      "content": "5楼有哪些监控", "created_at": 1763000000.0},
    {"id": 13, "role": "assistant", "content": "5 楼监控 14 台…", "created_at": 1763000001.2}
  ],
  "count": 2,        // 本次返回条数
  "total": 27,       // 该会话总条数
  "has_more": true   // 还有更早的（拿 messages[0].id 当 before_id 往前翻）
}
```

设计取舍：

- **正序返回**（老的在前），前端直接从上往下渲染，不用再排一遍；
- 分页用 `before_id` 游标而不是 offset：翻页时新消息进来不会跳行；
- `limit` 服务端夹在 1~500；
- 与"喂给模型"的 `load()` 分开：那个只有 role/content（默认 24 条），这个带 id/时间（默认 200 条）。
"""
from __future__ import annotations

import logging

import os

from fastapi import APIRouter, Depends, Query

from admin_api.auth import require_screen_access
from memory.chat_store import get_store

logger = logging.getLogger(__name__)


def chat_read_api_enabled() -> bool:
    """是否挂载会话历史只读接口：默认开启；只有显式 `CHAT_READ_API=0/false/off/no` 才关闭。

    访问边界不靠这个开关：8001 不发布到宿主机，对外要经 nginx -> sidecar 的
    `/chat/sessions/**` 代理，并且接口本身走 admin 两层鉴权（服务令牌 + 页面口令）。
    """
    raw = (os.getenv("CHAT_READ_API") or "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def build_chat_router() -> APIRouter:
    """造一个只读路由。挂载与否由 `app.py` 按 `CHAT_READ_API` 决定。"""
    router = APIRouter(
        prefix="/chat",
        tags=["chat-history"],
        dependencies=[Depends(require_screen_access)],
    )

    @router.get("/sessions/{user_id}/{session_id}/messages")
    def list_messages(
        user_id: str,
        session_id: str,
        limit: int = Query(200, ge=1, le=500),
        before_id: int | None = Query(None, ge=1),
    ) -> dict:
        """回显一段会话历史（正序）。会话不存在时返回空列表而不是 404 —— 前端好处理。"""
        store = get_store()
        messages, has_more = store.load_messages(
            user_id, session_id, limit=limit, before_id=before_id
        )
        total = store.count_messages(user_id, session_id)
        return {
            "user_id": user_id,
            "session_id": session_id,
            "messages": messages,
            "count": len(messages),
            "total": total,
            "has_more": has_more,
        }

    return router

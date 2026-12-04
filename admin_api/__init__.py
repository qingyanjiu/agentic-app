"""运营后台接口（供独立大屏项目调用）。

`overview` / `token` / `intent` / `connections` 是只读统计。

注意：本分支目前只有只读统计。`config`（运行时配置中心）依赖
`runtime_config.py` 与 `db/`，尚未迁入；接入时把 `config_router`
一起 include 即可，不需要改这几个模块。
"""
from fastapi import APIRouter

from .connections import router as connections_router
from .intent import router as intent_router
from .overview import router as overview_router
from .token import router as token_router

router = APIRouter()
router.include_router(token_router)
router.include_router(overview_router)
router.include_router(intent_router)
router.include_router(connections_router)

__all__ = ["router"]

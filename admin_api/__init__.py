"""运营后台接口（供独立大屏项目 / 配置中心调用）。

`overview` / `token` 是只读统计；`config` 是运行时配置的读写。
"""
from fastapi import APIRouter

from .config import router as config_router
from .overview import router as overview_router
from .token import router as token_router

router = APIRouter()
router.include_router(token_router)
router.include_router(overview_router)
router.include_router(config_router)

__all__ = ["router"]

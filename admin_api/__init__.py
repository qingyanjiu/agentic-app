"""运营后台只读接口（供独立大屏项目调用）。"""
from fastapi import APIRouter

from .overview import router as overview_router
from .token import router as token_router

router = APIRouter()
router.include_router(token_router)
router.include_router(overview_router)

__all__ = ["router"]

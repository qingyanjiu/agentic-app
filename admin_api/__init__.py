"""运营后台接口（供独立大屏项目 / 配置中心调用）。

`overview` / `token` / `intent` / `connections` / `topology` 是只读统计；
`config` 是运行时配置的读写。
"""
from fastapi import APIRouter

from .config import router as config_router
from .connections import router as connections_router
from .intent import router as intent_router
from .overview import router as overview_router
from .skills import router as skills_router
from .token import router as token_router
from .topology import router as topology_router

router = APIRouter()
router.include_router(token_router)
router.include_router(overview_router)
router.include_router(intent_router)
router.include_router(connections_router)
router.include_router(topology_router)
router.include_router(config_router)
router.include_router(skills_router)

__all__ = ["router"]

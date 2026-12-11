# -*- coding: utf-8 -*-
"""把 loop 侧的 McpToolbox 包成 DocDataCollector 认识的工具表。

`agent/doc_data_collector.py` 是从 real-agent 搬过来的（1145 行，零 langchain
依赖），它期望 `tools` 是个字典：

    {"security:getAlarmView": <有 ainvoke(args) 的对象>, ...}

那个形态是 langchain 版 `load_tools()` 的产物。loop 侧没有 langchain 工具对象，
统一走 `McpToolbox.call(server, tool_name, args) -> str` 拿文本，所以这里只做
形状适配：给每个 `server:mcpName` 造一个带 `ainvoke` 的薄壳，collector 源码
一行都不用改。

工具名清单纯声明：collector 里 `_call_many` 写死了这 21 个，缺哪个就只会让
对应维度返回"数据获取失败"，不影响报告其余部分生成。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable

logger = logging.getLogger(__name__)


# 与 agent/doc_data_collector.py 里 _call_many 的 spec 一一对应（21 个）。
REPORT_TOOLS: tuple[str, ...] = (
    # ---- 安防 ----
    "security:getAlarmView",
    "security:getAiAlertSituation",
    "security:getAlertSituation",
    "security:getAlarmListWithType",
    "security:getSecurityIndex",
    "security:getPatrolMission",
    # ---- 能耗 ----
    "energy:getOverallEnergyConsu",
    "energy:getDeviceStatus",
    "energy:getMeteringEquipment",
    "energy:getElectricityUsageRanking",
    "energy:getWaterUsageRanking",
    "energy:getRealtimeElectricityUsage",
    "energy:getRealtimeWaterUsage",
    # ---- 运营 ----
    "overview:getBasicInfo",
    "overview:getDeviceHealth",
    "device:getEquipClass",
    "meeting:getMeetingStatistics",
    "canteen:getDiningCount",
    "inspection:getTodayOverview",
    "person_status:getTodayPersonnelAffairs",
    "vehicle_status:getParkingSpace",
)


class _ToolShim:
    """`McpToolbox` 上一对 (server, tool) → collector 期望的 `ainvoke(args)`。

    collector 会用 `asyncio.wait_for(..., timeout=20)` 包住调用，
    这里不再重复加超时，避免两层超时互相打架。
    """

    __slots__ = ("toolbox", "server", "mcp_name", "full_name")

    def __init__(self, toolbox: Any, server: str, mcp_name: str) -> None:
        self.toolbox = toolbox
        self.server = server
        self.mcp_name = mcp_name
        self.full_name = f"{server}:{mcp_name}"

    async def ainvoke(self, args: Dict[str, Any] | None = None) -> str:
        # McpToolbox.call 已经自带"连接失效重连一次"，业务错误直接抛给 collector
        return await self.toolbox.call(self.server, self.mcp_name, args or {})

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"<ToolShim {self.full_name}>"


def build_tool_map(
    toolbox: Any,
    names: Iterable[str] | None = None,
) -> Dict[str, _ToolShim]:
    """构造 `{"server:mcpName": _ToolShim}`，供 DocDataCollector.collect 使用。"""
    out: Dict[str, _ToolShim] = {}
    for full in names or REPORT_TOOLS:
        server, sep, mcp_name = full.partition(":")
        if not sep or not server or not mcp_name:
            logger.warning("[report_collect] 工具名格式不对，已跳过：%s", full)
            continue
        out[full] = _ToolShim(toolbox, server, mcp_name)
    return out


__all__ = ["REPORT_TOOLS", "build_tool_map"]

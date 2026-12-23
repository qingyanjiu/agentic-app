"""时间与天气（sidecar /mcp/utils：TimeMcp + WeatherMcp）。

工具映射（sidecar 工具名）：

- ``weather_service:getWeather(city, date)`` 园区实时天气（Open-Meteo，坐标固定园区）
- ``time_service:getCurrentDate()``
- ``time_service:getWeekOfDayOfSpecificDate(date)``

BGE 意图分类器里没有这两类意图，所以不经 L1：由 `agent/loop/router.py` 的
``weather_time.is_weather_time_query`` L0 直接命中这个域（在场景 L0 之前判定 ——
「天气」会被 `_SCENE_STRONG_CUES` 抢去 env 追问，必须先判天气/时间问句）。
「切换天气 / 改成晴天 / 调到下午一点」是场景 env 指令，`is_weather_time_query`
会先排除掉，照旧交给场景通道。
"""
from __future__ import annotations

import re
from datetime import date as _date, timedelta

from ._generic import QueryDomain, build_from, preview_from, route_from

# —— 询问天气（不是「切换天气」）——
_WEATHER_ASK_RE = re.compile(
    r"天气(?:怎么样|如何|咋样|情况|预报|查询)|天气预报|"
    r"(?:今天|现在|当前|实时|园区|明天|昨天)(?:的)?天气|"
    r"查.{0,6}天气|"
    r"气温|温度|空气质量|PM2\.?5|雾霾|风速|风向|"
    r"下雨吗|会下雨|降雨|下雪吗|会下雪"
)

# —— 询问日期/时间/星期 ——
_TIME_ASK_RE = re.compile(
    r"现在几点|几点了|现在(?:的)?时间|当前时间|现在(?:的)?日期|当前日期|"
    r"今天几号|今天几月几号|今天(?:是)?(?:星期几|周几|什么日子|什么日期)|"
    r"现在(?:是)?(?:星期几|周几)|几月几号|是星期几|是周几"
)

# —— 场景环境设置（「切换天气」「改成晴天」「调到下午一点」）：不是查询 ——
_SET_ENV_RE = re.compile(
    r"(切换|切换成|换成|换到|改成|改为|改一下|换一下|切一下|调一下|调整|设置|设成|调成|调到|变成)"
    r".{0,8}(天气|环境|时间|晴天|多云|阴天|小雨|中雨|大雨|暴雨|雷阵雨|雾|"
    r"小雪|中雪|大雪|暴雪|雨夹雪|白天|傍晚|夜晚|夜间|下雨|下雪|放晴|天晴)"
)

_YMD_RE = re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})")


def is_weather_time_query(query: str) -> bool:
    """这句是不是在问「天气 / 时间 / 星期」（L0 判定用）。"""
    q = str(query or "")
    if not q or _SET_ENV_RE.search(q):
        return False
    if _WEATHER_ASK_RE.search(q) or _TIME_ASK_RE.search(q):
        return True
    return bool(_YMD_RE.search(q) and re.search(r"星期|周几|几号|日期", q))


def _target_date(q: str) -> str:
    """天气/星期对应的日期：支持 明天/昨天 与显式 yyyy-MM-dd，默认今天。"""
    m = _YMD_RE.search(q)
    if m:
        year, month, day = (int(part) for part in m.groups())
        try:
            return _date(year, month, day).isoformat()
        except ValueError:
            pass
    if "明天" in q:
        return (_date.today() + timedelta(days=1)).isoformat()
    if "昨天" in q:
        return (_date.today() - timedelta(days=1)).isoformat()
    return _date.today().isoformat()


def extract_weather_time_slots(query: str) -> dict:
    """抽出 query_type + 工具参数（city / date）。"""
    q = str(query or "")
    if _WEATHER_ASK_RE.search(q):
        return {"query_type": "weather", "city": "园区", "date": _target_date(q)}
    if _YMD_RE.search(q) and re.search(r"星期|周几|几号|日期", q):
        return {"query_type": "week_of_date", "date": _target_date(q)}
    return {"query_type": "current_date"}


def _args_builder(slots: dict) -> dict:
    query_type = slots.get("query_type")
    if query_type == "weather":
        return {
            "city": slots.get("city") or "园区",
            "date": slots.get("date") or _date.today().isoformat(),
        }
    if query_type == "week_of_date":
        return {"date": slots.get("date") or _date.today().isoformat()}
    return {}


CONFIG = QueryDomain(
    name="weather_time",
    server="utils",
    description="时间与天气：当前日期/星期、园区实时天气",
    tool_name="weather_time__query",
    tool_description=(
        "查询时间或天气。适用于「今天天气怎么样」「现在几点」「今天几号/星期几」；"
        "工具会自己判断是天气还是日期时间。"
    ),
    extract_slots=extract_weather_time_slots,
    tool_map={
        "weather": "weather_service:getWeather",
        "current_date": "time_service:getCurrentDate",
        "week_of_date": "time_service:getWeekOfDayOfSpecificDate",
    },
    default_type="current_date",
    args_builder=_args_builder,
)


def build_domain(toolbox):
    return build_from(CONFIG, toolbox)


def route_plan(query: str):
    return route_from(CONFIG, query)


def preview_plan(query: str) -> dict:
    return preview_from(CONFIG, query)

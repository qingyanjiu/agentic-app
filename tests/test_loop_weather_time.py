"""时间 / 天气域（weather_time，sidecar /mcp/utils）的纯本地测试。

- L0 判定：天气/时间问句 → weather_time；「切换天气」等场景 env 指令不被抢；
- slots：weather / current_date / week_of_date 与 city / date 参数；
- router L0：不经过 BGE 分类器直接出计划。
"""
import asyncio
from datetime import date, timedelta

from agent.loop.domains import weather_time
from agent.loop.router import DOMAIN_PLANNERS, Router


def test_registered_in_router():
    assert DOMAIN_PLANNERS["weather_time"] is weather_time.route_plan


def test_is_weather_time_query_weather():
    for q in ["今天天气怎么样", "园区天气如何", "现在气温多少", "明天会下雨吗", "查一下天气"]:
        assert weather_time.is_weather_time_query(q), q


def test_is_weather_time_query_time():
    for q in ["现在几点", "现在几点了", "今天几号", "今天星期几", "今天周几"]:
        assert weather_time.is_weather_time_query(q), q


def test_scene_env_switch_is_not_weather_query():
    for q in ["切换天气", "把天气改成晴天", "改成下雨", "调到下午一点", "把环境切换成傍晚"]:
        assert not weather_time.is_weather_time_query(q), q


def test_slots_weather_defaults():
    slots = weather_time.extract_weather_time_slots("今天天气怎么样")
    assert slots["query_type"] == "weather"
    assert slots["city"] == "园区"
    assert slots["date"] == date.today().isoformat()


def test_slots_weather_tomorrow():
    slots = weather_time.extract_weather_time_slots("明天会下雨吗")
    assert slots["query_type"] == "weather"
    assert slots["date"] == (date.today() + timedelta(days=1)).isoformat()


def test_slots_specific_date_week():
    slots = weather_time.extract_weather_time_slots("2026-12-25是星期几")
    assert slots["query_type"] == "week_of_date"
    assert slots["date"] == "2026-12-25"


def test_slots_current_date():
    assert weather_time.extract_weather_time_slots("现在几点了")["query_type"] == "current_date"


def test_route_plan_tool_and_query_arg():
    plan = weather_time.route_plan("今天天气怎么样")
    assert plan.tool == "weather_time__query"
    assert plan.args == {"query": "今天天气怎么样"}
    assert plan.query_type == "weather"


def test_router_l0_weather():
    plan = asyncio.run(Router().route("今天天气怎么样"))
    assert plan is not None
    assert plan.level == "L0"
    assert plan.domain == "weather_time"
    assert plan.tool == "weather_time__query"
    assert plan.reason == "weather_time"


def test_router_l0_time():
    plan = asyncio.run(Router().route("现在几点了"))
    assert plan is not None
    assert plan.domain == "weather_time"
    assert plan.query_type == "current_date"


def test_router_switch_weather_is_not_weather_time():
    """「切换天气」是场景 env 指令，不能被天气查询（weather_time）抢走。

    注：loop-only 的 classifier 目前没有「切换天气」那条场景强词（real-agent 有），
    所以这里不要求它一定进 scene，只要求不被 weather_time 命中。
    """
    assert weather_time.is_weather_time_query("切换天气") is False
    plan = asyncio.run(Router().route("切换天气"))
    assert plan is None or plan.domain != "weather_time"

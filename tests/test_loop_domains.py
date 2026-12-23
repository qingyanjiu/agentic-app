"""14 个业务域的装配与路由测试（纯本地，不连 MCP）。"""
import pytest

from agent.loop import build_registry
from agent.loop.router import DOMAIN_PLANNERS

# 域 → 一句典型问法 → 期望的 loop 工具
CASES = [
    ("person_status", "现在园区有多少人", "person_status__query"),
    ("security_status", "今天的安防告警列表", "security_status__query"),
    ("canteen_status", "本周菜谱是什么", "canteen_status__query"),
    ("vehicle_status", "还剩多少停车位", "vehicle_status__query"),
    ("information_status", "今天发了多少条信息", "information_status__query"),
    ("energy_status", "今天总能耗多少", "energy_status__query"),
    ("meeting_status", "今天开了多少会", "meeting_status__query"),
    ("emergency_fire", "消防设备有多少", "emergency_fire__query"),
    ("emergency_perimeter", "周界告警统计", "emergency_perimeter__query"),
    ("device_status", "设备健康度怎么样", "device_status__query"),
    ("device_query", "3楼的门禁设备都列一下", "device_query__list"),
    ("compositive_overview", "园区基本情况", "compositive_overview__query"),
    ("twins_inspection", "今天巡检完成了吗", "twins_inspection__query"),
    ("weather_time", "今天天气怎么样", "weather_time__query"),
]


def test_all_14_domains_registered():
    assert len(DOMAIN_PLANNERS) == 14
    for domain, _, _ in CASES:
        assert domain in DOMAIN_PLANNERS


@pytest.mark.parametrize("domain,query,expected_tool", CASES)
def test_route_plan_resolves_to_expected_tool(domain, query, expected_tool):
    plan = DOMAIN_PLANNERS[domain](query)
    assert plan.tool == expected_tool


def test_registry_exposes_all_tools():
    registry = build_registry()
    # 13 个域各 1 个工具，device_query 有 list/detail 两个
    assert len(registry.tools) == 15
    names = registry.tool_names()
    for _, _, tool in CASES:
        assert tool in names


def test_device_detail_missing_param_is_reported():
    plan = DOMAIN_PLANNERS["device_query"]("查一下设备详情")
    assert plan.tool == "device_query__detail"
    assert plan.missing == ["device_keyword"]


def test_device_info_with_floor_is_list_not_detail():
    """「3楼的设备信息呢」是整层清单，不能被「设备信息」误判成详情。

    线上：这句话被连问两轮「哪台设备」，用户改口「查下3楼的」才出清单。
    """
    plan = DOMAIN_PLANNERS["device_query"]("3楼的设备信息呢")
    assert plan.tool == "device_query__list"
    assert plan.missing == []


def test_device_info_with_demonstrative_still_detail():
    """「这台设备的信息」有单台指向，仍是详情，并追问设备名。"""
    plan = DOMAIN_PLANNERS["device_query"]("这台设备的信息")
    assert plan.tool == "device_query__detail"
    assert plan.missing == ["device_keyword"]


def test_unknown_subtype_returns_empty_tool():
    """人态势的 location/trace 后端未接入，应返回空 tool（走 L2 或直接告知）。"""
    plan = DOMAIN_PLANNERS["person_status"]("张三现在在哪里")
    assert plan.tool in ("", "person_status__query")


# ------------------------------------------------------------------
# 子类型 → MCP 工具 的映射（线上问题：问什么都打同一个 MCP 工具）
#
# 根因：slots.py 里一半抽取器给 query_type，另一半给 event_type，
# 而 _generic.QueryDomain.resolve 只读 query_type → 会议/食堂/信息发布/安防
# 四个域永远落到 default_type。表现就是"走的 MCP 不对"。
# ------------------------------------------------------------------
def test_meeting_subtype_maps_to_expected_mcp_tool():
    from agent.loop.domains import meeting_status as domain

    cases = {
        "列出各会议室使用情况": ("meeting_room_overview", "meeting:getMeetingRoomOverview"),
        "各会议室使用情况": ("meeting_room_overview", "meeting:getMeetingRoomOverview"),
        "会议室概览": ("meeting_room_overview", "meeting:getMeetingRoomOverview"),
        "会议室现在有人吗": ("meeting_room_status", "meeting:getMeetingRoomStatus"),
        "今天的会议列表": ("room_meet_list_by_day", "meeting:getRoomMeetListByDay"),
        "哪个会议室用得最多": ("high_freq_meeting_rooms", "meeting:getHighFrequencyMeetingRooms"),
    }
    for query, (expected_type, expected_tool) in cases.items():
        query_type, tool, _args, _missing = domain.CONFIG.resolve(query)
        assert query_type == expected_type, query
        assert tool == expected_tool, query


def test_meeting_types_are_not_all_the_same_tool():
    """所有子类型塌成一个工具，是这次 bug 的症状。"""
    from agent.loop.domains import meeting_status as domain

    tools = {
        domain.CONFIG.resolve(q)[1]
        for q in [
            "列出各会议室使用情况",
            "会议室现在有人吗",
            "今天的会议列表",
            "哪个会议室用得最多",
        ]
    }
    assert len(tools) >= 4


def test_event_type_domains_resolve_distinct_tools():
    """用 event_type 的四个域都不能塌到 default_type。"""
    from agent.loop.domains import canteen_status, meeting_status, security_status

    # 食堂：三种问法三种工具（原先全部是 week_menu）
    canteen = {canteen_status.CONFIG.resolve(q)[1] for q in [
        "今天食堂多少人", "本周菜谱", "什么菜最受欢迎",
    ]}
    assert len(canteen) == 3

    # 会议：概览与状态必须分开
    assert (
        meeting_status.CONFIG.resolve("会议室概览")[1]
        != meeting_status.CONFIG.resolve("会议室现在有人吗")[1]
    )

    # 安防：至少不会因为字段名不认而全部落空
    for query in ["今天的告警", "巡检趋势"]:
        _query_type, tool, _args, _missing = security_status.CONFIG.resolve(query)
        assert tool, query


# ------------------------------------------------------------------
# 子类型 → MCP 工具 全量矩阵
#
# 用真实说法（不是规则原文）当输入，锁住"这句话该打哪个 MCP 工具"。
# 加新说法就往这张表里加一行——MISS 就说明规则漏了词或顺序被抢了。
# ------------------------------------------------------------------
def _configs():
    from agent.loop.domains import (
        canteen_status,
        compositive_overview,
        device_status,
        emergency_fire,
        emergency_perimeter,
        energy_status,
        information_status,
        meeting_status,
        security_status,
        twins_inspection,
        vehicle_status,
    )

    return {m.CONFIG.name: m.CONFIG for m in [
        meeting_status, canteen_status, security_status, energy_status,
        information_status, vehicle_status, twins_inspection,
        emergency_fire, emergency_perimeter, compositive_overview, device_status,
    ]}


SUBTYPE_MATRIX = [
    # 会议
    ("meeting_status", "列出各会议室使用情况", "meeting_room_overview"),
    ("meeting_status", "会议室概览", "meeting_room_overview"),
    ("meeting_status", "会议室现在有人吗", "meeting_room_status"),
    ("meeting_status", "哪些会议室空闲", "meeting_room_status"),
    ("meeting_status", "今天开了多少会", "number_of_meetings"),
    ("meeting_status", "今天有几场会", "number_of_meetings"),
    ("meeting_status", "今天的会议列表", "room_meet_list_by_day"),
    ("meeting_status", "今天有什么会", "room_meet_list_by_day"),
    ("meeting_status", "哪个会议室用得最多", "high_freq_meeting_rooms"),
    ("meeting_status", "会议室使用排行", "high_freq_meeting_rooms"),
    ("meeting_status", "平均会议时长", "meeting_statistics"),
    # 食堂
    ("canteen_status", "今天食堂多少人", "dining_count"),
    ("canteen_status", "本周菜谱", "week_menu"),
    ("canteen_status", "什么菜最受欢迎", "dish_rank"),
    # 安防
    ("security_status", "今天的告警", "alarm_list"),
    ("security_status", "安防概览", "ai_overview"),
    ("security_status", "告警总览", "ai_overview"),
    ("security_status", "安全指数", "security_index"),
    ("security_status", "园区安全吗", "security_index"),
    ("security_status", "告警趋势", "ai_trend"),
    ("security_status", "巡查任务", "patrol"),
    # 能源
    ("energy_status", "今天用水多少", "realtime_water"),
    ("energy_status", "本月电费", "overall_energy"),
    ("energy_status", "总能耗", "overall_energy"),
    ("energy_status", "用电排名", "electricity_rank"),
    ("energy_status", "水表在线情况", "metering_equipment"),
    # 其余域的关键子类型
    ("information_status", "今天发了几条信息", "info_view"),
    ("vehicle_status", "还剩多少停车位", "parking_space"),
    ("vehicle_status", "今天的车辆通行记录", "traffic_flow"),
    ("twins_inspection", "今天巡检任务", "today_tasks"),
    ("twins_inspection", "巡检统计", "inspection_statistics"),
    ("emergency_fire", "消防设备有多少", "fire_assets"),
    ("emergency_perimeter", "周界告警统计", "perimeter_alarm_stats"),
    ("compositive_overview", "园区基本情况", "basic_info"),
    ("device_status", "设备健康度", "category_health"),
]


@pytest.mark.parametrize("domain, query, expected_type", SUBTYPE_MATRIX)
def test_subtype_maps_to_expected_mcp_tool(domain, query, expected_type):
    config = _configs()[domain]
    query_type, tool, _args, _missing = config.resolve(query)

    assert query_type == expected_type, (
        f"{domain} / {query!r} 判成 {query_type}（期望 {expected_type}），"
        f"会打到 {tool}"
    )
    # 抽出来的子类型必须真能映射到工具，否则等于"后端未接入"
    assert tool == config.tool_map[expected_type]


@pytest.mark.parametrize("domain", sorted({item[0] for item in SUBTYPE_MATRIX}))
def test_neutral_query_falls_back_to_a_real_tool(domain):
    """兜底子类型必须在 tool_map 里。

    slots.py 里有 7 个抽取器的兜底原来写成 `count`，而 tool_map 从来没有 count，
    结果"规则没命中"就变成工具解析成 None → 用户看到"后端暂未接入"。
    """
    config = _configs()[domain]

    for probe in ["你好", "随便问问"]:
        query_type, tool, _args, _missing = config.resolve(probe)
        assert tool is not None, (
            f"{domain} / {probe!r} 落到 {query_type}（不在 tool_map），"
            f"default={config.default_type}"
        )


# ----------------------------------------------------------------------
# 人员态势：后端返回的是一句中文，不是 JSON（模型曾照描述当成 JSON 解析失败）
# ----------------------------------------------------------------------
def test_person_status_picks_the_asked_number():
    """"现在园区有多少人"只回答实时在园人数，别把三项全倒出来。"""
    from agent.loop.domains.person_status import _pick

    raw = "实时在园人数：375人；今日进入人数：472人；今日离开人数：97人。"
    # 数字带单位、句号收尾：这段常被 L1 直出，没标点会粘下一句
    assert _pick(raw, "realtime") == "实时在园人数：375人。"
    assert _pick(raw, "count") == "实时在园人数：375人。"
    assert _pick(raw, "enter") == "今日进入人数：472人。"
    assert _pick(raw, "leave") == "今日离开人数：97人。"


def test_person_status_keeps_chart_data_untouched():
    """流动/结构是图表数据，不能被句子抽取改写。"""
    from agent.loop.domains.person_status import _pick

    flow = '[{"进入人数": [1, 2, 3]}]'
    assert _pick(flow, "flow") == flow
    assert _pick('{"公司A": 12}', "structure") == '{"公司A": 12}'


def test_person_status_falls_back_to_raw_when_field_missing():
    """抽不到就原样返回，宁可多给也不能丢数据。"""
    from agent.loop.domains.person_status import _pick

    raw = "实时在园人数：0人"
    assert _pick(raw, "leave") == raw
    assert _pick("", "realtime") == ""


# ----------------------------------------------------------------------
# 接口正常但没数据：要说"没有"，不能说"服务异常"
# ----------------------------------------------------------------------
def test_empty_payload_detection():
    from agent.loop.domains._generic import _is_empty_payload

    for raw in [None, "", "  ", "null", "NULL", "[]", "{}", "[ ]"]:
        assert _is_empty_payload(raw) is True, raw
    # 有内容就不能判空
    for raw in ['[{"a": 1}]', "实时在园人数：0人", "0", '{"todayCount": 0}']:
        assert _is_empty_payload(raw) is False, raw


def test_security_empty_result_says_no_alarm_not_failure():
    """实测 getSecurityAlarmList 今天返回字面 "null"，isError=False。"""
    import asyncio
    import json

    from agent.loop.domains import security_status

    class Box:
        async def call(self, server, tool, args=None):
            return "null"

    tool = {
        t.name: t for t in security_status.build_domain(Box()).tools
    }["security_status__query"]

    out = asyncio.run(tool.execute({"query": "今天园区安防事件有哪些"}))

    assert out.is_error is False
    assert "没有安防告警事件" in out.text
    # 明确禁止的三种瞎猜都要点到，否则模型换个说法继续编
    assert "不是故障" in out.text
    assert "服务异常" in out.text          # 作为"不要说"的宾语出现
    assert "稍后再试" in out.text


def test_empty_result_does_not_trigger_for_normal_payload():
    """有数据时不能走空结果分支。"""
    import asyncio
    import json

    from agent.loop.domains import security_status

    class Box:
        async def call(self, server, tool, args=None):
            return json.dumps([{"alarmTypeName": "周界入侵", "handleStat": "0"}],
                              ensure_ascii=False)

    tool = {
        t.name: t for t in security_status.build_domain(Box()).tools
    }["security_status__query"]

    out = asyncio.run(tool.execute({"query": "今天园区安防事件有哪些"}))

    assert "周界入侵" in out.text
    assert "没有安防告警事件" not in out.text


# ----------------------------------------------------------------------
# getEquipClass 返回 ECharts 饼图 JSON：工具层要转成人话，别让模型贴 JSON
# ----------------------------------------------------------------------
ECHARTS = (
    '[{"itemStyle":{"color":"#3288F9"},"name":"监控","value":268},'
    '{"itemStyle":{"color":"#F8B70B"},"name":"门禁","value":97},'
    '{"itemStyle":{"color":"#00C9A7"},"name":"广播","value":21}]'
)


def test_equip_class_json_becomes_readable_list():
    from agent.loop.domains.device_status import _format_equip_class

    text = _format_equip_class(ECHARTS, "equip_class")

    assert "{" not in text and "itemStyle" not in text
    lines = text.splitlines()
    # 行尾必须带分号：清单会进语音播报，没标点会连读下一行
    assert lines[0] == "设备类型统计（各类合计 386 台）："
    assert lines[1] == "- 监控 268 台（69%）；"
    assert lines[2] == "- 门禁 97 台（25%）；"
    assert lines[3] == "- 广播 21 台（5%）；"


def test_equip_class_formatter_is_scoped():
    """别的子类型、非 JSON、结构不符都原样返回，不瞎猜。"""
    from agent.loop.domains.device_status import _format_equip_class

    assert _format_equip_class(ECHARTS, "category_health") == ECHARTS
    assert _format_equip_class("实时文本", "equip_class") == "实时文本"
    assert _format_equip_class('[{"foo": 1}]', "equip_class") == '[{"foo": 1}]'
    assert _format_equip_class("[]", "equip_class") == "[]"


def test_device_status_tool_uses_formatter():
    """工具出口就是人话，L1/L2 拿到的内容一致。"""
    import asyncio

    from agent.loop.domains import device_status as ds

    class Box:
        async def call(self, server, tool, args=None):
            return ECHARTS

    tool = {
        t.name: t for t in ds.build_domain(Box()).tools
    }["device_status__query"]

    out = asyncio.run(tool.execute({"query": "设备类型统计"}))

    assert out.text.startswith("设备类型统计（各类合计 386 台）：")
    assert "itemStyle" not in out.text


class TestTimeArgs:
    """时间参数怎么落到 MCP：全用固定输入，不依赖"今天"是哪天。

    历史事故：「本周的会议安排」原本连 startTime/endTime 都没传（工具参数是
    {}），平台按默认口径返回，用户看到的不是本周；补上后又发现两处边界错：
    span 的 end 是"现在时刻"（周四问本周只查到周四），point 的 end 取了 [0]
    （「下周」变成只查第一天）。
    """

    def _args(self, query_type, date_slot):
        from agent.loop.domains._generic import time_args_for

        build = time_args_for("room_meet_list_by_day")
        return build({"event_type": query_type, "date": date_slot})

    def test_span_week_end_extends_to_sunday(self):
        # 2026-11-19 是周四，jionlp 给的 end 就是"现在"
        args = self._args(
            "room_meet_list_by_day",
            {
                "time_type": "span",
                "start_time": "2026-11-16T00:00:00",
                "end_time": "2026-11-19T16:22:13",
                "raw": "本周",
            },
        )
        assert args == {"startTime": "2026-11-16", "endTime": "2026-11-22"}

    def test_span_month_end_extends_to_month_end(self):
        args = self._args(
            "room_meet_list_by_day",
            {
                "time_type": "span",
                "start_time": "2026-11-01T00:00:00",
                "end_time": "2026-11-19T16:22:13",
                "raw": "本月",
            },
        )
        assert args == {"startTime": "2026-11-01", "endTime": "2026-11-30"}

    def test_span_without_span_word_keeps_original_end(self):
        """「近三天」这类本来就该到"现在"，不能补到周末。"""
        args = self._args(
            "room_meet_list_by_day",
            {
                "time_type": "span",
                "start_time": "2026-11-17T00:00:00",
                "end_time": "2026-11-19T16:22:13",
                "raw": "近三天",
            },
        )
        assert args == {"startTime": "2026-11-17", "endTime": "2026-11-19"}

    def test_point_single_day(self):
        args = self._args(
            "room_meet_list_by_day",
            {
                "time_type": "point",
                "start_time": ["2026-11-19 00:00:00", "2026-11-19 23:59:59"],
                "end_time": ["2026-11-19 00:00:00", "2026-11-19 23:59:59"],
                "raw": "今天的会议安排",
            },
        )
        assert args == {"startTime": "2026-11-19", "endTime": "2026-11-19"}

    def test_point_multi_day_range_keeps_last_day(self):
        """jionlp 给「下周」的是 [首日, 末日]，结束日必须取 [-1]。"""
        args = self._args(
            "room_meet_list_by_day",
            {
                "time_type": "point",
                "start_time": ["2026-11-23 00:00:00", "2026-11-29 23:59:59"],
                "end_time": ["2026-11-23 00:00:00", "2026-11-29 23:59:59"],
                "raw": "下周的会议安排",
            },
        )
        assert args == {"startTime": "2026-11-23", "endTime": "2026-11-29"}

    def test_query_type_outside_whitelist_gets_no_args(self):
        """其它子类型的工具没有这两个参数，多传会被 MCP schema 拒。"""
        args = self._args(
            "meeting_statistics",
            {
                "time_type": "span",
                "start_time": "2026-11-16T00:00:00",
                "end_time": "2026-11-19T16:22:13",
                "raw": "本周",
            },
        )
        assert args == {}

    def test_missing_date_slot_yields_empty(self):
        assert self._args("room_meet_list_by_day", {}) == {}

    def test_canteen_and_security_send_time_to_the_right_tools(self):
        """食堂/安防里真用时间的工具要带上 yyyy-MM-dd 的区间。"""
        import re

        from agent.loop.domains import canteen_status as c, security_status as s

        for plan in (
            c.preview_plan("今天多少人吃饭"),      # dining_count
            c.preview_plan("本周菜品排行"),        # dish_rank
            s.preview_plan("今天的AI告警情况"),     # getAiAlertSituation
            s.preview_plan("今天的AI巡查事件"),     # getAiInspectionEvents
            s.preview_plan("今天的分类告警明细"),   # getAlarmListWithType
        ):
            args = plan["args"]
            assert set(args) == {"startTime", "endTime"}, plan
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", args["startTime"]), plan
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", args["endTime"]), plan
            assert args["startTime"] <= args["endTime"], plan

    def test_time_not_sent_to_tools_that_cannot_use_it(self):
        """这三处传了也没用（或格式不对），必须保持空参数。

        - week_menu：sidecar 方法无时间参数，多传会被 schema 拒
        - ai_trend -> getAlertSituation：要 ISO（2026-09-01T00:00:00），不是 yyyy-MM-dd
        - inspection_trend -> getInspectionTrend：参数名是 date，不是 startTime
        - alarm_list -> getSecurityAlarmList：无参数，时间由后端自己定
        """
        from agent.loop.domains import canteen_status as c, security_status as s

        assert c.preview_plan("本周菜谱")["args"] == {}
        assert s.preview_plan("今天的安防告警列表")["args"] == {}

    def test_security_iso_mode_for_alert_situation(self):
        """getAlertSituation 要 ISO（2026-09-01T00:00:00），不是 yyyy-MM-dd。"""
        from agent.loop.domains import security_status as s

        args = s.preview_plan("今天的安防告警趋势")["args"]
        assert args["startTime"].endswith("T00:00:00"), args
        assert args["endTime"].endswith("T23:59:59"), args

    def test_security_date_mode_only_for_single_day(self):
        """getInspectionTrend 只有 date；区间宁可不传，也不能压成周一那一天。"""
        from agent.loop.domains import security_status as s

        single = s.preview_plan("今天的巡查趋势")
        assert single["query_type"] == "inspection_trend"
        assert set(single["args"]) == {"date"}, single
        assert s.preview_plan("本周巡查趋势")["args"] == {}

    def test_fire_days_mode(self):
        """消防只有 days（从今天往前 N 天），区间末日不是今天就不传。"""
        from agent.loop.domains import emergency_fire as f

        assert f.preview_plan("今天火警几条")["args"] == {"days": 1}
        assert f.preview_plan("近三天的火警")["args"] == {"days": 3}
        assert f.preview_plan("昨天有几条火警")["args"] == {}

    def test_count_fallback_still_gets_time_args(self):
        """count 是抽取器的"没认出"标记，回落 default_type 后参数不能丢。

        修之前：resolve 把 query_type 改成 fire_alarm_list 去选工具，却把原始
        slots（query_type='count'）交给 args_builder，白名单判空 →
        「今天火警几条」静默退化成后端的默认 7 天。
        """
        from agent.loop.domains import emergency_fire as f

        plan = f.preview_plan("今天火警几条")
        assert plan["query_type"] == "fire_alarm_list"
        assert plan["args"] == {"days": 1}

    def test_person_flow_type_granularity(self):
        """人员流动只有 day/week/month 三档，按问法映射，不能传区间。

        sidecar 的 getTodayPersonnelFlow 只有一个 type 参数（day=今天按小时、
        week=近7天、month=近30天）。之前 loop 侧一律传空参数，于是
        「本周进入人数趋势」拿到的是今天的按小时数据。
        """
        from agent.loop.domains import person_status as p

        for query, expected in (
            ("今天人员进出情况", "day"),
            ("本周进入人数趋势", "week"),
            ("本月人员流动", "month"),
            ("人员流动情况", "day"),
        ):
            plan = p.preview_plan(query)
            assert plan["tool"].endswith("getTodayPersonnelFlow"), plan
            assert plan["args"] == {"type": expected}, plan

        # 接口表达不了的粒度：不传 type，由模型说明只有这三档
        assert p.preview_plan("昨天人员流动")["args"] == {}

    def test_person_flow_formatter_labels_enter_leave(self):
        """oneData/twoData 本身没有语义，必须在工具层翻成进入/离开。

        线上实测：模型拿到原始 JSON 后输出「结果未标注哪组是进入、哪组是离开，
        00:00 2 / 5」——用户根本看不出哪组是哪组。
        """
        from agent.loop.domains.person_status import _format_flow

        raw = (
            '{"category":["08:00","09:00"],'
            '"data":{"oneData":[262,12],"twoData":[50,24]}}'
        )
        text = _format_flow(raw, "day")
        assert "进入合计 274 人" in text, text
        assert "离开合计 74 人" in text, text
        assert "08:00 进入 262 人、离开 50 人" in text, text
        assert "今天按小时" in text, text

        # 全零时段不列：小时粒度 24 个点，全列出来会把有用信息冲掉
        zero = '{"category":["00:00","08:00"],"data":{"oneData":[0,5],"twoData":[0,0]}}'
        assert "00:00" not in _format_flow(zero, "day")

        # 不是 JSON 就原样返回，别把正常文本吃掉
        assert _format_flow("null", "day") == "null"
        assert _format_flow("实时在园人数：375人", "day") == "实时在园人数：375人"


def test_zero_values_keep_units_and_lines_end_with_punctuation():
    """0 也要带单位、每行以标点结尾 —— 这段会直接进语音播报。

    裸数字容易被 TTS 吞掉或读糊；行尾没标点会把下一行连读成一句话。
    """
    import json as jsonlib

    from agent.loop.domains.device_status import _format_equip_class
    from agent.loop.domains.person_status import _format_flow

    text = _format_equip_class(
        jsonlib.dumps(
            [{"name": "消防", "value": 386}, {"name": "空调", "value": 0}],
            ensure_ascii=False,
        ),
        "equip_class",
    )
    # 0 值类目照样写「0 台（0%）」，不能只剩一个 0
    assert "- 空调 0 台（0%）；" in text, text
    for line in text.splitlines()[1:]:
        assert line.endswith("；"), line

    flow = _format_flow(
        '{"category":["09:00"],"data":{"oneData":[12],"twoData":[0]}}', "day"
    )
    # 离开为 0 也要写「0 人」，且整行以分号收尾
    assert "- 09:00 进入 12 人、离开 0 人；" in flow, flow
    for line in flow.splitlines()[1:]:
        assert line.endswith("；"), line


def test_energy_overall_json_gets_units_and_punctuation():
    """总体能耗只回数字（{"electricity":{"annual","today"},...}），必须补单位。

    线上回答是「今日用电量：0」——没有单位也没有标点，语音播报容易读糊或跳过。
    单位按项目既有口径：电→千瓦时，水→吨。
    """
    import json as jsonlib

    from agent.loop.domains.energy_status import CONFIG, _format_overall_energy

    assert CONFIG.formatter is not None, "energy 域必须挂 formatter，否则模型拿到裸数字"
    text = _format_overall_energy(
        jsonlib.dumps(
            {
                "electricity": {"annual": 171856.3, "today": 0},
                "water": {"annual": 0, "today": 0},
            }
        ),
        "overall_energy",
    )
    lines = text.splitlines()
    # 0 也要写「0 千瓦时」「0 吨」，不能只剩一个 0
    assert lines[0] == "今日用电 0 千瓦时；今日用水 0 吨。", text
    assert lines[1] == "年度累计用电 171856.3 千瓦时；年度累计用水 0 吨。", text
    for line in lines:
        assert line.endswith("。"), line
    # 其他子类型（排行/表具/设备状态）不能被这个 formatter 改写
    assert _format_overall_energy('{"a": 1}', "electricity_rank") == '{"a": 1}'
    assert _format_overall_energy("null", "overall_energy") == "null"

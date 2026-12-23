# -*- coding: utf-8 -*-
"""
场景控制 LangGraph 测试（不连 sidecar、不连真实 LLM）。

覆盖：
  1. LLM 规划 → 选工具 → 带 X-Session-Id 调用 → 回答只出现"已下发"
  2. 缺必填参数 → ask 事件追问，不发动作
  3. llm=None → 规则兜底（楼层/视角/监控）
  4. 工具调用异常 → error + done，且不谎报成功
  5. 破坏性动作（防区/巡检任务）额外提示"会改变现场状态"
"""
from conftest import FakeLLM, answers_of, asks_of, events_of, run
from graph.scene_control_langgraph import build_scene_control_graph


# sidecar /mcp/scene 的工具定义（字段口径与 tools/list 返回一致）
ENV_WEATHER_ENUM = [
    "晴天", "多云", "阴天", "小雨", "中雨", "大雨", "暴雨",
    "雷阵雨", "雾", "小雪", "中雪", "大雪", "暴雪", "雨夹雪",
]

SCENE_TOOLS = [
    {
        "name": "scene_switch_floor",
        "description": "切换楼层，-1=B1，11/99=整栋",
        "inputSchema": {
            "type": "object",
            "properties": {
                "floor": {"type": "integer", "description": "楼层"},
                "focus": {"type": "boolean", "description": "是否聚焦"},
            },
            "required": ["floor"],
        },
    },
    {
        "name": "scene_reset_view",
        "description": "重置视角",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "scene_show_camera",
        "description": "显示指定摄像头画面",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string", "description": "摄像头点位标识"},
                "floor": {"type": "integer", "description": "楼层"},
            },
            "required": ["tag"],
        },
    },
    {
        "name": "scene_set_area_state",
        "description": "防区布防/撤防（破坏性）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "state": {"type": "string", "enum": ["布防", "撤防"]},
            },
            "required": ["tag", "state"],
        },
    },
    {
        "name": "scene_set_env",
        "description": "设置场景环境（时间/天气）",
        "inputSchema": {
            "type": "object",
            "properties": {
                # 与 sidecar 实际契约一致：24 小时制时间字符串
                "env_time": {"type": "string", "description": "场景时间，格式 HH:MM:SS"},
                # 与 sidecar tools/list 一致：天气只接受这些枚举值
                "env_weather": {"type": "string", "enum": ENV_WEATHER_ENUM},
            },
        },
    },
    {
        "name": "get_scene_state",
        "description": "查询场景当前状态",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "scene_show_person_track",
        "description": "查询指定人员的轨迹：返回该人在所有楼层的抓拍点位，并下发到场景页",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "要查询轨迹的人员姓名，如 张三"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "scene_show_visitor_track",
        "description": "展示访客轨迹",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "scene_close_track",
        "description": "关闭人员轨迹并回到整栋楼",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class FakeSceneClient:
    def __init__(self, action_result=None, action_error=None, state_delay=0.0):
        self.state_text = '{"floor": 1, "pois": []}'
        self.state_delay = state_delay
        self.action_result = action_result or (
            '已下发动作 scene_switch_floor（floor=3, focus=True）。\n'
            "注意：这只代表动作帧已送到场景页面，UE 不回执。\n"
            '回复用户时不要说"已完成"，只能说"已下发"。'
        )
        self.action_error = action_error
        self.calls = []
        self.list_tools_calls = 0

    async def list_tools(self):
        self.list_tools_calls += 1
        return SCENE_TOOLS

    async def get_scene_state(self, x_session_id=None):
        self.calls.append(("get_scene_state", {}, x_session_id))
        if self.state_delay:
            import asyncio
            await asyncio.sleep(self.state_delay)
        return self.state_text

    async def call_tool(self, name, arguments, x_session_id=None):
        self.calls.append((name, arguments, x_session_id))
        if self.action_error is not None:
            raise self.action_error
        return self.action_result


def _input(query, scene_session_id="scene-abc", current_query=None):
    return {
        "slots": {},
        "missing_params": [],
        "ask_count": 0,
        "unrelated_count": 0,
        "last_question": "",
        "original_query": query,
        "current_query": current_query if current_query is not None else query,
        "answer": None,
        "error": None,
        "done": False,
        "events": [],
        "scene_session_id": scene_session_id,
    }


def _action_calls(client):
    """过滤掉规划前的 get_scene_state 快照调用"""
    return [c for c in client.calls if c[0] != "get_scene_state"]


def test_llm_plan_calls_tool_with_scene_session():
    client = FakeSceneClient()
    # 带 tag 的监控指令不走规则快通道，验证 LLM 规划链路
    llm = FakeLLM('{"tool": "scene_show_camera", "arguments": {"tag": "CY-HIK-JK-001"}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("看下 CY-HIK-JK-001 的监控")))

    # 动作帧带上了前端声明的场景会话
    assert _action_calls(client) == [
        ("scene_show_camera", {"tag": "CY-HIK-JK-001"}, "scene-abc")
    ]

    answer = answers_of(final)[0]
    assert answer == "已下发：打开监控画面。", answer
    assert "已完成" not in answer
    # 内部提示不能透给用户
    assert "回复用户时" not in answer
    assert "已完成" not in answer
    assert len(events_of(final, "done")) == 1

    # 规划提示词只带工具清单；不再为规划预取场景快照
    prompt = llm.prompts[0]
    assert "scene_switch_floor" in prompt
    assert "scene_show_camera" in prompt
    assert "当前场景状态" not in prompt
    assert all(c[0] != "get_scene_state" for c in client.calls)


def test_llm_need_clarify_asks_without_action():
    client = FakeSceneClient()
    llm = FakeLLM('{"need_clarify": true, "question": "请告诉我摄像头点位的 tag"}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("看下监控")))

    assert asks_of(final)[0]["question"] == "请告诉我摄像头点位的 tag"
    assert _action_calls(client) == []          # 没下发任何动作
    assert events_of(final, "done") == []       # 追问轮不结束回合


def test_schema_required_args_enforced_even_if_llm_omits():
    """LLM 给了工具但漏了必填 tag：不能盲调，改追问"""
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_show_camera", "arguments": {"floor": 3}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("看下三楼的监控")))

    assert _action_calls(client) == []
    assert "点位/对象标识" in asks_of(final)[0]["question"]


def test_rule_fallback_switch_floor():
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("切换到3楼")))

    assert _action_calls(client) == [("scene_switch_floor", {"floor": 3, "focus": True}, "scene-abc")]
    # 助手口吻；底线是不能宣称"已完成"（UE 不回执）
    assert answers_of(final)[0] == "已下发：切换到 3 层。"


def test_rule_fallback_reset_view():
    client = FakeSceneClient(action_result="已下发动作 scene_reset_view（无参数）。")
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("把视角复位")))

    assert _action_calls(client)[0][0] == "scene_reset_view"


def test_rule_fallback_person_track():
    """「画一下张三的轨迹」→ scene_show_person_track，人名从原话抠出来。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("画一下张三的轨迹")))

    tool, args, _ = _action_calls(client)[0]
    assert tool == "scene_show_person_track"
    assert args == {"name": "张三"}


def test_rule_person_track_without_name_asks():
    """没人名时追问，不能退化成访客轨迹（那是访客统计，不是某个人的路径）。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("看人员轨迹")))

    assert _action_calls(client) == []
    assert "谁的轨迹" in asks_of(final)[0]["question"]


def test_rule_visitor_track_not_stolen_by_person_track():
    """「访客轨迹」仍走 scene_show_visitor_track，不被人员轨迹规则抢走。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("显示访客轨迹")))

    assert _action_calls(client)[0][0] == "scene_show_visitor_track"

def test_rule_person_track_without_verb():
    """「张三的轨迹」不带动词也要直发，不能等 LLM（掉 L2 只会说没这个功能）。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("张三的轨迹")))

    tool, args, _ = _action_calls(client)[0]
    assert tool == "scene_show_person_track"
    assert args == {"name": "张三"}


def test_rule_person_track_position_word():
    """「查询张三今天的位置轨迹」→ scene_show_person_track，人名仍是张三。

    「位置轨迹」是口语里最常见的叫法，只认「轨迹」时规则抠不出人、
    还会退化成追问「谁的轨迹」；走 LLM 时又可能被引导去问 tag。
    """
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("查询张三今天的位置轨迹")))

    tool, args, _ = _action_calls(client)[0]
    assert tool == "scene_show_person_track"
    assert args == {"name": "张三"}


def test_rule_person_track_today_without_de():
    """「查询张三今日轨迹」：没有「的」、时间在轨迹前，也要直发人员轨迹。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("查询张三今日轨迹")))

    tool, args, _ = _action_calls(client)[0]
    assert tool == "scene_show_person_track"
    assert args == {"name": "张三"}


def test_rule_person_track_where_is_he():
    """「张三现在在哪」→ 人员轨迹（不是设备、不是场景状态）。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("张三现在在哪")))

    tool, args, _ = _action_calls(client)[0]
    assert tool == "scene_show_person_track"
    assert args == {"name": "张三"}


def test_rule_person_track_place_where_is_not_person():
    """食堂/会议室这类地点名不能当成人员轨迹（直接测规则，不受 SCENE_TOOLS 限制）。"""
    from graph.scene_control_langgraph import _rule_based_plan

    tool_map = {"scene_show_dining": {}, "scene_show_meeting_rooms": {},
                "scene_show_person_track": {}}
    plan = _rule_based_plan("食堂在哪", tool_map)
    assert plan and plan.get("tool") == "scene_show_dining"
    plan = _rule_based_plan("会议室在哪", tool_map)
    assert plan and plan.get("tool") == "scene_show_meeting_rooms"


def test_rule_person_track_strips_time_word():
    """「展示张三今天的轨迹」人名是张三 —— 时间词不是人名的一部分。

    不剥掉的话后端会按「张三今天」去查，匹配不上就随机返回别人的轨迹。
    """
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("展示张三今天的轨迹")))

    tool, args, _ = _action_calls(client)[0]
    assert tool == "scene_show_person_track"
    assert args == {"name": "张三"}


def test_rule_person_track_only_time_asks():
    """「今天的轨迹」剥完没名字了，要追问而不是拿空名字去查。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("今天的轨迹")))

    assert _action_calls(client) == []
    assert "谁的轨迹" in asks_of(final)[0]["question"]


def test_rule_bare_track_asks_not_device():
    """裸「轨迹」追问是谁的轨迹，不能当成设备名去查台账。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("轨迹")))

    assert _action_calls(client) == []
    assert "谁的轨迹" in asks_of(final)[0]["question"]


def test_rule_close_track():
    """「关闭轨迹」→ scene_close_track：清轨迹并回整栋楼。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("关闭轨迹")))

    assert _action_calls(client)[0][0] == "scene_close_track"


def test_rule_close_track_not_stolen_by_reset_all():
    """「把轨迹全部关掉」含「全部关掉」，仍应是关轨迹，不能降级成清场。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("把轨迹全部关掉")))

    assert _action_calls(client)[0][0] == "scene_close_track"


def test_rule_close_track_not_stolen_by_show_track():
    """「关闭张三的轨迹」能被人员轨迹规则匹配到人名，但语义是关，不能画起来。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("关闭张三的轨迹")))

    assert _action_calls(client)[0][0] == "scene_close_track"

def test_multi_step_floor_command_asks_instead_of_dispatch():
    """UE-FAIL-002：多步/巡游类楼层指令不能被降级成单层下发。"""
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_switch_floor", "arguments": {"floor": 2, "focus": true}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("按楼层一层一层从下往上切楼")))

    assert _action_calls(client) == []
    assert llm.prompts == []
    assert "一次只能切一层" in asks_of(final)[0]["question"]


def test_capability_ask_followup_uses_current_floor():
    """能力追问后回「3楼」：只按本轮原话规划，不能再次触发多步追问。"""
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_switch_floor", "arguments": {"floor": 3, "focus": true}}')
    graph = build_scene_control_graph(client, llm=llm)
    state = _input(
        "按楼层一层一层从下往上切楼 3楼",
        current_query="3楼",
    )
    state["ask_count"] = 1
    state["last_question"] = "目前一次只能切一层。您想先切到哪一层？"

    run(graph.ainvoke(state))

    assert _action_calls(client) == [
        ("scene_switch_floor", {"floor": 3, "focus": True}, "scene-abc")
    ]


# ------------------------------------------------------------
# 用户可见文案：不输出工具名和原始参数（UE-FAIL-003）
# ------------------------------------------------------------
def test_rule_fallback_main_building_switches_floor_99():
    """「切回主楼」必须等价于整栋楼，而不是重置视角。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("切回主楼")))

    assert _action_calls(client) == [
        ("scene_switch_floor", {"floor": 99, "focus": True}, "scene-abc")
    ]
    assert "整栋楼" in answers_of(final)[0]


def test_whole_building_semantics_overrides_reset_view():
    """LLM 把「主楼」误判成 scene_reset_view 时，按整栋楼改判。"""
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_reset_view", "arguments": {}}')
    graph = build_scene_control_graph(client, llm=llm)
    state = _input("切回主楼那边", current_query="主楼")
    state["ask_count"] = 1
    state["last_question"] = "请补充楼层"

    run(graph.ainvoke(state))

    assert _action_calls(client) == [
        ("scene_switch_floor", {"floor": 99, "focus": True}, "scene-abc")
    ]


def test_answer_humanizes_tool_name_and_args():
    client = FakeSceneClient(action_result="已下发动作 scene_switch_floor（floor=3, focus=True）。")
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("切换到3楼")))

    answer = answers_of(final)[0]
    assert answer.startswith("已下发：")
    assert "切换到 3 层" in answer
    assert "scene_switch_floor" not in answer
    assert "focus" not in answer


def test_answer_humanizes_whole_building():
    client = FakeSceneClient(action_result="已下发动作 scene_switch_floor（floor=99, focus=true）。")
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("展示整栋楼")))

    answer = answers_of(final)[0]
    assert "整栋楼" in answer
    assert "scene_switch_floor" not in answer


def test_answer_humanizes_env_args():
    client = FakeSceneClient(action_result="已下发动作 scene_set_env。")
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("时间切到晚上")))

    answer = answers_of(final)[0]
    assert "环境已切换为" in answer
    assert "时间 20:00" in answer
    assert "scene_set_env" not in answer


def test_error_humanizes_tool_name():
    client = FakeSceneClient(
        action_error=RuntimeError("调用 scene_set_area_state 失败：该工具默认禁用")
    )
    llm = FakeLLM('{"tool": "scene_set_area_state", "arguments": {"tag": "A-01", "state": "撤防"}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("把A-01防区撤防")))

    errors = events_of(final, "error")
    assert errors
    assert "scene_set_area_state" not in errors[0]["content"]
    assert "变更防区状态" in errors[0]["content"]


# ------------------------------------------------------------
# 规则快通道：确定性指令不调 LLM、不读场景快照
# ------------------------------------------------------------
def test_fast_path_skips_llm():
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_reset_view", "arguments": {}}')
    graph = build_scene_control_graph(client, llm=llm)

    run(graph.ainvoke(_input("切到3楼")))

    assert llm.prompts == []                      # 没调 LLM
    assert all(c[0] != "get_scene_state" for c in client.calls)  # 没读快照
    assert _action_calls(client) == [
        ("scene_switch_floor", {"floor": 3, "focus": True}, "scene-abc")
    ]


def test_fast_path_disabled_for_compound_command():
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_switch_floor", "arguments": {"floor": 3}}')
    graph = build_scene_control_graph(client, llm=llm)

    run(graph.ainvoke(_input("切到3楼，再重置视角")))

    assert llm.prompts                       # 复合句仍交给 LLM
    assert all(c[0] != "get_scene_state" for c in client.calls)


def test_fast_path_disabled_on_followup():
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_switch_floor", "arguments": {"floor": 3}}')
    graph = build_scene_control_graph(client, llm=llm)

    data = _input("3楼")
    data["ask_count"] = 1
    data["last_question"] = "请告诉我楼层"
    run(graph.ainvoke(data))

    assert llm.prompts                       # 追问轮不能拿拼接串走规则
    assert all(c[0] != "get_scene_state" for c in client.calls)


def test_status_query_calls_get_scene_state_once():
    """只有“查状态”这一种意图才调用 get_scene_state，且只调一次。"""
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    run(graph.ainvoke(_input("现在场景在第几层")))

    state_calls = [c for c in client.calls if c[0] == "get_scene_state"]
    assert len(state_calls) == 1


def test_status_query_colloquial_floor_phrasing():
    """“当前场景在几楼”也要识别为查状态，不能落成操作追问。"""
    client = FakeSceneClient(action_result="场景页面已就绪，当前位于 3 楼，楼栋：科研办公楼。")
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("当前场景在几楼？")))

    assert [c[0] for c in client.calls].count("get_scene_state") == 1
    assert answers_of(final)[0] == "场景页面已就绪，当前位于 3 楼，楼栋：科研办公楼。"


def test_rule_fallback_missing_tag_asks():
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("看下监控")))

    assert _action_calls(client) == []
    assert "tag" in asks_of(final)[0]["question"]


def test_rule_fallback_unknown_query_asks():
    client = FakeSceneClient()
    graph = build_scene_control_graph(client, llm=None)

    final = run(graph.ainvoke(_input("帮我处理一下")))

    assert asks_of(final)  # 兜底也是追问，不能瞎选工具


def test_tool_error_reports_error_not_success():
    client = FakeSceneClient(action_error=RuntimeError("scene action timeout"))
    llm = FakeLLM('{"tool": "scene_reset_view", "arguments": {}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("重置视角")))

    assert answers_of(final) == []
    errors = events_of(final, "error")
    assert errors and "timeout" in errors[0]["content"]
    assert len(events_of(final, "done")) == 1


def test_destructive_tool_adds_state_change_warning():
    client = FakeSceneClient(action_result="已下发动作 scene_set_area_state（tag=A-01, state=撤防）。")
    llm = FakeLLM('{"tool": "scene_set_area_state", "arguments": {"tag": "A-01", "state": "撤防"}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("把A-01防区撤防")))

    answer = answers_of(final)[0]
    # 助手口吻；底线不变：不能宣称"已完成"（UE 不回执）
    assert answer.startswith("已下发：变更防区状态。"), answer
    assert "已完成" not in answer
    assert "会改变现场状态" in answer


def test_ask_count_limit_gives_up():
    client = FakeSceneClient()
    llm = FakeLLM('{"need_clarify": true, "question": "请补充点位 tag"}')
    graph = build_scene_control_graph(client, llm=llm)

    data = _input("看下监控")
    data["ask_count"] = 3
    final = run(graph.ainvoke(data))

    assert asks_of(final) == []
    assert "追问次数过多" in answers_of(final)[0]
    assert len(events_of(final, "done")) == 1


# ------------------------------------------------------------
# scene_set_env 枚举参数：sidecar 只认固定取值，不能直传“雨/雪/晴”
# ------------------------------------------------------------
def _env_args(client):
    calls = _action_calls(client)
    assert [c[0] for c in calls] == ["scene_set_env"], calls
    return calls[0][1]


def test_rule_fallback_weather_maps_to_enum_values():
    cases = (
        ("下雨", "小雨"),
        ("下雪", "小雪"),
        ("晴天", "晴天"),
        ("来场暴雨", "暴雨"),
        ("打雷下雨", "雷阵雨"),
        ("下点雨夹雪", "雨夹雪"),
        ("改成多云", "多云"),
    )
    for query, expected in cases:
        client = FakeSceneClient(action_result="已下发动作 scene_set_env。")
        graph = build_scene_control_graph(client, llm=None)

        run(graph.ainvoke(_input(query)))

        args = _env_args(client)
        assert args["env_weather"] == expected, f"{query} 实际下发: {args}"
        assert args["env_weather"] in ENV_WEATHER_ENUM


def test_rule_fallback_env_time_values():
    cases = (
        ("改成傍晚", "18:00:00"),
        ("改成晚上", "20:00:00"),
        ("改成白天", "12:00:00"),
        ("改成下午一点", "13:00:00"),
        ("时间切到早上9点", "09:00:00"),
        ("时间切到12:00:00", "12:00:00"),
        ("时间切到下午一点半", "13:30:00"),
        ("时间切到晚上7点15分", "19:15:00"),
        ("时间切到晚上十二点", "00:00:00"),
    )
    for query, expected in cases:
        client = FakeSceneClient(action_result="已下发动作 scene_set_env。")
        graph = build_scene_control_graph(client, llm=None)

        run(graph.ainvoke(_input(query)))

        assert _env_args(client)["env_time"] == expected, query


def test_llm_weather_argument_normalized_to_enum():
    """LLM 给出“雨”这类口语值，下发前要收敛成“小雨”"""
    client = FakeSceneClient(action_result="已下发动作 scene_set_env。")
    llm = FakeLLM('{"tool": "scene_set_env", "arguments": {"env_weather": "雨"}}')
    graph = build_scene_control_graph(client, llm=llm)

    run(graph.ainvoke(_input("下雨吧，谢谢")))

    assert _env_args(client)["env_weather"] == "小雨"


def test_llm_unrecognized_weather_asks_instead_of_calling():
    """枚举外的值（冰雹）不能透传，改追问"""
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_set_env", "arguments": {"env_weather": "冰雹"}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("下冰雹，谢谢")))

    assert _action_calls(client) == []
    question = asks_of(final)[0]["question"]
    assert "小雨" in question and "冰雹" not in question


def test_llm_env_time_normalized_to_clock():
    cases = (
        ("改成晚上", "晚上", "20:00:00"),
        ("改成下午一点", "下午一点", "13:00:00"),
        ("改成中午", "中午", "12:00:00"),
        ("改成12:00:00", "12:00:00", "12:00:00"),
    )
    for query, llm_time, expected in cases:
        client = FakeSceneClient(action_result="已下发动作 scene_set_env。")
        llm = FakeLLM(
            '{"tool": "scene_set_env", "arguments": {"env_time": "%s"}}' % llm_time
        )
        graph = build_scene_control_graph(client, llm=llm)

        # 加逗号让这句话成为复合句，禁用规则快通道，确保覆盖 LLM 归一化分支
        run(graph.ainvoke(_input(query + "，谢谢")))

        assert _env_args(client)["env_time"] == expected, query


def test_query_time_wins_over_llm_time():
    """用户原话是“下午一点”时，不能被 LLM 的“中午”覆盖"""
    client = FakeSceneClient(action_result="已下发动作 scene_set_env。")
    llm = FakeLLM('{"tool": "scene_set_env", "arguments": {"env_time": "12:00:00"}}')
    graph = build_scene_control_graph(client, llm=llm)

    run(graph.ainvoke(_input("改成下午一点，谢谢")))

    assert _env_args(client)["env_time"] == "13:00:00"


def test_weather_only_does_not_add_env_time():
    client = FakeSceneClient(action_result="已下发动作 scene_set_env。")
    llm = FakeLLM('{"tool": "scene_set_env", "arguments": {"env_weather": "晴天"}}')
    graph = build_scene_control_graph(client, llm=llm)

    run(graph.ainvoke(_input("改成晴天，谢谢")))

    args = _env_args(client)
    assert args == {"env_weather": "晴天"}


def test_llm_invalid_time_asks_instead_of_calling():
    client = FakeSceneClient()
    llm = FakeLLM('{"tool": "scene_set_env", "arguments": {"env_time": "25点"}}')
    graph = build_scene_control_graph(client, llm=llm)

    final = run(graph.ainvoke(_input("改个时间")))

    assert _action_calls(client) == []
    question = asks_of(final)[0]["question"]
    assert "下午一点" in question

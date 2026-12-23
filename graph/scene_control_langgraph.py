import json
import logging
import re
import traceback
from typing import Annotated, Any, Optional, TypedDict

from langgraph.graph import StateGraph, END

from agent.intent.slots import _parse_chinese_number

logger = logging.getLogger(__name__)

'''
UE 场景控制 LangGraph 管线（MCP sidecar /mcp/scene）。

链路：
    用户指令 → 规则/LLM 从 20 个工具里选一个并给参数
             → 注入 X-Session-Id 调 tools/call → 把 sidecar 返回整理成回答
    （只有用户在问“场景当前状态”时才选中 get_scene_state 工具，不做规划前预取）

设计要点（与 docs 里《UE 场景 MCP 服务说明》对齐）：
    1. X-Session-Id 由 app.py 从聊天入口透传进 state，**绝不由 LLM 生成**；
    2. sidecar 成功返回的文本里带"回复用户时不要说已完成"这类内部提示，
       发送给用户前必须清掉；
    3. dispatched ≠ 场景已改变（UE 不回执），回答只能表述为"已下发"；
    4. 缺必填参数时走 ask 事件追问，追问轮由 app.py 把上一轮原话拼进来重规划。
'''

# 工具名 -> 中文名（追问文案/日志用；未知工具回退工具名）
_TOOL_LABELS = {
    "scene_switch_floor": "切换楼层",
    "scene_reset_view": "重置视角",
    "scene_recover_view": "恢复视角",
    "scene_close_detail": "关闭详情",
    "scene_reset_all": "全部重置",
    "scene_close_track": "关闭轨迹",
    "scene_show_visitor_track": "访客轨迹",
    "scene_show_person_track": "人员轨迹",
    "scene_show_camera": "监控画面",
    "scene_show_inspection": "巡检展示",
    "scene_show_meeting_rooms": "会议室展示",
    "scene_show_dining": "食堂展示",
    "scene_show_area_overview": "防区总览",
    "scene_show_device_category": "设备类目点位",
    "scene_show_fusion": "虚实融合",
    "scene_focus_actor": "聚焦对象",
    "scene_set_actor_visible": "对象显隐",
    "scene_set_poi_visible": "POI 显隐",
    "scene_set_env": "环境效果",
    "scene_set_area_state": "防区状态",
    "scene_set_inspection_state": "巡检任务控制",
    "get_scene_state": "场景状态",
}

# 必填参数中文名（追问文案用）
_ARG_LABELS = {
    "floor": "楼层",
    "tag": "点位/对象标识",
    "category": "设备类目",
    "actorType": "对象大类",
    "type": "对象子类",
    "visible": "显示还是隐藏",
    "state": "状态",
    "build": "楼栋",
    "floorNum": "楼层",
    "env_time": "时间",
    "env_weather": "天气",
    "name": "人员姓名",
}

# 破坏性动作：即使 sidecar 已放行，回答里也要提示"改变了现场状态"
_DESTRUCTIVE_TOOLS = {"scene_set_area_state", "scene_set_inspection_state"}

# 规则可确定规划、无需 LLM 的工具白名单。
# 只收“一眼能看出工具和参数”的指令；带 tag 的（监控/融合/聚焦/防区/巡检任务）
# 仍交给 LLM，避免正则从中文里抠错对象标识。
_FAST_PATH_TOOLS = {
    "get_scene_state",
    "scene_switch_floor",
    "scene_reset_view",
    "scene_recover_view",
    "scene_close_detail",
    "scene_reset_all",
    "scene_close_track",
    "scene_set_env",
    "scene_show_visitor_track",
    "scene_show_person_track",
    "scene_show_inspection",
    "scene_show_meeting_rooms",
    "scene_show_dining",
    "scene_show_area_overview",
    "scene_show_device_category",
    "scene_set_poi_visible",
}

# 复合句（“切到3楼，再重置视角”）不走快通道，仍交给 LLM 做取舍。
_COMPOUND_COMMAND_RE = re.compile(r"然后|再|并且|同时|顺便|之后|，|,|；|;")

# 多步/流程类场景指令：工具都是单次动作，不能静默降级成其中一步。
# 与 app.py 的 _SCENE_MULTI_STEP_RE 保持同口径。
_MULTI_STEP_RE = re.compile(
    r"一层一层|一层层|逐层|逐个|依次|挨个|每一层|每层|从下往上|从上往下|循环|自动巡游"
)

# 整栋楼语义：用户说「主楼 / 科研办公楼」时，指的就是整栋楼（floor=99）。
# `主楼(?!梯)` 排除设备名「主楼梯」，避免把楼梯点位当成整栋楼。
_WHOLE_BUILDING_RE = re.compile(
    r"整栋|全楼|整座|整幢|整楼|全栋|楼栋|主楼(?!梯)|科研办公楼"
)
# 明确在说相机视角时，不要用整栋楼规则覆盖用户的视角指令。
_VIEW_ONLY_RE = re.compile(r"视角|视野|镜头|画面|相机")

# 查询场景当前状态/所在楼层的说法（规则兜底与快通道共用）。
# 覆盖“现在场景在第几层”“当前场景在几楼”“当前在几楼”“现在在哪层”等口语。
_SCENE_STATE_QUERY_RE = re.compile(
    r"第几(?:层|楼)"
    r"|哪(?:一)?(?:层|楼)"
    r"|(?:当前|现在|目前|场景|现场).{0,6}(?:楼层|几(?:层|楼))"
    r"|(?:当前|现在|目前).{0,4}哪(?:一)?(?:层|楼)"
    r"|场景状态|状态快照|在哪栋|哪(?:一)?栋"
)

# scene_set_env.env_weather 的合法枚举（运行时优先取 sidecar tools/list 里的 enum，
# 这里只是兜底，避免 LLM/规则把"雨""雪""晴"这类口语值直接传给 sidecar 被拒）
_ENV_WEATHER_VALUES = (
    "晴天", "多云", "阴天", "小雨", "中雨", "大雨", "暴雨",
    "雷阵雨", "雾", "小雪", "中雪", "大雪", "暴雪", "雨夹雪",
)

# 口语说法 → 枚举值；复合词必须排在前面，否则"雨夹雪"会被"雨"截胡
_ENV_WEATHER_ALIASES = (
    ("雨夹雪", "雨夹雪"),
    ("雷阵雨", "雷阵雨"),
    ("雷雨", "雷阵雨"),
    ("打雷", "雷阵雨"),
    ("暴雨", "暴雨"),
    ("大雨", "大雨"),
    ("中雨", "中雨"),
    ("小雨", "小雨"),
    ("阵雨", "小雨"),
    ("雨", "小雨"),
    ("暴雪", "暴雪"),
    ("大雪", "大雪"),
    ("中雪", "中雪"),
    ("小雪", "小雪"),
    ("雪", "小雪"),
    ("多云", "多云"),
    ("阴天", "阴天"),
    ("阴", "阴天"),
    ("雾", "雾"),
    ("晴天", "晴天"),
    ("放晴", "晴天"),
    ("晴", "晴天"),
)

# 场景时间：sidecar 的 env_time 是 "HH:MM:SS" 字符串（例如 12:00:00）。
# 用户口语（下午一点 / 早上9点 / 傍晚）在 Python 侧统一换算成 24 小时制，
# 不能把“中午/白天/傍晚”这类词直接下发给 sidecar。
_ENV_TIME_DEFAULTS = (
    ("凌晨", "01:00:00"),
    ("清晨", "06:00:00"),
    ("早上", "08:00:00"),
    ("上午", "09:00:00"),
    ("中午", "12:00:00"),
    ("下午", "14:00:00"),
    ("傍晚", "18:00:00"),
    ("黄昏", "18:00:00"),
    ("晚上", "20:00:00"),
    ("夜晚", "20:00:00"),
    ("夜里", "20:00:00"),
    ("夜间", "20:00:00"),
    ("天黑", "20:00:00"),
    ("深夜", "23:00:00"),
    ("白天", "12:00:00"),
)

_ENV_TIME_PERIOD_RE = re.compile(
    r"凌晨|清晨|早上|上午|中午|下午|傍晚|黄昏|晚上|夜晚|夜里|夜间|天黑|深夜|白天"
)

_CN_TIME_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

# 明确带“点/时”的时刻：9点、下午一点半、晚上7点15分
_ENV_TIME_UNIT_RE = re.compile(
    rf"(?:(凌晨|清晨|早上|上午|中午|下午|傍晚|黄昏|晚上|夜晚|夜里|夜间|天黑|深夜|白天)\s*)?"
    rf"([0-9]{{1,2}}|[零〇一二两三四五六七八九十]{{1,3}})(?!\d)\s*(?:点|时)"
    rf"(?:\s*([0-9]{{1,2}}|[零〇一二两三四五六七八九十]{{1,3}})(?!\d)(?!\s*刻)\s*分?)?"
    rf"\s*(半|一刻|三刻)?"
)

# 只给时段+数字、省略“点”的口语：下午一点、早上9
_ENV_TIME_PERIOD_BARE_RE = re.compile(
    rf"(凌晨|清晨|早上|上午|中午|下午|傍晚|黄昏|晚上|夜晚|夜里|夜间|天黑|深夜|白天)\s*"
    rf"([0-9]{{1,2}}|[零〇一二两三四五六七八九十]{{1,3}})(?!\d)"
    rf"(?!\s*(?:楼|层|F|f|个|人|台|位|次|天|月|年|元|分|秒))"
)

# 24 小时制：12:00、9:30:00
_ENV_TIME_CLOCK_RE = re.compile(
    r"(?<!\d)([01]?\d|2[0-3])\s*[:：]\s*([0-5]?\d)"
    r"(?:\s*[:：]\s*([0-5]?\d))?(?!\d)"
)


# ============================================================
# 通用工具函数
# ============================================================
def _merge_dicts(x: dict, y: dict) -> dict:
    if x is None:
        return y or {}
    if y is None:
        return x
    return {**x, **y}


def _merge_lists(x: list, y: list) -> list:
    if x is None:
        x = []
    if y is None:
        y = []
    return list(x) + list(y)


def _resp_text(resp: Any) -> str:
    """兼容 str / AIMessage.content（str 或 block 列表）"""
    content = getattr(resp, "content", resp)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in content
        )
    return str(content)


def _parse_llm_json(text: str) -> Optional[dict]:
    """从 LLM 输出里抠出第一个 JSON 对象；解析失败返回 None"""
    if not text:
        return None
    text = text.strip()
    # 去掉 ```json ... ``` 代码围栏
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start:end + 1])
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _clean_scene_text(raw: str) -> str:
    """清掉 sidecar 返回文本里给模型看的内部提示，避免直接透给用户"""
    if not raw:
        return ""
    text = str(raw)
    # 动作成功时附带的"回复用户时不要说已完成，只能说已下发"
    text = re.sub(r"回复用户时不要说[^\n。]*。(?:只能说[^\n。]*。)?", "", text)
    # 动作成功时附带的"注意：这只代表动作帧已送到场景页面，UE 不回执，
    # 不代表场景已经改变"——句子里有「动作帧」，拿它当锚，别误伤别的「注意：」
    text = re.sub(
        r"注意[:：]?[^\n]*?动作帧[^\n。]*。?(?:[^\n]*?(?:已改变|回执)[^\n。]*。?)?",
        "",
        text,
    )
    # 动作失败时附带的"这个动作没有下发成功，不要告诉用户已经执行了"
    text = re.sub(r"（这个动作没有下发成功[^）]*）", "", text)
    # 压缩多余空行
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines).strip()


# 用户可见的动作用语。不要直接把工具名/参数发给用户：
#   scene_switch_floor(floor=3, focus=true) → 已下发：切换到 3 层。
_SCENE_ACTION_TEXT = {
    "scene_reset_view": "重置视角",
    "scene_recover_view": "恢复上一个视角",
    "scene_close_detail": "关闭详情",
    "scene_reset_all": "清场并回到整栋楼",
    "scene_close_track": "关闭轨迹并回到整栋楼",
    "scene_show_visitor_track": "展示访客轨迹",
    "scene_show_person_track": "绘制人员轨迹",
    "scene_show_camera": "打开监控画面",
    "scene_show_inspection": "展示巡检路线",
    "scene_show_meeting_rooms": "展示会议室",
    "scene_show_dining": "展示食堂位置",
    "scene_show_area_overview": "展示防区总览",
    "scene_show_device_category": "展示设备点位",
    "scene_show_fusion": "展示虚实融合",
    "scene_focus_actor": "聚焦到目标",
    "scene_set_actor_visible": "更新对象显隐",
    "scene_set_poi_visible": "更新点位显隐",
    "scene_set_area_state": "变更防区状态",
    "scene_set_inspection_state": "变更巡检任务状态",
}


def _floor_text(value) -> str:
    """楼层参数 → 用户话术（-1=B1，11/99=整栋）。"""
    try:
        floor = int(value)
    except (TypeError, ValueError):
        return "目标楼层"
    if floor in (11, 99):
        return "整栋楼"
    if floor == -1:
        return "B1（地下一层）"
    if floor < 0:
        return f"B{abs(floor)}"
    return f"{floor} 层"


def _env_text(arguments: dict) -> str:
    """scene_set_env 参数 → “时间 18:00，天气 小雨”。"""
    parts = []
    env_time = arguments.get("env_time")
    if env_time:
        text = str(env_time)
        # 18:00:00 → 18:00，少一秒的噪音
        if re.fullmatch(r"\d{1,2}:\d{2}:00", text):
            text = text[:5]
        parts.append(f"时间 {text}")
    env_weather = arguments.get("env_weather")
    if env_weather:
        parts.append(f"天气 {env_weather}")
    return "，".join(parts)


def _humanize_tool_names(text: str) -> str:
    """错误文案里的英文工具名换成中文，避免内部字段直出。

    优先用 `_SCENE_ACTION_TEXT` 的动作用语（“变更防区状态”），
    没有再回退到 `_TOOL_LABELS` 的名词短语（“防区状态”）。
    """
    names = set(_TOOL_LABELS) | set(_SCENE_ACTION_TEXT)
    for name in sorted(names, key=len, reverse=True):
        label = _SCENE_ACTION_TEXT.get(name) or _TOOL_LABELS.get(name) or "场景操作"
        text = text.replace(name, label)
    return text


def _format_scene_answer(tool_name: str, arguments: dict, raw_text: str = "") -> str:
    """把工具调用结果整理成用户能看懂的一句话。

    - 成功动作统一以“已下发：”开头（前端/用户只需要知道做了什么）；
    - 不输出工具名、`focus` 等原始参数；
    - `get_scene_state` 是查询类，原文就是答案，保留 sidecar 文本。
    """
    if tool_name == "get_scene_state":
        return _clean_scene_text(raw_text) or "场景状态暂时取不到，请稍后再试。"

    args = arguments if isinstance(arguments, dict) else {}
    if tool_name == "scene_switch_floor":
        floor_value = args.get("floor")
        if floor_value in (None, ""):
            detail = "切换楼层"
        else:
            floor_text = _floor_text(floor_value)
            # “切换到整栋楼”比“切换到 整栋楼”自然
            detail = f"切换到{floor_text}" \
                if floor_text == "整栋楼" else f"切换到 {floor_text}"
    elif tool_name == "scene_set_env":
        env = _env_text(args)
        detail = f"环境已切换为 {env}" if env else "环境已切换"
    else:
        detail = _SCENE_ACTION_TEXT.get(tool_name) \
            or _TOOL_LABELS.get(tool_name) \
            or "场景操作"
    return f"已下发：{detail}。"


def _format_catalog(tools: list) -> tuple:
    """把 MCP tools/list 结果整理成提示词里的工具清单；返回 (catalog_text, tool_map)"""
    tool_map = {}
    lines = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not name:
            continue
        tool_map[name] = tool
        desc = (tool.get("description") or "").strip().replace("\n", " ")
        schema = tool.get("inputSchema") or {}
        if not isinstance(schema, dict):
            schema = {}
        props = schema.get("properties") or {}
        if not isinstance(props, dict):
            props = {}
        required = set(schema.get("required") or [])
        params = []
        for pname, pschema in props.items():
            ptype = pschema.get("type", "string") if isinstance(pschema, dict) else "string"
            req = "必填" if pname in required else "可选"
            pdesc = (pschema.get("description") or "").strip().replace("\n", " ") \
                if isinstance(pschema, dict) else ""
            enum = pschema.get("enum") if isinstance(pschema, dict) else None
            extra = f" 取值:{'/'.join(map(str, enum))}" if enum else ""
            params.append(f"{pname}({ptype},{req}){(' ' + pdesc) if pdesc else ''}{extra}")
        param_text = "；".join(params) if params else "无参数"
        lines.append(f"- {name}: {desc}\n  参数: {param_text}")
    return "\n".join(lines), tool_map


def _required_args(tool: dict) -> list:
    schema = tool.get("inputSchema") or {}
    if not isinstance(schema, dict):
        return []
    return [k for k in (schema.get("required") or []) if k]


def _coerce_args(tool: dict, arguments: dict) -> dict:
    """按 schema 做轻量类型转换（floor/floorNum→int，visible/focus→bool）"""
    schema = tool.get("inputSchema") or {}
    if not isinstance(schema, dict):
        schema = {}
    props = schema.get("properties") or {}
    if not isinstance(props, dict):
        props = {}
    out = {}
    for key, value in (arguments or {}).items():
        if value is None:
            continue
        pschema = props.get(key) or {}
        ptype = pschema.get("type")
        if ptype == "integer":
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                # 兼容 LLM 给 "3楼"/"B1" 这类字符串
                text = str(value).strip()
                if text.upper().startswith("B"):
                    out[key] = -1
                else:
                    m = re.search(r"\d+", text)
                    out[key] = int(m.group(0)) if m else value
        elif ptype == "boolean":
            if isinstance(value, str):
                out[key] = value.strip().lower() in ("true", "1", "是", "显示", "打开")
            else:
                out[key] = bool(value)
        else:
            out[key] = value
    return out


def _allowed_enum(tool: dict, field: str) -> tuple:
    """取 schema 里某字段的 enum；sidecar 没声明时返回空元组"""
    schema = tool.get("inputSchema") or {}
    props = schema.get("properties") if isinstance(schema, dict) else None
    pschema = props.get(field) if isinstance(props, dict) else None
    enum = pschema.get("enum") if isinstance(pschema, dict) else None
    return tuple(str(v) for v in enum) if isinstance(enum, list) else ()


def _match_env_weather(text: str, allowed: Optional[tuple] = None) -> Optional[str]:
    """把话术/模型参数收敛到 env_weather 枚举；无法判断时返回 None"""
    q = str(text or "").strip()
    if not q:
        return None
    allowed = tuple(allowed or _ENV_WEATHER_VALUES)
    # 1) 本身就是枚举值
    if q in allowed:
        return q
    # 2) 话术里直接出现枚举词（雨夹雪/雷阵雨 等复合词优先）
    for value in allowed:
        if value in q:
            return value
    # 3) 口语回落：下雨→小雨、下雪→小雪、放晴→晴天
    for keyword, value in _ENV_WEATHER_ALIASES:
        if keyword in q and value in allowed:
            return value
    return None


def _parse_cn_time_number(raw: str) -> Optional[int]:
    """解析 0~99 的中文/阿拉伯数字；失败返回 None（不能用默认值兜底）"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    text = text.replace("两", "二").replace("〇", "零")
    if text in _CN_TIME_DIGITS:
        return _CN_TIME_DIGITS[text]
    if "十" in text:
        left, _, right = text.partition("十")
        if left and left not in _CN_TIME_DIGITS:
            return None
        if right and right not in _CN_TIME_DIGITS:
            return None
        tens = _CN_TIME_DIGITS[left] if left else 1
        ones = _CN_TIME_DIGITS[right] if right else 0
        return tens * 10 + ones
    if all(ch in _CN_TIME_DIGITS for ch in text):
        return int("".join(str(_CN_TIME_DIGITS[ch]) for ch in text))
    return None


def _apply_period(hour: int, period: Optional[str]) -> Optional[int]:
    """把“下午/晚上”等时段套到小时上；返回 None 表示不是合法小时"""
    if period in ("下午", "傍晚", "黄昏"):
        if 1 <= hour < 12:
            hour += 12
    elif period == "晚上":
        # “晚上1点”是凌晨 01:00，“晚上5点/7点”才是 17:00/19:00
        if 5 <= hour < 12:
            hour += 12
        elif hour == 12:
            hour = 0
    elif period in ("夜晚", "夜里", "夜间", "天黑"):
        # “夜里1点/5点”仍按凌晨算，不能加 12
        if 6 <= hour < 12:
            hour += 12
        elif hour == 12:
            hour = 0
    elif period == "中午":
        if 1 <= hour <= 3:
            hour += 12
    elif period in ("凌晨", "深夜"):
        if hour == 12:
            hour = 0
    return hour if 0 <= hour <= 23 else None


def _format_clock(hour: int, minute: int = 0, second: int = 0) -> Optional[str]:
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def _parse_scene_time(text: str) -> Optional[str]:
    """把用户时间口语换算成 sidecar 需要的 HH:MM:SS；解析不到返回 None。

    支持：
      12:00 / 12:00:00 / 下午1:30
      下午一点 / 早上9点 / 晚上7点15分 / 下午一点半 / 下午三点一刻
      改成傍晚（只说时段 → 该时段默认时刻）
    """
    q = str(text or "").strip()
    if not q:
        return None
    q = q.translate(str.maketrans("０１２３４５６７８９：", "0123456789:"))

    period_match = _ENV_TIME_PERIOD_RE.search(q)
    period = period_match.group(0) if period_match else None

    m = _ENV_TIME_CLOCK_RE.search(q)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2))
        second = int(m.group(3) or 0)
        hour = _apply_period(hour, period)
        if hour is None:
            return None
        return _format_clock(hour, minute, second)

    m = _ENV_TIME_UNIT_RE.search(q)
    if m:
        period, hour_raw, minute_raw, suffix = m.groups()
        hour = _parse_cn_time_number(hour_raw)
        if hour is None:
            return None
        minute = _parse_cn_time_number(minute_raw) if minute_raw else 0
        if minute is None:
            return None
        if not minute_raw:
            minute = {"半": 30, "一刻": 15, "三刻": 45}.get(suffix, 0)
        hour = _apply_period(hour, period)
        if hour is None:
            return None
        return _format_clock(hour, minute, 0)

    m = _ENV_TIME_PERIOD_BARE_RE.search(q)
    if m:
        period, hour_raw = m.groups()
        hour = _parse_cn_time_number(hour_raw)
        if hour is None:
            return None
        hour = _apply_period(hour, period)
        if hour is None:
            return None
        return _format_clock(hour, 0, 0)

    if period:
        return dict(_ENV_TIME_DEFAULTS).get(period)
    return None


def _normalize_env_args(tool: dict, arguments: dict, query: str = "") -> dict:
    """scene_set_env 参数归一化：时间统一 HH:MM:SS，天气收敛到枚举。"""
    arguments = dict(arguments or {})
    allowed_weather = _allowed_enum(tool, "env_weather") or _ENV_WEATHER_VALUES
    if arguments.get("env_weather") not in (None, ""):
        normalized = _match_env_weather(arguments["env_weather"], allowed_weather)
        if normalized:
            arguments["env_weather"] = normalized
        else:
            logger.warning(
                f"env_weather 不在枚举内，已丢弃: {arguments.get('env_weather')!r}，"
                f"可选: {allowed_weather}"
            )
            arguments.pop("env_weather", None)

    # 用户原话里的时间优先于 LLM 给的 env_time，避免模型把“下午一点”写成“中午”。
    raw_time = arguments.get("env_time")
    normalized_time = _parse_scene_time(query)
    if not normalized_time and raw_time not in (None, ""):
        normalized_time = _parse_scene_time(str(raw_time))
    if normalized_time:
        arguments["env_time"] = normalized_time
    elif raw_time not in (None, ""):
        logger.warning(f"env_time 无法解析为 HH:MM:SS，已丢弃: {raw_time!r}")
        arguments.pop("env_time", None)
    return arguments


def _missing_required_args(tool_name: str, tool: dict, arguments: dict) -> list:
    """检查 schema 必填参数；scene_set_poi_visible 隐藏全部时忽略其余参数"""
    if tool_name == "scene_set_poi_visible" and arguments.get("visible") is False:
        return []
    return [k for k in _required_args(tool) if arguments.get(k) in (None, "")]


# 「X现在在哪 / X去哪了」里的 X 不一定是人名：地点/设施名留给后面的展示规则或 LLM。
_NOT_PERSON_NAMES = frozenset({
    "食堂", "餐厅", "会议室", "厕所", "卫生间", "大门", "停车场", "监控", "摄像头",
    "电梯", "楼梯", "前台", "园区", "防区", "巡检", "设备", "机房", "楼栋", "消防",
    "烟感", "门禁", "水表", "电表", "空调", "灯光", "照明", "保安", "广场", "停车位",
    "仓库", "现场", "这个", "那个", "人员", "访客", "谁",
    "现在", "目前", "当前", "此刻", "刚才",
})

# ============================================================
# 规则兜底（LLM 不可用/返回异常时使用）
# ============================================================
def _extract_floor(query: str) -> Optional[int]:
    q = query
    # 「楼栋」「整楼」「主楼」「科研办公楼」= 整栋楼（sidecar 约定 floor=99）。
    # 漏掉这几个词，「恢复楼栋」「切回主楼」就抽不到楼层，快通道出不了计划，
    # 最后落到 LLM 猜工具（曾把「切回主楼」猜成 scene_reset_view）。
    if _WHOLE_BUILDING_RE.search(q):
        return 99
    if re.search(r"(?:B|负)\s*1|地下\s*(?:一|1)\s*层|地下一层", q, re.I):
        return -1
    m = re.search(r"(?:第)?([0-9]+|[一二两三四五六七八九十]+)\s*(?:楼|层|F|f)", q)
    if not m:
        return None
    raw = m.group(1)
    try:
        return int(raw)
    except ValueError:
        return _parse_chinese_number(raw)


def _extract_tag(query: str) -> Optional[str]:
    """从话术里粗略抠对象标识：优先英文设备编码，其次「防区/编号/tag」后的词"""
    m = re.search(r"[A-Za-z][A-Za-z0-9_\-]{2,}", query)
    if m:
        return m.group(0)
    m = re.search(r"(?:tag|标识|编号)[:：]?\s*([^\s，,。；;]+)", query, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(防区[^\s，,。；;]{0,20})", query)
    if m:
        return m.group(1)
    return None


def _rule_based_plan(query: str, tool_map: dict) -> Optional[dict]:
    """LLM 不可用时的规则兜底；返回 None 表示没匹配上"""
    q = str(query or "")
    floor = _extract_floor(q)

    def _args(**kwargs):
        args = {k: v for k, v in kwargs.items() if v is not None}
        if floor is not None and "floor" not in args and "floorNum" not in args:
            args["floor"] = floor
        return args

    if _SCENE_STATE_QUERY_RE.search(q):
        return {"tool": "get_scene_state", "arguments": {}}
    if re.search(r"重置视角|复位|默认视角|初始视角|回到默认全景", q):
        return {"tool": "scene_reset_view", "arguments": {}}
    if re.search(r"恢复视角|退回|返回上一|上一个视角", q):
        return {"tool": "scene_recover_view", "arguments": {}}
    if re.search(r"关闭弹窗|关掉弹窗|退出详情|关闭详情", q):
        return {"tool": "scene_close_detail", "arguments": {}}
    # 关闭轨迹要排在「清场」和「人员轨迹」之前：
    #   「把轨迹全部关掉」含「全部关掉」，先判清场就成了 scene_reset_all；
    #   「关闭张三的轨迹」还能匹配到人名 + 轨迹，先画后关就前后颠倒了。
    # 顺序也决定语义：用户先看到轨迹、再说关掉，要的是清轨迹不是重画。
    if re.search(
        r"(?:关闭|关掉|关了|清掉|清除|清空|收起|隐藏|不看|退出|删掉|删除)"
        r".{0,6}?(?:轨迹|路线|路径)"
        r"|(?:轨迹|路线|路径).{0,6}?(?:关闭|关掉|清掉|清除|收起|隐藏|不看|退出|删掉|删除)",
        q,
    ):
        return {"tool": "scene_close_track", "arguments": {}}
    if re.search(r"清场|全部关掉|都关掉|回到初始状态", q):
        return {"tool": "scene_reset_all", "arguments": {}}

    # 巡检任务控制（先于"看巡检"，否则「开始巡检」会被当成展示）
    if re.search(r"(开始|暂停|结束|停止|恢复).{0,2}巡检", q):
        tag = _extract_tag(q)
        if not tag:
            return {"need_clarify": True,
                    "question": "请告诉我巡检任务的标识（tag），例如“开始巡检 A-01”。"}
        state = "开始"
        if "暂停" in q:
            state = "暂停"
        elif "结束" in q or "停止" in q:
            state = "结束"
        return {"tool": "scene_set_inspection_state",
                "arguments": {"tag": tag, "state": state}}

    # 防区状态（破坏性）
    if re.search(r"(布防|撤防|设防)", q):
        tag = _extract_tag(q)
        if not tag:
            return {"need_clarify": True,
                    "question": "请告诉我防区标识（tag），例如“把 A-01 防区撤防”。"}
        args = {"tag": tag, "state": "撤防" if "撤防" in q else "布防"}
        return {"tool": "scene_set_area_state", "arguments": args}

    if re.search(r"虚实融合|融合", q):
        tag = _extract_tag(q)
        if not tag:
            return {"need_clarify": True,
                    "question": "请告诉我融合目标的 tag，例如“把 CY-HIK-JK-001 融合到场景里”。"}
        return {"tool": "scene_show_fusion", "arguments": {"tag": tag}}

    if re.search(r"(隐藏|关掉|关闭|清掉).{0,5}(点位|标记|POI)", q, re.I):
        return {"tool": "scene_set_poi_visible",
                "arguments": {"visible": False, "type": "", "build": "", "floorNum": floor or 1}}

    if re.search(r"(显示|打开).{0,8}(点位|摄像头|烟感|门禁)", q):
        category = "JIANKONG"
        if "烟感" in q:
            category = "YANGAN"
        elif "门禁" in q:
            category = "MENJIN"
        return {"tool": "scene_show_device_category",
                "arguments": _args(category=category)}

    # 人员轨迹：参数只有人名，规则能抠出来就直发；抠不到就追问，
    # 不能退化成 scene_show_visitor_track（那是访客统计，不是某个人的路径）。
    # 带动词：「画一下张三的轨迹」「看张三的轨迹」
    _track_time = (
        r"(?:(?:今天|今日|昨天|昨日|前天|当天|上午|下午|中午|早上|晚上|最近|刚才)\s*)?"
    )
    person_track = re.search(
        r"(?:查询|查看|看看|看一下|看下|看|画|绘制|回放|展示|显示|打开|调出|"
        r"问问|问一下|查一下|查下|查)"
        r"\s*(?:一下|下)?\s*([\u4e00-\u9fa5]{2,4}?)\s*"
        r"(?:的)?\s*" + _track_time + r"(?:的)?\s*"
        r"(?:人员|位置|行动|行走|活动|历史)?轨迹",
        q,
    )
    # 不带动词：「张三的轨迹」「张三今日轨迹」「张三今天的位置轨迹」。
    if not person_track:
        person_track = re.search(
            r"([\u4e00-\u9fa5]{2,4}?)\s*(?:的)?\s*" + _track_time + r"(?:的)?\s*"
            r"(?:人员|位置|行动|行走|活动|历史)?轨迹",
            q,
        )
    # 「张三现在在哪」「张三去哪了」也按人员轨迹画；食堂/会议室这类地点名
    # 不算人名，留给后面的展示规则。
    if not person_track:
        _loc = re.search(
            r"([\u4e00-\u9fa5]{2,4}?)\s*(?:现在|目前|此刻|刚才|刚刚)?\s*"
            r"(?:在(?:哪儿|哪里|哪)|去哪(?:儿|里)?了?)(?:呢|吗|啊)?\s*[?？。.!！]*$",
            q,
        )
        if _loc and _loc.group(1).strip() not in _NOT_PERSON_NAMES:
            person_track = _loc
    if person_track and "访客" not in q:
        name = person_track.group(1).strip()
        # 「展示张三今天的轨迹」会把「张三今天」整段抠出来。时间词不是人名的
        # 一部分，不剥掉后端就按「张三今天」查 —— 匹配不上，会随机返回别人的轨迹。
        name = re.sub(
            r"(今天|今日|昨天|昨日|前天|当天|上午|下午|中午|早上|晚上|夜里|凌晨|"
            r"本周|这周|上周|最近|近几天|刚才).*$",
            "",
            name,
        ).strip()
        if not name or name in {"人员", "访客", "这个", "那个", "他", "她", "谁"}:
            return {"need_clarify": True,
                    "question": "请告诉我是谁的轨迹，例如“画一下张三的轨迹”。"}
        # sidecar 没提供这个工具时不下发（否则 call_tool 报 unknown tool）
        if "scene_show_person_track" in tool_map:
            return {"tool": "scene_show_person_track", "arguments": {"name": name}}
        return None
    # 抠不出人名的「轨迹」也要追问，不能落到后面的设备规则上
    # （「轨迹」曾被当成设备名去查台账，回的是「要看哪台设备」）。
    if re.search(r"轨迹|行踪", q) and "访客" not in q:
        return {"need_clarify": True,
                "question": "请告诉我是谁的轨迹，例如“画一下张三的轨迹”。"}
    if "访客" in q:
        return {"tool": "scene_show_visitor_track", "arguments": _args()}
    if re.search(r"监控|摄像头", q):
        tag = _extract_tag(q)
        if not tag:
            return {"need_clarify": True,
                    "question": "请告诉我摄像头点位的 tag，例如“看 CY-HIK-JK-001 的监控”。"}
        return {"tool": "scene_show_camera", "arguments": _args(tag=tag)}
    if "巡检" in q:
        return {"tool": "scene_show_inspection", "arguments": _args()}
    if "会议室" in q:
        return {"tool": "scene_show_meeting_rooms", "arguments": _args()}
    if "食堂" in q:
        return {"tool": "scene_show_dining", "arguments": _args()}
    if "防区" in q:
        return {"tool": "scene_show_area_overview", "arguments": _args()}
    if re.search(r"聚焦|对准|拉近|放大到", q):
        tag = _extract_tag(q)
        if not tag:
            return {"need_clarify": True,
                    "question": "请告诉我聚焦对象的标识（tag）。"}
        return {"tool": "scene_focus_actor",
                "arguments": {"actorType": "POI", "type": "JIANKONG", "tag": tag}}
    # 环境：时间口语先换算成 HH:MM:SS，天气收敛到 sidecar 枚举
    env_time = _parse_scene_time(q)
    env_weather = _match_env_weather(q)
    if env_time or env_weather or re.search(r"环境|天气", q):
        args = {k: v for k, v in (("env_time", env_time), ("env_weather", env_weather)) if v}
        if not args:
            return {"need_clarify": True,
                    "question": "请告诉我想要的环境效果，时间可以说“下午一点”，"
                                "天气可以说“晴天/下雨”。"}
        return {"tool": "scene_set_env", "arguments": args}

    if floor is not None:
        return {"tool": "scene_switch_floor",
                "arguments": {"floor": floor, "focus": True}}

    return None


# ============================================================
# LangGraph 状态定义
# ============================================================
class SceneControlGraphState(TypedDict):
    slots: Annotated[dict, _merge_dicts]
    missing_params: list
    ask_count: int
    unrelated_count: int
    last_question: str
    original_query: str
    answer: Optional[str]
    error: Optional[str]
    done: bool
    events: Annotated[list, _merge_lists]
    # 场景页面会话 id（前端 WS hello 声明），逐请求注入 X-Session-Id
    scene_session_id: Optional[str]
    # 本轮用户原话。`original_query` 在追问轮可能是“上一轮原话 + 本轮补充”的
    # 拼接串；能力判定/参数接地必须看本轮原话，不能被旧参数带走。
    current_query: Optional[str]
    # LLM/规则产出的执行计划 {"tool":..., "arguments":...} 或 {"need_clarify":...}
    plan: Optional[dict]
    # 工具原始返回（调试用）
    tool_result: Optional[str]


# ============================================================
# 图构建
# ============================================================
def build_scene_control_graph(client: Any, llm: Any = None) -> StateGraph:
    """
    构建 UE 场景控制图。

    :param client: SceneMcpClient（需实现 list_tools / call_tool / get_scene_state）
    :param llm: ChatOpenAI 兼容模型；为 None 时走规则兜底
    """
    # tools/list 结果缓存（sidecar 启动后工具集稳定）
    catalog_cache = {"tools": None, "text": "", "map": {}}

    async def _load_catalog() -> tuple:
        if catalog_cache["tools"] is None:
            tools = await client.list_tools()
            text, tool_map = _format_catalog(tools)
            catalog_cache.update({"tools": tools, "text": text, "map": tool_map})
        return catalog_cache["text"], catalog_cache["map"]

    def init_state(state: SceneControlGraphState) -> dict:
        slots = state.get("slots") or {}
        original_query = state.get("original_query") or ""
        return {
            "slots": slots,
            "ask_count": state.get("ask_count") or 0,
            "unrelated_count": state.get("unrelated_count") or 0,
            "last_question": state.get("last_question") or "",
            "original_query": original_query,
            "current_query": state.get("current_query") or original_query,
            "done": bool(state.get("done")),
        }

    def _fast_plan(query: str, tool_map: dict) -> Optional[dict]:
        """确定性指令直接用规则出计划；返回 None 表示仍需 LLM。"""
        if not query or _COMPOUND_COMMAND_RE.search(query):
            return None
        plan = _rule_based_plan(query, tool_map)
        if not plan or plan.get("need_clarify"):
            return None
        if plan.get("tool") not in _FAST_PATH_TOOLS:
            return None
        # “打开三楼的摄像头”规则会落到设备类目，但用户可能指某一路监控；
        # 这种歧义交给 LLM，避免快通道选错工具。
        if plan.get("tool") == "scene_show_device_category" \
                and re.search(r"监控|摄像头", query):
            return None
        return plan

    async def plan_action(state: SceneControlGraphState) -> dict:
        query = state.get("original_query") or ""
        current_query = state.get("current_query") or query

        # 多步/流程诉求：工具都是单次动作，不做静默降级。
        # 必须先于快通道和 LLM，否则「按楼层一层一层从下往上切楼」会被
        # _extract_floor 从“一层一层”里抠出一层，或让 LLM 从旧上下文里抓一层。
        if _MULTI_STEP_RE.search(current_query):
            if re.search(r"切|换|巡", current_query) and re.search(r"楼|层", current_query):
                question = "目前一次只能切一层。您想先切到哪一层？"
            else:
                question = "目前一次只能执行一个场景动作，请先告诉我要做哪一个。"
            return {"plan": {"need_clarify": True, "question": question}}

        # 能力追问的下一轮：用户只回「3楼」这种值，不要再用上一轮的
        # 多步原话（“一层一层…”）去规划，否则会再次触发同一条能力追问。
        last_question = state.get("last_question") or ""
        if state.get("ask_count") and "一次只能" in last_question:
            query = current_query

        # 设备名称已在 app.py 侧解析成点位 tag（scene_show_camera 要的是设备编号）。
        # 直接拼进规划用的 query：LLM 提示和 `_extract_tag` 都能取到，
        # 不用改各自的取值逻辑（`_extract_tag` 认「编号:xxx」这种写法）。
        device_tag = (state.get("slots") or {}).get("device_tag")
        if device_tag and device_tag not in query:
            query = f"{query} 编号:{device_tag}"

        try:
            catalog_text, tool_map = await _load_catalog()
        except Exception as e:
            tb = traceback.format_exc()
            logger.error(f"加载场景 MCP 工具失败: {e}\n{tb}")
            return {
                "error": str(e),
                "done": True,
                "events": [{
                    "event": "custom",
                    "data": {"type": "error",
                             "content": "场景服务暂时不可用，请确认 sidecar 已启动后重试。"},
                }],
            }

        plan = None
        # 快通道：确定性指令直接用规则出计划，不调 LLM。
        # 追问轮 query 是“上一轮原话 + 本轮补充”，规则容易误判，禁用快通道。
        if not (state.get("ask_count") or state.get("last_question")):
            fast_plan = _fast_plan(query, tool_map)
            if fast_plan:
                logger.info(f"[SCENE FAST PATH] query={query}, tool={fast_plan.get('tool')}")
                plan = fast_plan
        if plan is not None:
            logger.info(f"[SCENE FAST PATH] 跳过 LLM 规划: tool={plan.get('tool')}")
        if plan is None and llm is not None and catalog_text:
            prompt = (
                "你是智慧园区 3D 场景控制助手。根据用户指令，从下面的工具清单里"
                "选择最合适的一个工具，并给出调用参数。\n\n"
                f"用户指令：{query}\n\n"
                f"可用工具：\n{catalog_text}\n\n"
                "规则：\n"
                "1. 只能从工具清单里选，工具名必须逐字一致；\n"
                "2. 参数严格按 schema 的类型、必填要求和枚举取值；楼层语义：-1=B1，"
                "1~N=具体楼层，11/99=整栋楼（用户说“楼栋/整楼/全楼/主楼/科研办公楼”"
                "都填 99；「回到整栋楼/切回主楼」选 scene_switch_floor，不要选 "
                "scene_reset_view，后者只复位相机、不退出楼层隔离）；"
                "带“取值:”的字段必须原样使用其中的值，"
                "例如 env_weather 只能填“晴天/小雨/小雪”等枚举值，不能填“雨”“雪”“晴”；"
                "env_time 必须是 24 小时制 HH:MM:SS，例如“下午一点”填“13:00:00”，"
                "不能填“中午/白天/傍晚”这类口语词；\n"
                "3. 不要编造 tag、设备编码；用户没给时返回 need_clarify 追问，"
                "不要从“这层/这个设备”等指代里猜；\n"
                "4. 需要连续执行多个动作时，只选用户本次最主要的一个；\n"
                "5. 只输出 JSON，不要解释、不要代码围栏。\n\n"
                "输出格式（二选一）：\n"
                '{"tool": "scene_switch_floor", "arguments": {"floor": 3, "focus": true}}\n'
                '{"need_clarify": true, "question": "请告诉我摄像头点位的 tag"}'
            )
            try:
                resp = await llm.ainvoke(prompt)
                plan = _parse_llm_json(_resp_text(resp))
                if plan is None:
                    logger.warning(f"场景规划 LLM 返回无法解析，降级规则: {_resp_text(resp)[:200]}")
            except Exception as e:
                logger.warning(f"场景规划 LLM 调用失败，降级规则: {e}")

        if not plan:
            plan = _rule_based_plan(query, tool_map)

        if not plan:
            return {
                "plan": {"need_clarify": True,
                         "question": "我没理解要执行哪个场景操作，可以说得具体些吗？"
                                     "例如“切到 3 楼”“看 A 栋的监控”“重置视角”。"},
            }

        if plan.get("need_clarify"):
            return {"plan": plan}

        tool_name = plan.get("tool")
        # 整栋楼语义被 LLM 误判成“重置视角”：改判为切回整栋楼。
        # 明确在说相机视角时让位（「恢复视角」仍是 scene_recover_view）。
        if tool_name == "scene_reset_view" \
                and _WHOLE_BUILDING_RE.search(current_query) \
                and not _VIEW_ONLY_RE.search(current_query):
            logger.info(
                f"[SCENE] 「{current_query}」是整栋楼语义，"
                f"scene_reset_view 改判 scene_switch_floor(99)"
            )
            plan = {
                "tool": "scene_switch_floor",
                "arguments": {"floor": 99, "focus": True},
            }
            tool_name = "scene_switch_floor"
        tool = tool_map.get(tool_name)
        if not tool:
            return {
                "plan": {"need_clarify": True,
                         "question": f"没有找到“{tool_name}”这个场景操作，请换个说法。"},
            }

        raw_arguments = plan.get("arguments") or {}
        arguments = _coerce_args(tool, raw_arguments)
        if tool_name == "scene_set_env":
            # 模型/规则可能给“雨”“晴”“中午”“下午一点”这类口语值，
            # 天气收敛到枚举、时间统一换算成 HH:MM:SS 再下发
            arguments = _normalize_env_args(tool, arguments, query)
            if not arguments:
                had_time = bool(raw_arguments.get("env_time")) or bool(
                    _ENV_TIME_PERIOD_RE.search(query)
                    or re.search(r"[0-9]+\s*(?:点|时)", query)
                )
                if had_time:
                    question = "时间没识别出来，请说具体时刻，例如“下午一点”或“13:00”。"
                else:
                    allowed = _allowed_enum(tool, "env_weather") or _ENV_WEATHER_VALUES
                    question = ("想要什么环境效果？时间可以说“下午一点”，天气可选："
                                + " / ".join(allowed))
                return {"plan": {"need_clarify": True, "question": question}}
        missing = _missing_required_args(tool_name, tool, arguments)
        if missing:
            labels = "、".join(_ARG_LABELS.get(k, k) for k in missing)
            return {
                "plan": {"need_clarify": True,
                         "question": f"执行“{_TOOL_LABELS.get(tool_name, tool_name)}”"
                                     f"还缺少：{labels}。请补充一下。"},
            }

        return {"plan": {"tool": tool_name, "arguments": arguments}}

    def route_plan(state: SceneControlGraphState) -> str:
        if state.get("error"):
            return "finalize"
        plan = state.get("plan") or {}
        if plan.get("need_clarify"):
            if (state.get("ask_count") or 0) >= 3:
                return "give_up"
            return "ask_param"
        return "call_tool"

    def ask_param(state: SceneControlGraphState) -> dict:
        plan = state.get("plan") or {}
        question = plan.get("question") or "请补充一下场景操作需要的信息。"
        ask_count = (state.get("ask_count") or 0) + 1
        return {
            "last_question": question,
            "ask_count": ask_count,
            "done": False,
            "events": [{
                "event": "custom",
                "data": {"type": "ask", "question": question, "ask_count": ask_count},
            }],
        }

    def give_up(state: SceneControlGraphState) -> dict:
        return {
            "done": True,
            "events": [
                {"event": "custom",
                 "data": {"type": "answer",
                          "content": "追问次数过多，我先不继续了。请问您还有其他问题吗？"}},
                {"event": "custom", "data": {"type": "done"}},
            ],
        }

    async def call_tool(state: SceneControlGraphState) -> dict:
        plan = state.get("plan") or {}
        tool_name = plan.get("tool")
        arguments = plan.get("arguments") or {}
        sid = state.get("scene_session_id")

        logger.info(f"[scene] 下发 tool={tool_name} args={arguments} x_session_id={sid}")
        try:
            raw_text = await client.call_tool(tool_name, arguments, sid)
            logger.info(f"[scene] UE 原始返回 tool={tool_name} -> {raw_text}")

            # 用户看到的是助手口吻的一句话；UE 原始指令（工具名 + 参数）
            # 由上面的日志留存，不进回答。
            answer_text = _format_scene_answer(tool_name, arguments, raw_text)
            if not answer_text:
                # 协议层成功但没有文本：不能替服务端宣称“已下发”
                label = _TOOL_LABELS.get(tool_name) or "场景操作"
                answer_text = f"已提交：{label}，场景服务未返回明细，请以页面实际显示为准。"

            # 破坏性动作额外提示（sidecar 放行时也提醒用户留意现场状态）
            if tool_name in _DESTRUCTIVE_TOOLS:
                answer_text += "\n该动作会改变现场状态，请以页面实际显示为准。"

            return {
                "tool_result": raw_text,
                "answer": answer_text,
                "events": [{
                    "event": "custom",
                    "data": {"type": "answer", "content": answer_text},
                }],
            }
        except Exception as e:
            tb = traceback.format_exc()
            logger.error(f"调用场景工具失败: {e}\n{tb}")
            # sidecar 的失败文案里带"不要告诉用户已经执行了"这类内部提示，
            # 透传前清掉；同时把英文工具名换成人话，避免内部字段直出。
            detail = _clean_scene_text(_humanize_tool_names(str(e))) or "场景服务返回异常"
            return {
                "error": str(e),
                "done": True,
                "events": [{
                    "event": "custom",
                    "data": {"type": "error",
                             "content": f"场景指令下发失败：{detail}"},
                }],
            }

    def finalize(state: SceneControlGraphState) -> dict:
        return {
            "done": True,
            "events": [{"event": "custom", "data": {"type": "done"}}],
        }

    workflow = StateGraph(SceneControlGraphState)
    workflow.add_node("init", init_state)
    workflow.add_node("plan_action", plan_action)
    workflow.add_node("ask_param", ask_param)
    workflow.add_node("give_up", give_up)
    workflow.add_node("call_tool", call_tool)
    workflow.add_node("finalize", finalize)

    workflow.set_entry_point("init")
    workflow.add_edge("init", "plan_action")
    workflow.add_conditional_edges(
        "plan_action",
        route_plan,
        {
            "ask_param": "ask_param",
            "give_up": "give_up",
            "call_tool": "call_tool",
            "finalize": "finalize",
        },
    )
    workflow.add_edge("ask_param", END)
    workflow.add_edge("give_up", END)
    workflow.add_edge("call_tool", "finalize")
    workflow.add_edge("finalize", END)

    return workflow.compile()

"""smart-bot 后端的 L1 模块路由：正则高置信规则 + BGE 多标签 + LLM 兜底。

为什么需要它：smart-bot 目前把全部业务 MCP server 的工具一次性 `direct` 给模型，
工具面过大导致选错工具、上下文开销和 MCP 连接成本上升。L1 只做**工具面收敛**：
判断本轮需要哪些模块、给 smart-bot 下发候选 server；不生成回答，也不改变 python
后端的 L1/L2 直出链路（`query_filter` 仍在更外层先执行）。

分层策略（详见 docs/L1模块路由与工具面设计.md）：
1. 正则层：高置信关键词命中和分句边界，不承担完整语义理解；
2. BGE 层：复用 `agent/intent/classifier.py` 的 13 域打分，整句 + 分句多标签候选；
   正则与 BGE **取并集**，不因正则命中就跳过 BGE；
3. LLM 兜底层：仅当正则 + BGE 都没有强候选、且不是短追问/指代句时调用一次结构化
   分类，只允许选当前可下发的 server，超时或失败按无结果处理。

分类器异常或配置读取失败时返回 `classifier_error` / `config_error`，bridge 不下发
路由字段，smart-bot 保持全量工具（fail-open）；`SMART_BOT_L1_ROUTING=0` 可关闭整个
功能并回到旧行为。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass

import runtime_config


logger = logging.getLogger(__name__)

ROUTING_ENABLED_ENV = "SMART_BOT_L1_ROUTING"
ROUTE_MAX_SERVERS_ENV = "SMART_BOT_L1_ROUTE_MAX_SERVERS"
SESSION_MAX_SERVERS_ENV = "SMART_BOT_L1_SESSION_MAX_SERVERS"
FALLBACK_SERVERS_ENV = "SMART_BOT_L1_FALLBACK_SERVERS"

DEFAULT_ROUTE_MAX_SERVERS = 4
DEFAULT_SESSION_MAX_SERVERS = 6
DEFAULT_FALLBACK_SERVERS: tuple[str, ...] = ()

# 初版常量；用真实语料和日志校准后再决定是否外露成配置。
SECONDARY_THRESHOLD = 0.58
SECONDARY_GAP = 0.15
MAX_CLAUSES = 4
LLM_FALLBACK_TIMEOUT = 2.0
LLM_FALLBACK_MAX_TOKENS = 128

# 意图 → MCP server 键名（结构映射，不放进 .env）。
INTENT_SERVERS: dict[str, tuple[str, ...]] = {
    "person_status": ("local",),
    "security_status": ("security",),
    "canteen_status": ("canteen",),
    "vehicle_status": ("vehicle",),
    "information_status": ("information",),
    "energy_status": ("energy",),
    "meeting_status": ("meeting",),
    "emergency_fire": ("fire",),
    "emergency_perimeter": ("perimeter",),
    "device_status": ("device",),
    "compositive_overview": ("overview",),
    "device_query": ("devicequery",),
    "twins_inspection": ("inspection",),
    "weather_query": ("utils",),
    "time_query": ("utils",),
}

# 只给 LLM 兜底看的 server 简述；不包含完整工具清单。
SERVER_DESCRIPTIONS: dict[str, str] = {
    "local": "人员态势（在园人数、人员分布等）",
    "security": "安防（门禁、安防告警、摄像头等）",
    "canteen": "食堂（就餐人数、消费、菜单等）",
    "vehicle": "车辆（停车场、车流量、通行记录等）",
    "information": "信息发布（广播、节目、信息屏等）",
    "energy": "能源（用电、用水、能耗等）",
    "meeting": "会议（会议安排、会议室、会议统计等）",
    "fire": "消防（消防告警、消防设备等）",
    "perimeter": "周界（防区、围栏、越界告警等）",
    "device": "设备状态（在线率、健康度、维保等）",
    "devicequery": "设备台账（设备清单、详情、分布等）",
    "overview": "园区综合概览",
    "inspection": "孪生巡检（巡检路线、任务、记录等）",
    "search": "联网搜索",
    "utils": "时间与天气（当前日期/星期、园区天气）",
}

# 相对时间词：smart-bot 直连 MCP，业务工具要具体 yyyy-MM-dd，模型必须先拿到今天日期
# 才能换算；命中时把 utils（时间服务）额外加进候选，保证它手上有时间工具。
_RELATIVE_TIME_RE = re.compile(
    r"今天|今日|昨天|昨日|前天|明天|明日|后天|大前天|大后天|昨晚|今早|今晚|当晚|当天"
    r"|本周|这周|上周|下周|本月|这个月|上个月|上月|下个月|下月|今年|去年|明年"
    r"|最近\d*天|近\d+天|近一周|近一月|过去\d*天"
)

# 高置信、低歧义关键词；单独的“监控/设备/通行/会议”等有歧义词不在这里。
_KEYWORD_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "weather_query",
        re.compile(
            r"天气怎么样|天气如何|天气预报|天气查询|今天天气|明天天气|现在天气|实时天气|园区天气"
            r"|查.{0,6}天气|气温|温度|下雨|降雨|风速|风向|空气质量|PM2\.5|雾霾",
            re.IGNORECASE,
        ),
    ),
    (
        "time_query",
        re.compile(
            r"现在几点|几点了|现在(?:是)?(?:什么|啥)?时间|现在(?:是)?(?:什么|啥)时候"
            r"|当前时间|当前日期|现在日期|今天时间"
            r"|(?:今天|昨天|前天|明天|后天|大前天|大后天)的?日期"
            r"|(?:今天|昨天|前天|明天|后天|大前天|大后天)(?:是)?"
            r"(?:几号|几月几号|几月几日|星期几|周几|什么日期|什么日子|啥日期|啥日子|什么|啥时候)"
            r"|(?:今天|昨天|前天|明天|后天|大前天|大后天)(?:是)?(?:什么|啥)(?:日期|日子)"
            r"|几月几号|查(?:一下)?(?:日期|星期几|周几)|星期几|周几",
            re.IGNORECASE,
        ),
    ),
    ("canteen_status", re.compile(r"食堂|餐厅|就餐|用餐")),
    ("security_status", re.compile(r"门禁|安防|安防告警|摄像头|监控画面|巡更|访客记录|安保")),
    ("emergency_fire", re.compile(r"消防|火警|火灾|灭火器|烟感")),
    ("emergency_perimeter", re.compile(r"周界|防区|围栏|越界")),
    ("vehicle_status", re.compile(r"车辆|停车场|车牌|道闸|通行记录")),
    ("information_status", re.compile(r"信息发布|广播|节目|信息屏|大屏发布")),
    ("energy_status", re.compile(r"能耗|用电|用水|电费|水表|电表|能源")),
    ("meeting_status", re.compile(r"会议室|会议预约|会议安排|会议统计|会议状态")),
    ("device_query", re.compile(r"设备台账|设备清单|设备列表|设备详情")),
    ("device_status", re.compile(r"设备状态|设备在线|在线率|健康度|设备维保|设备故障")),
    ("twins_inspection", re.compile(r"孪生巡检|巡检路线|巡检任务|巡检点|巡检记录")),
    ("compositive_overview", re.compile(r"园区概览|综合概览|园区概况|园区总体")),
    ("person_status", re.compile(r"人员态势|在园人数|人员分布|园区有多少人|有多少人|人员统计")),
)

_CLAUSE_SPLIT_RE = re.compile(r"[，,；;。!?！？\n]+|并且|同时|然后|另外|以及|再帮我|还要|顺便")
_FOLLOWUP_RE = re.compile(
    r"^\s*(?:那|那么)?\s*(?:"
    r"第[一二三四五六七八九十百\d]+个"
    r"|(?:刚才|上面|前面)?(?:那个|这个|这些|那些|那台|那条|那栋|它|它们)"
    r"|(?:继续|然后|还有|再说|详细点|展开说说)"
    r")\s*(?:呢|吗|吧)?\s*[?？。.!！]*\s*$"
)

ScoreFn = Callable[[str], Awaitable[Mapping[str, float]]]
LlmInvoke = Callable[[str], Awaitable[str]]

ROUTE_OMIT_REASONS = frozenset({"disabled", "classifier_error", "config_error"})


@dataclass(frozen=True)
class RouteSettings:
    """L1 路由的运行时配置快照（每次请求读取，支持后台热更新）。"""

    enabled: bool
    route_max_servers: int
    session_max_servers: int
    fallback_servers: tuple[str, ...]


@dataclass(frozen=True)
class RouteDecision:
    """一轮 L1 路由结果；bridge 根据 reason 决定是否下发路由字段。"""

    intents: tuple[str, ...]
    servers: tuple[str, ...]
    fallback_servers: tuple[str, ...]
    scores: dict[str, float]
    reason: str
    session_max_servers: int

    @property
    def send_fields(self) -> bool:
        """是否应该把候选字段写进 turn 帧。"""
        return self.reason not in ROUTE_OMIT_REASONS


def load_route_settings() -> RouteSettings:
    """读取运行时配置；每次读取保证拿到最新覆盖值。"""
    fallback_raw = (runtime_config.get(FALLBACK_SERVERS_ENV) or "").strip()
    if fallback_raw:
        fallback = tuple(dict.fromkeys(name.strip() for name in fallback_raw.split(",") if name.strip()))
    else:
        fallback = DEFAULT_FALLBACK_SERVERS
    return RouteSettings(
        enabled=runtime_config.get_bool(ROUTING_ENABLED_ENV, True),
        route_max_servers=max(1, runtime_config.get_int(ROUTE_MAX_SERVERS_ENV, DEFAULT_ROUTE_MAX_SERVERS)),
        session_max_servers=max(
            1, runtime_config.get_int(SESSION_MAX_SERVERS_ENV, DEFAULT_SESSION_MAX_SERVERS)
        ),
        fallback_servers=fallback,
    )


def split_clauses(query: str) -> tuple[str, ...]:
    """按标点和并列/递进连接词拆分子句；没有拆分价值时返回空元组。"""
    text = unicodedata.normalize("NFKC", query or "").strip()
    if not text:
        return ()
    parts = [part.strip() for part in _CLAUSE_SPLIT_RE.split(text)]
    unique: list[str] = []
    for part in parts:
        if len(part) < 2 or part in unique:
            continue
        unique.append(part)
        if len(unique) >= MAX_CLAUSES:
            break
    return tuple(unique) if len(unique) > 1 else ()


def keyword_intents(query: str) -> tuple[str, ...]:
    """返回正则层命中的意图；只做高置信关键词匹配。"""
    text = unicodedata.normalize("NFKC", query or "")
    return tuple(intent for intent, pattern in _KEYWORD_RULES if pattern.search(text))


def needs_time_anchor(query: str) -> bool:
    """问题里是否带相对时间词（今天/昨天/上周…），需要时间服务锚定当天日期。"""
    return bool(_RELATIVE_TIME_RE.search(unicodedata.normalize("NFKC", query or "")))


def _with_time_anchor(
    servers: tuple[str, ...],
    query: str,
    available: Iterable[str],
    max_servers: int,
) -> tuple[str, ...]:
    """带相对时间的业务问题：把 utils 补进候选（已满则替换最后一个）。"""
    if not needs_time_anchor(query) or "utils" not in set(available) or "utils" in servers:
        return servers
    if len(servers) < max_servers:
        return servers + ("utils",)
    if not servers:
        return ("utils",)
    return servers[:-1] + ("utils",)


def is_followup_query(query: str) -> bool:
    """判断是否是短追问/指代句，用于避免对“第二个呢”调用 LLM 兜底。"""
    text = unicodedata.normalize("NFKC", query or "").strip()
    return bool(text) and bool(_FOLLOWUP_RE.match(text))


def select_intent_candidates(
    scores: Mapping[str, float],
    keywords: Iterable[str],
    thresholds: Mapping[str, float],
) -> tuple[str, ...]:
    """合并正则与 BGE 强候选，并在边界上补第二名；返回按优先级排序的意图。"""
    keyword_set = {intent for intent in keywords if intent in INTENT_SERVERS}
    score_of = {intent: float(scores.get(intent, -1.0)) for intent in INTENT_SERVERS}
    strong = {intent for intent, score in score_of.items() if score >= thresholds.get(intent, 0.65)} | keyword_set

    if len(strong) == 1:
        ranked = sorted(score_of.items(), key=lambda item: item[1], reverse=True)
        if ranked:
            top_score = ranked[0][1]
            for intent, score in ranked:
                if intent in strong:
                    continue
                if score >= SECONDARY_THRESHOLD and (top_score - score) <= SECONDARY_GAP:
                    strong.add(intent)
                break

    def rank_score(intent: str) -> float:
        value = score_of[intent]
        if intent in keyword_set:
            return max(value, thresholds.get(intent, 0.65))
        return value

    return tuple(sorted(strong, key=lambda intent: (rank_score(intent), intent in keyword_set), reverse=True))


def map_intents_to_servers(
    intents: Iterable[str],
    available: Iterable[str],
    max_servers: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """把意图映射成可用 server；未知/不允许的 server 丢弃并 warning。"""
    available_set = set(available)
    selected_intents: list[str] = []
    servers: list[str] = []
    dropped: set[str] = set()
    for intent in intents:
        targets = INTENT_SERVERS.get(intent, ())
        mapped = [server for server in targets if server in available_set]
        dropped.update(server for server in targets if server not in available_set)
        if not mapped:
            continue
        selected_intents.append(intent)
        for server in mapped:
            if server in servers:
                continue
            servers.append(server)
            if len(servers) >= max_servers:
                if dropped:
                    logger.warning("[smart-bot-route] 忽略不可用/未允许的模块: %s", ", ".join(sorted(dropped)))
                return tuple(selected_intents), tuple(servers)
    if dropped:
        logger.warning("[smart-bot-route] 忽略不可用/未允许的模块: %s", ", ".join(sorted(dropped)))
    return tuple(selected_intents), tuple(servers)


def select_fallback_servers(settings: RouteSettings, available: Iterable[str]) -> tuple[str, ...]:
    """兜底 server 只保留当前配置允许下发的；最多取单轮上限。"""
    available_set = set(available)
    selected: list[str] = []
    for server in settings.fallback_servers:
        if server in available_set and server not in selected:
            selected.append(server)
        if len(selected) >= settings.route_max_servers:
            break
    return tuple(selected)


def build_llm_route_prompt(query: str, available: Iterable[str], max_servers: int) -> str:
    """构造给 LLM 兜底的极短模块选择提示词；只列出可用 server 名与简述。"""
    options = "\n".join(
        f"- {name}: {SERVER_DESCRIPTIONS.get(name, name)}" for name in sorted(set(available))
    )
    return (
        "你是园区智能体的模块路由器。根据用户问题，从可用 MCP 模块中选择最可能需要的模块，"
        f"最多 {max_servers} 个；不能选择列表外的名字，不确定时输出空数组。\n"
        f"可用模块：\n{options}\n\n"
        f"用户问题：{query[:500]}\n\n"
        '只输出 JSON，例如 {"servers":["security","canteen"]}：'
    )


def parse_llm_route_response(raw: str, available: Iterable[str], max_servers: int) -> tuple[str, ...]:
    """解析 LLM 兜底 JSON，并过滤到允许集合、去重、截断；非法结果返回空。"""
    text = (raw or "").strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except ValueError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return ()
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            return ()
    if not isinstance(data, dict):
        return ()
    servers = data.get("servers")
    if not isinstance(servers, list):
        return ()
    available_set = set(available)
    selected: list[str] = []
    for item in servers:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name not in available_set or name in selected:
            continue
        selected.append(name)
        if len(selected) >= max_servers:
            break
    return tuple(selected)


async def route_query(
    query: str,
    *,
    available: Iterable[str] | None = None,
    score_fn: ScoreFn | None = None,
    llm_invoke: LlmInvoke | None = None,
    allow_llm_fallback: bool = True,
) -> RouteDecision:
    """执行 L1 路由；分类器/配置异常返回 omit 原因，保证对话链路可降级到全量工具。"""
    started = time.perf_counter()
    settings = load_route_settings()
    if not settings.enabled:
        return RouteDecision((), (), (), {}, "disabled", settings.session_max_servers)

    if available is None:
        try:
            from agent.smart_bot_config import available_mcp_server_names

            names = available_mcp_server_names()
        except Exception as exc:
            logger.warning("[smart-bot-route] 读取可用 MCP server 失败: %s", exc)
            return RouteDecision((), (), (), {}, "config_error", settings.session_max_servers)
    else:
        names = available
    available_names = tuple(dict.fromkeys(str(name).strip() for name in names if str(name).strip()))
    fallback = select_fallback_servers(settings, available_names)
    if not available_names:
        return RouteDecision((), (), fallback, {}, "no_match", settings.session_max_servers)

    score_impl = score_fn or _default_score_fn
    try:
        whole_scores = await score_impl(query)
    except Exception as exc:
        logger.warning("[smart-bot-route] 分类器调用失败，降级全量工具: %s", type(exc).__name__)
        return RouteDecision((), (), (), {}, "classifier_error", settings.session_max_servers)

    # 分类器动作话术拦截返回空字典；此时不进入正则/LLM 候选。
    if not whole_scores:
        decision = RouteDecision((), (), fallback, {}, "no_match", settings.session_max_servers)
        _log_decision(decision, started)
        return decision

    merged_scores: dict[str, float] = {}
    for intent, value in whole_scores.items():
        if intent in INTENT_SERVERS:
            try:
                merged_scores[intent] = float(value)
            except (TypeError, ValueError):
                continue

    for clause in split_clauses(query):
        try:
            clause_scores = await score_impl(clause)
        except Exception as exc:
            logger.warning("[smart-bot-route] 子句打分失败，忽略该子句: %s", type(exc).__name__)
            continue
        for intent, value in clause_scores.items():
            if intent not in INTENT_SERVERS:
                continue
            try:
                score = float(value)
            except (TypeError, ValueError):
                continue
            merged_scores[intent] = max(merged_scores.get(intent, -1.0), score)

    thresholds = _intent_thresholds()
    intents = select_intent_candidates(merged_scores, keyword_intents(query), thresholds)
    selected_intents, servers = map_intents_to_servers(intents, available_names, settings.route_max_servers)
    servers = _with_time_anchor(servers, query, available_names, settings.route_max_servers)
    if servers:
        decision = RouteDecision(
            selected_intents,
            servers,
            fallback,
            merged_scores,
            "matched",
            settings.session_max_servers,
        )
        _log_decision(decision, started)
        return decision

    if allow_llm_fallback and not is_followup_query(query):
        prompt = build_llm_route_prompt(query, available_names, settings.route_max_servers)
        invoke = llm_invoke or _default_llm_invoke
        try:
            raw = await asyncio.wait_for(invoke(prompt), timeout=LLM_FALLBACK_TIMEOUT)
            llm_servers = parse_llm_route_response(raw, available_names, settings.route_max_servers)
        except asyncio.TimeoutError:
            logger.warning("[smart-bot-route] LLM 兜底超时")
            llm_servers = ()
        except Exception as exc:
            logger.warning("[smart-bot-route] LLM 兜底失败: %s", type(exc).__name__)
            llm_servers = ()
        llm_servers = _with_time_anchor(tuple(llm_servers), query, available_names, settings.route_max_servers)
        if llm_servers:
            decision = RouteDecision(
                (),
                llm_servers,
                fallback,
                merged_scores,
                "llm_fallback",
                settings.session_max_servers,
            )
            _log_decision(decision, started)
            return decision

    decision = RouteDecision((), (), fallback, merged_scores, "no_match", settings.session_max_servers)
    _log_decision(decision, started)
    return decision


async def _default_score_fn(query: str) -> Mapping[str, float]:
    """默认打分：调用 agentic-app 的 BGE 分类器，复用同一份模型和阈值。"""
    from agent.intent.classifier import classify_candidate_intents

    return await classify_candidate_intents(query)


async def _default_llm_invoke(prompt: str) -> str:
    """默认 LLM 兜底：复用现有模型配置，低 token、非流式。"""
    from models.llm import ChatClient, build_model_config

    client = ChatClient(build_model_config())
    client.max_tokens = LLM_FALLBACK_MAX_TOKENS
    try:
        completion = await client.ainvoke(prompt)
        return completion.content
    finally:
        await client.aclose()


def _intent_thresholds() -> dict[str, float]:
    """从分类器读取阈值，避免两份数值漂移。"""
    from agent.intent import classifier

    return {
        "person_status": classifier.PERSON_STATUS_THRESHOLD,
        "security_status": classifier.SECURITY_STATUS_THRESHOLD,
        "canteen_status": classifier.CANTEEN_STATUS_THRESHOLD,
        "vehicle_status": classifier.VEHICLE_STATUS_THRESHOLD,
        "information_status": classifier.INFORMATION_STATUS_THRESHOLD,
        "energy_status": classifier.ENERGY_STATUS_THRESHOLD,
        "meeting_status": classifier.MEETING_STATUS_THRESHOLD,
        "emergency_fire": classifier.EMERGENCY_FIRE_STATUS_THRESHOLD,
        "emergency_perimeter": classifier.EMERGENCY_PERIMETER_STATUS_THRESHOLD,
        "device_status": classifier.DEVICE_STATUS_THRESHOLD,
        "compositive_overview": classifier.COMPOSITIVE_OVERVIEW_STATUS_THRESHOLD,
        "device_query": classifier.DEVICE_QUERY_THRESHOLD,
        "twins_inspection": classifier.TWINS_INSPECTION_STATUS_THRESHOLD,
    }


def _log_decision(decision: RouteDecision, started: float) -> None:
    top_scores = sorted(decision.scores.items(), key=lambda item: item[1], reverse=True)[:3]
    score_text = ",".join(f"{intent}:{score:.2f}" for intent, score in top_scores) or "-"
    logger.info(
        "[smart-bot-route] reason=%s intents=%s servers=%s fallback=%s top_scores=%s elapsed_ms=%d",
        decision.reason,
        ",".join(decision.intents) or "-",
        ",".join(decision.servers) or "-",
        ",".join(decision.fallback_servers) or "-",
        score_text,
        int((time.perf_counter() - started) * 1000),
    )

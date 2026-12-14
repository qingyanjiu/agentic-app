"""三级分流的编排入口。

    Router (L0/L1) ──命中──> Executor ──成功──> Composer ──> 回答
        │                      │
        └──未命中──┐           └──escalate──┐
                   ▼                        ▼
                L2 LoopAgent（自己选工具、多轮）

Pipeline 只做编排，不包含业务规则：业务规则在工具（execute）和域规划器（route_plan）里。
cancel 会一路透传到 loop，供 WebSocket 的"停止"按钮中断。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from memory.intent_usage_store import record_intent_call

from .composer import Composer, ask_text
from .entities import EntityList
from .executor import Executor
from .router import Pending, Router

logger = logging.getLogger(__name__)


@dataclass
class Session:
    """一次会话的最小状态。

    - history：给 Composer / LoopAgent 的对话历史（OpenAI messages）
    - pending：追问态（只保留恢复一次调用所需的信息）
    - pending_loaded：是否已从落盘里尝试过还原追问态。追问态为空是**常态**
      （多数轮次没有），所以不能拿"pending is None"当"还没读过"，否则每轮都查库。
    """

    user_id: str = ""
    session_id: str = ""
    history: list[dict] = field(default_factory=list)
    pending: Pending | None = None
    pending_loaded: bool = False
    max_history: int = 12
    # 本轮 add_turn 加进来的消息（供 ws_bridge 落盘用）。
    # 不能用 `history[len_before:]` 取增量：history 攒满 max_history*2 之后
    # add_turn 会截断，长度不再变化，差值恒为空 —— 落库会在那一刻永久停摆。
    new_turn: list[dict] = field(default_factory=list)

    def add_turn(self, user: str, assistant: str) -> None:
        pair = [
            {"role": "user", "content": user},
            {"role": "assistant", "content": assistant},
        ]
        self.history.extend(pair)
        self.new_turn.extend(pair)
        if len(self.history) > self.max_history * 2:
            self.history = self.history[-(self.max_history * 2):]

    def clear_pending(self) -> None:
        self.pending = None


@dataclass
class PipelineResult:
    text: str
    level: str            # L0 / L1 / L2
    stop_reason: str      # answered / asked / handoff / loop_unavailable / aborted / error
    tool_calls: list[dict] = field(default_factory=list)
    escalated: bool = False
    # 结构化清单（设备列表这类），L1 直出时由工具产出，供 ws_bridge 发 list 事件
    entities: EntityList | None = None
    # 单意图轮次的业务域 / 小模块（L1 直连、L0 场景）；L2 多步查询为空，
    # 逐次调用明细见 t_intent_call。
    domain: str = ""
    query_type: str = ""
    # 本轮没拿到可用结果（模型调用失败 / 工具报错 / L2 步数用尽）。
    # 这类文本不能进对话历史：库里留下"模型调用失败：...""查询失败：..."
    # 之后，下一轮还原时模型会把错误话术当既有事实，接着编。
    failed: bool = False

    def to_dict(self) -> dict:
        data = {
            "text": self.text,
            "level": self.level,
            "stop_reason": self.stop_reason,
            "tool_calls": self.tool_calls,
            "escalated": self.escalated,
            "failed": self.failed,
        }
        if self.entities:
            data["entities"] = self.entities.to_dict()
        if self.domain:
            data["domain"] = self.domain
        if self.query_type:
            data["query_type"] = self.query_type
        return data


class ChatPipeline:
    def __init__(
        self,
        *,
        router: Router,
        executor: Executor,
        composer: Composer,
        loop_agent=None,          # LoopAgent | None；None 时 L2 直接返回"暂不支持"
    ) -> None:
        self.router = router
        self.executor = executor
        self.composer = composer
        self.loop_agent = loop_agent

    async def handle(
        self,
        query: str,
        session: Session,
        cancel: asyncio.Event | None = None,
        on_delta=None,
        on_event=None,
    ) -> PipelineResult:
        plan = await self.router.route(query, session.pending)

        # ---------- L2：交给 loop ----------
        if plan is None:
            return await self._run_loop(
                query, session, cancel, level="L2", on_event=on_event
            )

        # ---------- L0 场景控制：暂不接管，交回旧链路 ----------
        if plan.tool is None:
            # 场景动作由旧链路执行，这里只记「识别到了一条场景指令」。
            # query_type 记命中的判定原因（scene_command / scene_monitor / ...），
            # 用来区分正则、向量兜底、多步流程各自的占比。
            record_intent_call(
                level=plan.level,
                domain=plan.domain,
                query_type=plan.reason,
                tool="scene",
                total_ms=0,
                status="handoff",
            )
            return PipelineResult(
                text="场景控制暂未接入新链路，请走原有场景通道。",
                level=plan.level,
                stop_reason="handoff",
                tool_calls=[{"name": "scene", "handoff": True}],
                domain=plan.domain,
            )

        # ---------- 缺参数：模板追问 + 记 pending ----------
        if plan.missing:
            text = ask_text(plan.missing)
            session.pending = Pending(
                tool=plan.tool,
                args=plan.args,
                missing=plan.missing,
                domain=plan.domain,
                original_query=query,
            )
            session.add_turn(query, text)
            return PipelineResult(
                text=text,
                level=plan.level,
                stop_reason="asked",
                tool_calls=[{"name": plan.tool, "missing": plan.missing}],
                domain=plan.domain,
                query_type=plan.query_type,
            )

        # ---------- L1 直连 ----------
        started = time.monotonic()
        outcome = await self.executor.execute(plan.tool, plan.args)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        # 每次实际执行的工具调用记一行；query_type 以路由结果为准，
        # 路由没带时用注册表里的解析器兜底（两者用的是同一份 slots 逻辑）。
        spec_domain, spec_query_type = self._intent_of(plan.tool, plan.args)
        query_type = plan.query_type or spec_query_type
        record_intent_call(
            level=plan.level,
            domain=plan.domain or spec_domain,
            query_type=query_type,
            tool=plan.tool,
            total_ms=elapsed_ms,
            status=(
                "timeout"
                if outcome.timed_out
                else ("error" if outcome.is_error else "ok")
            ),
        )
        # 工具说"我搞不定" → 升级到 loop 换工具重试
        if outcome.escalate:
            logger.info(f"[pipeline] {plan.tool} 请求升级到 L2：{outcome.text[:120]}")
            result = await self._run_loop(
                query, session, cancel, level="L2", on_event=on_event
            )
            result.escalated = True
            return result

        session.clear_pending()
        tool_records = [
            {
                "name": plan.tool,
                "args": plan.args,
                "is_error": outcome.is_error,
                "domain": plan.domain,
                "confidence": round(plan.confidence, 4),
            }
        ]

        # 结果本身是给用户看的成品（设备清单这类）→ 直接出，不让模型复述。
        # 列表交给模型重写一遍，只会多出"根据查询结果""以下是"这类废话，
        # 还多花一次 LLM 调用（1~2 秒）。清单要的是准确，不是润色。
        if self._is_passthrough(plan.tool, outcome):
            text = outcome.text
            if on_delta is not None:
                await on_delta(text)
            session.add_turn(query, text)
            return PipelineResult(
                text=text,
                level=plan.level,
                stop_reason="answered",
                failed=outcome.is_error,
                tool_calls=tool_records,
                entities=outcome.entities,
                domain=plan.domain,
                query_type=query_type,
            )

        text = await self.composer.compose(
            query, outcome.text, session.history, on_delta=on_delta
        )
        session.add_turn(query, text)
        return PipelineResult(
            text=text,
            level=plan.level,
            stop_reason="answered",
            failed=outcome.is_error,
            tool_calls=tool_records,
            domain=plan.domain,
            query_type=query_type,
        )

    def _intent_of(self, tool: str, args: dict) -> tuple[str, str]:
        """工具属于哪个域/小模块。注册表里没有时返回空串，不影响执行。"""
        registry = getattr(self.executor, "registry", None)
        spec = registry.get(tool) if registry is not None else None
        if spec is None:
            return "", ""
        return spec.describe_intent(args)

    def _is_passthrough(self, tool: str, outcome) -> bool:
        """工具结果是否已经是面向用户的成品文本（设备清单这类）。

        出错的结果不透传：错误文案是写给模型看的（"请让用户确认…"），
        直出会让用户看到内部话术。
        """
        if outcome.is_error or outcome.escalate:
            return False
        registry = getattr(self.executor, "registry", None)
        if registry is None:
            return False
        spec = registry.get(tool)
        return bool(spec is not None and getattr(spec, "passthrough", False))

    async def _run_loop(
        self,
        query: str,
        session: Session,
        cancel: asyncio.Event | None = None,
        *,
        level: str = "L2",
        on_event=None,
    ) -> PipelineResult:
        if self.loop_agent is None:
            return PipelineResult(
                text="这个问题需要多步查询，但 L2 loop 尚未启用。",
                level=level,
                stop_reason="loop_unavailable",
                failed=True,
            )
        result = await self.loop_agent.run(
            query, history=session.history, cancel=cancel, on_event=on_event
        )
        if result.stop_reason != "aborted":
            session.add_turn(query, result.text)
        session.clear_pending()
        stop_reason = "answered" if result.stop_reason == "answered" else result.stop_reason
        return PipelineResult(
            text=result.text,
            level=level,
            stop_reason=stop_reason,
            # error / max_steps：本轮没拿到可用结果；aborted 保留（用户主动停，
            # 那半截回答接着聊是有意义的上下文）。
            failed=result.stop_reason not in ("answered", "aborted"),
            tool_calls=[{"name": c["name"]} for c in result.tool_calls],
        )

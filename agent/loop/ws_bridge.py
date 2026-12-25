"""Loop 链路的 WebSocket 桥接：把 ChatPipeline 的结果翻译成前端认识的事件。

## 事件协议（前端只认这一套）

    data.type    触发时机                            关键字段
    ---------------------------------------------------------------------------
    answer       模型流式增量 / 最终完整回答（兜底）   content
    tool         工具开始执行                          name
    list         结构化清单（设备列表这类）            kind / title / items / total
    ask          缺参数追问                            question（不是 content）
    error        本轮失败                              content
    （无 data）   收尾                                 status=done / level / escalated
                                                      / domain / query_type

**流式和最终回答都用 `answer`，没有单独的 `answer_delta`。** 前端对 `answer` 是
「追加」语义，所以最后一段必须发出去：一个字符都没流出去时（L2 关流式、模型直接
给结论）靠 `streamed_chars == 0` 兜底补发完整文本；`aborted`（用户点停止）也走
`answer`，把已生成的部分交出去。

`list` 有两个来源：L2 在工具执行时就发（`entities` 事件），L1 直出在这里补发
（`result.entities`）。两者互斥，不会重复。

## 除翻译之外还管四件事

- **会话池**：`user_id:session_id` → Session，进程内存，空闲 `SESSION_TTL` 秒回收
  （默认 1800，与场景追问态共用 `SESSION_TTL_SECONDS`；追问/指代常跨好几分钟，
  5 分钟太短，用户回来就失忆）；
- **历史落盘/还原**：内存会话为空时从 `chat_history.db` 补一次（重启后第一轮、
  或被 TTL 回收又回来）。sqlite 是同步 IO，走 `asyncio.to_thread` 不占事件循环；
- **停止按钮**：每个会话挂一个 `asyncio.Event`，`request_stop()` 置位，`finally`
  里一定摘掉，否则停止信号会打到已结束的轮次上；
- **管线单例**：`ChatPipeline` + `AsyncOpenAI` client 全局建一次（复用连接池），
  `build_pipeline` 里套 `UsageTrackingClient` 做 token 埋点；`reset_pipeline()`
  给配置中心重建 LLM 时用。

## 设计约束

- 任何异常都向上抛，不在这里吞 —— 兜底策略属于上层（本分支没有旧链路，app.py
  落到一句话话术）；
- 返回 False 表示「本模块没接管」，当前只有场景控制 `handoff` 一种，调用方继续
  往下走场景通道。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict
from typing import Any

import runtime_config
from memory.chat_store import get_store, is_failure_reply
from models.llm import build_model_config, resolve_max_tokens

from .composer import prompt_budget
from .pipeline import ChatPipeline, PipelineResult, Session
from .router import Pending
from .usage_client import UsageTrackingClient

logger = logging.getLogger(__name__)

# 会话池：key = user_id:session_id
_sessions: dict[str, Session] = {}
_touched: dict[str, float] = {}

def _session_ttl() -> float:
    """空闲多久回收（秒），默认 30 分钟：追问/指代（「第三个」「这个」）常跨几分钟。

    每次现读运行时配置 `SESSION_TTL_SECONDS`（改完下一轮生效），与场景追问态共用。
    """
    return runtime_config.get_float("SESSION_TTL_SECONDS", 1800.0)

_pipeline: ChatPipeline | None = None

# 正在跑的轮次：key = user_id:session_id → 该轮的 cancel 事件。
# 前端点"停止"时通过 request_stop() 置位，LoopAgent 在下一个检查点退出。
_active_cancels: dict[str, asyncio.Event] = {}


def request_stop(user_id: str, session_id: str) -> bool:
    """请求中断某个会话正在执行的这一轮；没有在跑就返回 False。"""
    event = _active_cancels.get(f"{user_id}:{session_id}")
    if event is None:
        return False
    event.set()
    logger.info(f"[loop] 收到停止请求，已通知本轮退出 -- {user_id}:{session_id}")
    return True


async def _send(websocket: Any, payload: dict) -> bool:
    """发一帧；客户端已断开时返回 False 并静默。

    线上踩过：前端断开（刷新/切页）后服务端还在推事件，
    `send_text` 直接抛 → 整个 ASGI 应用报
    `Unexpected ASGI message 'websocket.send'`，还会被上层当成链路异常重走旧链路。
    这里把"对端已关闭"当成正常结束，不打断本轮处理。
    """
    try:
        await websocket.send_text(json.dumps(payload, ensure_ascii=False))
        return True
    except Exception as exc:  # WebSocketDisconnect / RuntimeError / OSError
        logger.debug(f"[loop] 发送失败，客户端可能已断开：{type(exc).__name__}")
        return False
def get_history_messages() -> int:
    """喂给模型的条数上限（`CHAT_HISTORY_MESSAGES`）；store 单例里已解析好。"""
    return get_store().history_messages

def get_session(user_id: str, session_id: str) -> Session:
    """按 user:session 取会话，顺手做一次空闲回收。"""
    now = time.time()
    ttl = _session_ttl()
    expired = [k for k, ts in _touched.items() if now - ts > ttl]
    for key in expired:
        _sessions.pop(key, None)
        _touched.pop(key, None)

    key = f"{user_id}:{session_id}"
    session = _sessions.get(key)
    if session is None:
        # 内存保留轮数跟着 CHAT_HISTORY_MESSAGES 走（1 轮 = 2 条），
        # 否则"还原 24 条、第一轮就被裁到别的数"会对不上
        session = Session(
            user_id=user_id,
            session_id=session_id,
            max_history=max(1, get_history_messages() // 2),
        )
        _sessions[key] = session
    _touched[key] = now
    return session


def restore_history(session: Session) -> int:
    """从落盘的历史里补回本会话的上下文，返回补了几条。

    只在内存里还没有历史时调用（重启后第一轮、或会话被 TTL 回收又回来）。
    读失败不抛：拿不到历史就当新会话，别让持久化把对话带崩。
    """
    if session.history:
        return 0
    try:
        # 条数由 CHAT_HISTORY_MESSAGES 决定（默认 24 ≈ 12 轮），store 自己兜默认值
        history = get_store().load(session.user_id, session.session_id)
    except Exception as exc:  # 存储异常一律降级
        logger.warning(f"[loop] 读取历史失败，按新会话处理: {exc}")
        return 0
    if history:
        session.history = history
        logger.info(
            f"[loop] 已恢复历史 {len(history)} 条 -- "
            f"{session.user_id}:{session.session_id}"
        )
    return len(history)


def persist_messages(
    session: Session, messages: list[dict], started_at: float | None = None
) -> int:
    """把本轮新增的消息写盘，返回写入条数。失败只记日志。

    `started_at` 是这一轮的开始时刻，只用于给 `user` 行的 `created_at`；
    `assistant` 行的 `created_at` 取写盘时刻，这样一对问答的时间能区分开。
    助手回答是失败/超时/不可用话术时整轮不写（垃圾信息不进历史）。
    """
    if not messages:
        return 0
    if any(
        item.get("role") == "assistant" and is_failure_reply(str(item.get("content") or ""))
        for item in messages
    ):
        logger.info("[loop] 失败/超时回答不写入历史（整轮丢弃）")
        return 0
    try:
        return get_store().append_messages(
            session.user_id, session.session_id, messages, started_at=started_at
        )
    except Exception as exc:
        logger.warning(f"[loop] 历史写盘失败（本轮只留内存）: {exc}")
        return 0


def restore_pending(session: Session) -> bool:
    """把落盘的追问态补回 Session，返回是否真的恢复了一条。

    与 `restore_history` 的差别：追问态**每个会话每进程只尝试读一次**，读过就
    打 `pending_loaded`。追问态为空是常态（多数轮次都没有），拿 `pending is None`
    当"还没读过"会导致每轮都查一次库。
    """
    if session.pending_loaded:
        return False
    session.pending_loaded = True
    try:
        data = get_store().load_pending(session.user_id, session.session_id)
    except Exception as exc:  # 存储异常一律降级
        logger.warning(f"[loop] 读取追问态失败，按无追问态处理: {exc}")
        return False
    if not data:
        return False
    try:
        session.pending = Pending(**data)
    except TypeError as exc:  # 字段对不上（Pending 结构改过）就当没有追问态
        logger.warning(f"[loop] 追问态字段不匹配（忽略）: {exc}")
        return False
    logger.info(
        f"[loop] 已恢复追问态 tool={data.get('tool')} -- "
        f"{session.user_id}:{session.session_id}"
    )
    return True


def persist_pending(session: Session) -> int:
    """把当前追问态落盘（`None` = 清空该会话的追问态），返回写入条数。

    每轮都写：`answered` / `aborted` 时 pipeline 已 `clear_pending()`，这一写正好
    把库里的旧值也清掉，不需要在每个 stop_reason 分支里各判断一次。
    """
    data = asdict(session.pending) if session.pending is not None else None
    try:
        get_store().save_pending(session.user_id, session.session_id, data)
    except Exception as exc:  # save_pending 内部已兜底，这里再保险一层
        logger.warning(f"[loop] 追问态落盘失败（忽略）: {exc}")
        return 0
    return 1 if data else 0


def reset_sessions() -> None:
    """测试用。"""
    _sessions.clear()
    _touched.clear()


def build_pipeline(llm: Any) -> ChatPipeline:
    """从现有的 ChatOpenAI 实例构造 pipeline（复用同一套模型配置）。"""
    from openai import AsyncOpenAI

    from . import LoopAgent, build_registry
    from .composer import Composer
    from .executor import Executor
    from .router import Router

    base_url = getattr(llm, "openai_api_base", None)
    api_key = getattr(llm, "openai_api_key", None)
    if hasattr(api_key, "get_secret_value"):
        api_key = api_key.get_secret_value()
    model = getattr(llm, "model_name", None) or getattr(llm, "model", "")

    client = AsyncOpenAI(base_url=base_url, api_key=api_key)
    # Token 埋点：loop 不走 LangChain，所有模型调用都经过 chat.completions.create，
    # 这里套一层代理统一采集 usage（见 usage_client.py）。
    client = UsageTrackingClient(client, source="loop")
    registry = build_registry()
    return ChatPipeline(
        router=Router(),
        executor=Executor(registry),
        composer=Composer(client, model),
        loop_agent=LoopAgent(client=client, model=model, registry=registry),
    )


def get_pipeline(llm: Any) -> ChatPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = build_pipeline(llm)
    return _pipeline


def reset_pipeline() -> None:
    """测试或换模型时用。"""
    global _pipeline
    _pipeline = None


async def handle_chat(
    websocket: Any,
    query: str,
    user_id: str,
    session_id: str,
    llm: Any,
) -> bool:
    """跑一次 Loop 链路。

    :return: True 表示已处理（调用方应 continue）；False 表示未接管（走旧链路）。
    """
    pipeline = get_pipeline(llm)
    session = get_session(user_id, session_id)
    # 落盘的历史只在内存为空时补一次（重启后第一轮 / 会话被 TTL 回收又回来）。
    # 放线程池里跑：sqlite 是同步 IO，别占住事件循环。
    if not session.history:
        await asyncio.to_thread(restore_history, session)
    # 追问态没有"内存非空就跳过"的语义（空是常态），靠 pending_loaded
    # 保证每个会话只读一次库，否则每轮都要多查一次。
    if not session.pending_loaded:
        await asyncio.to_thread(restore_pending, session)
    cancel = asyncio.Event()
    _active_cancels[f"{user_id}:{session_id}"] = cancel
    model_config = build_model_config()
    logger.info(
        f"[loop] 开始处理提问 -- {user_id}:{session_id} query={query!r} "
        f"model={model_config.get('model_name', '-')} max_tokens={resolve_max_tokens()} "
        f"prompt_budget={prompt_budget()}"
    )
    streamed_chars = 0

    async def on_delta(text: str) -> None:
        # 前端 case 'answer' 是「追加」语义，流式分块必须用这个 type
        nonlocal streamed_chars
        if not text:
            return
        streamed_chars += len(text)
        await _send(
            websocket,
            {"event": "custom", "data": {"type": "answer", "content": text}},
        )

    async def on_event(event: Any) -> None:
        """把 loop 内部事件翻译成前端认识的事件。

        - assistant_delta → answer（追加），模型边说边出字；
        - tool_start → tool（前端据此把已收到的文字落成「过程稿」气泡）；
        - tool_end 不发：下一次 answer 会自然清掉状态提示。
        """
        kind = getattr(event, "type", None)
        data = getattr(event, "data", None) or {}
        if kind == "assistant_delta":
            await on_delta(str(data.get("text") or ""))
        elif kind == "tool_start":
            await _send(
                websocket,
                {
                    "event": "custom",
                    "data": {"type": "tool", "name": data.get("name") or ""},
                },
            )
        elif kind == "assistant_message":
            # 工具直出（passthrough）和「步数用尽」的总结都是成品文本，
            # 这里不接的话只能靠结尾 streamed==0 兜底补发，前面说过话就丢了。
            await on_delta(str(data.get("text") or ""))
        elif kind == "entities":
            # 结构化清单（设备列表这类）：前端直接渲染可点控件。
            # 文本回答里也带着逐行明细（旧前端能继续用），这份是为准的。
            payload = data.get("list")
            if payload:
                await _send(
                    websocket,
                    {"event": "custom", "data": {"type": "list", **payload}},
                )
        elif kind == "error":
            logger.warning(f"[loop] loop 内部错误：{data.get('message')}")

    turn_started = time.time()  # 本轮开始时刻 → user 行的 created_at
    try:
        result: PipelineResult = await pipeline.handle(
            query, session, cancel=cancel, on_delta=on_delta, on_event=on_event
        )
    finally:
        # 本轮结束（正常/异常/被停止）都要摘掉，否则 request_stop 会打到已结束的轮次
        _active_cancels.pop(f"{user_id}:{session_id}", None)

    # 本轮新增的消息一律从 `session.new_turn` 取，**不能**用 `history[before:]`
    # 差值：history 攒满 `max_history*2` 之后 `add_turn` 会截断，长度不再变化
    # → 差值恒为空 → 落库从那一刻起永久停摆（2026-12-14 实测：恢复 24 条后
    # 所有轮次都不再写盘，而且没有任何报错）。
    new_messages = list(session.new_turn)
    session.new_turn.clear()

    # 本轮没拿到可用结果（模型调用失败 / 工具报错 / L2 步数用尽）就整轮丢掉：
    # 内存 history 撤掉本轮、也不写盘。错误话术（"模型调用失败：..."、
    # "查询失败：..."）留在库里，下一轮还原时模型会把它当既有事实接着编，
    # 代价比"用户重问一遍"高得多。
    has_failure_reply = any(
        item.get("role") == "assistant" and is_failure_reply(str(item.get("content") or ""))
        for item in new_messages
    )
    if result.failed or has_failure_reply:
        if new_messages:
            drop = min(len(new_messages), len(session.history))
            if drop:
                del session.history[len(session.history) - drop:]
        new_messages = []
    if has_failure_reply:
        logger.info(f"[loop] 本轮是失败/超时话术，不写入历史 -- {user_id}:{session_id}")
    if result.stop_reason != "handoff" and new_messages:
        try:
            await asyncio.to_thread(persist_messages, session, new_messages, turn_started)
        except Exception as exc:  # persist_messages 内部已兜底，这里再保险一层
            logger.warning(f"[loop] 历史写盘异常（忽略）: {exc}")

    # 追问态每轮写一次（None 会清掉库里的旧值），放在 handoff 判断之前：
    # 场景 handoff 不改 pending，保持原样即可落。
    try:
        await asyncio.to_thread(persist_pending, session)
    except Exception as exc:  # persist_pending 内部已兜底，这里再保险一层
        logger.warning(f"[loop] 追问态落盘异常（忽略）: {exc}")
    if result.stop_reason == "handoff":
        # 场景控制等专用链路，交回主流程的 scene 分支
        logger.info(f"[loop] handoff to scene: {query[:40]}")
        return False

    # L1 直出：结构化清单单独发一个 list 事件（文本已经按追加语义发过了）。
    # L2 的清单是执行工具时就发出去的，不在这里重复。
    if result.entities:
        await _send(
            websocket,
            {"event": "custom", "data": {"type": "list", **result.entities.to_dict()}},
        )

    if result.stop_reason == "asked":
        # 前端读的是 question 字段，不是 content
        await _send(
            websocket,
            {"event": "custom", "data": {"type": "ask", "question": result.text}},
        )
    elif result.stop_reason == "aborted":
        await _send(
            websocket,
            {"event": "custom", "data": {"type": "answer", "content": result.text}},
        )
    elif result.stop_reason == "error":
        await _send(
            websocket,
            {"event": "custom", "data": {"type": "error", "content": result.text}},
        )
    elif streamed_chars == 0:
        # 一个字符都没流出去（L2 关流式 / 模型直接给了结论），一次性给出完整回答
        await _send(
            websocket,
            {"event": "custom", "data": {"type": "answer", "content": result.text}},
        )

    done: dict[str, Any] = {
        "status": "done",
        "level": result.level,
        "escalated": result.escalated,
    }
    # 单意图轮次带上业务域，供 t_chat_event 做「按专题」切分；
    # L2 多步查询没有单一域，不传这两个键（逐次调用明细在 t_intent_call）。
    if result.domain:
        done["domain"] = result.domain
    if result.query_type:
        done["query_type"] = result.query_type
    await _send(websocket, done)
    logger.info(
        f"[loop] done level={result.level} reason={result.stop_reason} "
        f"escalated={result.escalated} domain={result.domain or '-'} "
        f"query_type={result.query_type or '-'} streamed={streamed_chars} query={query!r}"
    )
    return True

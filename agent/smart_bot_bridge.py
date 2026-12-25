"""SMART_BOT agent 后端桥接：把一轮提问转给 SMART_BOT agent 服务，并把事件翻译回前端协议。

由 `AGENT_BACKEND=smart-bot` 启用（见 agent/backend.py），默认的 python 后端完全不经过本模块。

## 与 SMART_BOT agent 服务的协议（WebSocket，一轮一条连接）

提问（客户端 → agent 服务，每轮一条连接只发 turn）：

    {"type": "turn", "user_id": "...", "session_id": "...", "query": "...",
     "mode": "loop", "history": [...],
     "candidate_servers": ["security"], "fallback_servers": ["overview"],
     "scope_max_servers": 6}

- 模型、业务 MCP 列表/密钥/超时、系统提示词都以 agentic-app 的配置为唯一来源（数据库运行时配置
  优先于 `.env` 指定的 `MCP_SERVERS_FILE` / `SMART_BOT_SYSTEM_PROMPT_FILE`，默认模板在 `config/`），
  由 agent 服务定期从 `GET /internal/smart-bot/config` 拉取（见 agent/smart_bot_config_api.py），不再随每轮消息下发。
- 配置变化时 agent 服务会重建模型/MCP 并释放旧会话；下一轮可凭 history 恢复上下文。

- 会话状态由 agent 服务按 `user_id + session_id` 维护；`history` 是 agentic-app 落盘的
  最近若干条对话，供 agent 服务在重启/冷启动后恢复上下文（可为空数组）。

停止（客户端 → agent 服务，可随时发）：

    {"type": "stop"}

agent 服务应以 `done` 帧收尾（例如 `{"type":"done","stop_reason":"aborted","text":"已取消本轮查询。"}`）。

事件（agent 服务 → 客户端，逐帧 JSON）：

    {"type": "delta", "text": "..."}                正文增量（前端按追加处理）
    {"type": "message", "text": "..."}              完整答案；仅在本轮没发过 delta 时展示
    {"type": "tool_start", "name": "..."}           工具开始（前端显示过程稿）
    {"type": "tool_end", "name": "...", "is_error": false, "preview": "..."}  仅记录，不推前端
    {"type": "list", "list": {"kind": ..., "title": ..., "items": [...], "total": ...}}
    {"type": "ask", "question": "..."}              追问（前端读 question 字段）
    {"type": "error", "message": "..."}             非致命错误（记日志，最终由 done 决定）
   {"type": "done", "stop_reason": "answered|aborted|error|ask",
    "text": "...", "level": "smart-bot", "domain": "...", "query_type": "...",
    "usage": {"model": "...", "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
                                                   本轮 token 汇总（可选；缺省不写 t_token_usage）

## 翻译到现有前端协议

复用 `ws_bridge` 的事件格式，前端零改动：

| agent 服务事件      | 前端事件 |
|---------------------|----------|
| delta / message     | `{"event":"custom","data":{"type":"answer","content":...}}` |
| tool_start          | `{"event":"custom","data":{"type":"tool","name":...}}` |
| list                | `{"event":"custom","data":{"type":"list", **list}}` |
| ask                 | `{"event":"custom","data":{"type":"ask","question":...}}` |
| done.stop_reason=error   | `{"event":"custom","data":{"type":"error","content":...}}` |
| done（其它）        | 若没流过任何正文再补发 `answer`，最后 `{"status":"done","level":"smart-bot"}` |

## 其它约定

- 连接失败 / agent 服务异常：给前端发 `error` + `done`，本轮视为已处理（不回落 python loop，
  避免用户的问题被两套 agent 各答一遍）；
- 一轮结束后把 `user` + `assistant` 两条写进 `memory/chat_store`（错误轮不写，与
  `ws_bridge` 的「失败轮不落库」一致），只读历史接口和会话标题照常可用；
- 停止：`request_stop()` 置位，本模块向 agent 服务发 `{"type":"stop"}`，等它收尾；
  超时则本地按 aborted 收尾，不让前端一直转圈。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from websockets.asyncio.client import connect as ws_connect

from memory.chat_store import get_store, is_failure_reply
from memory.intent_usage_store import record_intent_call
from memory.token_usage_store import record_usage
from agent.smart_bot_routing import INTENT_SERVERS, route_query
from utils.user_token import get_user_token

logger = logging.getLogger(__name__)

AGENT_URL_ENV = "SMART_BOT_AGENT_URL"
DEFAULT_AGENT_URL = "ws://127.0.0.1:8100/agent"

# 连接超时（秒）：本机服务，连不上应当尽快报错
CONNECT_TIMEOUT = 5.0
# 发出 stop 后等 agent 服务收尾的超时（秒）；超时本地按 aborted 收尾
STOP_TIMEOUT = 10.0
# 正在跑的轮次：key = user_id:session_id → cancel 事件（与 ws_bridge 的停止机制同形）
_active_cancels: dict[str, asyncio.Event] = {}

# L1 server 名 → 业务域；utils 由工具名前缀细分天气/时间。
_SERVER_DOMAINS = {
    server: intent
    for intent, servers in INTENT_SERVERS.items()
    for server in servers
}

def agent_service_url() -> str:
    """SMART_BOT agent 服务地址：`SMART_BOT_AGENT_URL`（后台覆盖值优先），留空用本机默认地址。"""
    try:
        import runtime_config

        raw = runtime_config.get(AGENT_URL_ENV)
    except Exception:  # 配置中心不可用时退回环境变量
        raw = ""
    if not raw:
        raw = os.getenv(AGENT_URL_ENV) or ""
    return (raw or "").strip() or DEFAULT_AGENT_URL


def request_stop(user_id: str, session_id: str) -> bool:
    """请求中断某个会话正在执行的这一轮；没有在跑就返回 False。"""
    event = _active_cancels.get(f"{user_id}:{session_id}")
    if event is None:
        return False
    event.set()
    logger.info(f"[smart-bot] 收到停止请求，已通知本轮退出 -- {user_id}:{session_id}")
    return True


async def _send(websocket: Any, payload: dict) -> bool:
    """发一帧给前端；对端已断开时返回 False（与 ws_bridge._send 一致，不打断本轮）。"""
    try:
        await websocket.send_text(json.dumps(payload, ensure_ascii=False))
        return True
    except Exception as exc:  # WebSocketDisconnect / RuntimeError / OSError
        logger.debug(f"[smart-bot] 发送失败，客户端可能已断开：{type(exc).__name__}")
        return False


def _load_history(user_id: str, session_id: str) -> list[dict]:
    """从落盘历史里取最近若干条，随 turn 帧带给 agent 服务；读失败当空历史。

    过滤历史里的失败/超时回答（连它对应的提问一起丢）：否则同一会话里只要出现过一次
    「服务异常/连接异常/查询超时」，模型会照着历史继续拒答、不调工具，改了提示词也拉不回来。
    """
    try:
        history = get_store().load(user_id, session_id)
    except Exception as exc:
        logger.warning(f"[smart-bot] 读取历史失败，按空历史处理: {exc}")
        return []
    cleaned: list[dict] = []
    for item in history or []:
        role = item.get("role")
        content = str(item.get("content") or "")
        if role not in ("user", "assistant") or not content.strip():
            continue
        if role == "assistant" and is_failure_reply(content):
            if cleaned and cleaned[-1]["role"] == "user":
                cleaned.pop()
            continue
        cleaned.append({"role": str(role), "content": content})
    return cleaned


async def _persist_turn(user_id: str, session_id: str, query: str, answer: str, started_at: float) -> None:
    """把这一轮的 user/assistant 写进对话历史；失败只记日志，不影响对话。

    失败/超时/不可用类回答是垃圾信息，整轮（含用户提问）不写盘，避免污染后续历史。
    """
    if not answer.strip():
        return
    if is_failure_reply(answer):
        logger.info(f"[smart-bot] 失败/超时回答不写入历史（整轮丢弃）: {answer[:60]!r}")
        return
    try:
        await asyncio.to_thread(
            get_store().append_messages,
            user_id,
            session_id,
            [
                {"role": "user", "content": query},
                {"role": "assistant", "content": answer},
            ],
            started_at=started_at,
        )
    except Exception as exc:
        logger.warning(f"[smart-bot] 历史写盘失败（本轮只留内存）: {exc}")


async def handle_chat(
    websocket: Any,
    query: str,
    user_id: str,
    session_id: str,
    payload_mode: str | None = None,
) -> bool:
    """跑一轮 SMART_BOT agent 对话；返回 True 表示已处理（调用方 continue）。

    与 `ws_bridge.handle_chat` 同签名（最后一个是 payload 的 mode 字符串，仅作为协议字段透传）。
    """
    started_at = time.time()
    key = f"{user_id}:{session_id}"
    cancel = asyncio.Event()
    _active_cancels[key] = cancel

    streamed_text = ""     # delta 增量拼起来的正文
    message_text = ""      # message 事件（仅在没有 delta 时采用）
    final_text = ""        # done 帧里的 text
    last_error = ""        # 最近一条 error 事件
    ask_text = ""
    stop_reason = "answered"
    level = "smart-bot"
    domain = ""
    query_type = ""
    got_done = False
    timed_out_abort = False
    turn_usage: dict[str, Any] | None = None
    tool_starts: dict[str, list[float]] = {}

    try:
        try:
            history = await asyncio.to_thread(_load_history, user_id, session_id)
        except Exception:  # _load_history 内部已兜底，这里再保险一层
            history = []

        route_fields: dict[str, Any] = {}
        try:
            decision = await route_query(query)
        except Exception as exc:
            logger.warning(f"[smart-bot] L1 模块路由异常，按全量工具处理: {exc}")
        else:
            if decision.send_fields:
                route_fields["candidate_servers"] = list(decision.servers)
                if decision.fallback_servers:
                    route_fields["fallback_servers"] = list(decision.fallback_servers)
                route_fields["scope_max_servers"] = decision.session_max_servers

        url = agent_service_url()
        connect_kwargs: dict[str, Any] = {"open_timeout": CONNECT_TIMEOUT}
        ws_token = (os.getenv("SMART_BOT_CONFIG_TOKEN") or "").strip()
        if ws_token:
            connect_kwargs["additional_headers"] = {"X-Smart-Bot-Token": ws_token}
        turn_payload: dict[str, Any] = {
            "type": "turn",
            "user_id": user_id,
            "session_id": session_id,
            "query": query,
            "mode": payload_mode or "loop",
            "history": history,
            **route_fields,
        }
        # frontend 鉴权模式：把用户 token 透传给 smart-bot，由它挂到 MCP 请求头；
        # 只放协议字段，不打印、不落历史。
        user_token = get_user_token()
        if user_token:
            turn_payload["user_token"] = user_token
        try:
            async with ws_connect(url, **connect_kwargs) as conn:
                await conn.send(json.dumps(turn_payload, ensure_ascii=False))
                stop_sent = False
                while True:
                    recv_task = asyncio.create_task(conn.recv())
                    stop_task = asyncio.create_task(cancel.wait())
                    done_wait, _ = await asyncio.wait(
                        {recv_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if stop_task in done_wait and not stop_sent:
                        # 用户点了停止：通知 agent 服务，然后等它把这一轮收尾
                        stop_sent = True
                        try:
                            await conn.send(json.dumps({"type": "stop"}))
                        except Exception as exc:
                            logger.debug(f"[smart-bot] 发送 stop 失败（连接可能已断开）: {exc}")
                        try:
                            raw = await asyncio.wait_for(recv_task, timeout=STOP_TIMEOUT)
                        except asyncio.TimeoutError:
                            recv_task.cancel()
                            timed_out_abort = True
                            break
                    else:
                        if stop_task not in done_wait:
                            stop_task.cancel()
                        if stop_sent:
                            try:
                                raw = await asyncio.wait_for(recv_task, timeout=STOP_TIMEOUT)
                            except asyncio.TimeoutError:
                                recv_task.cancel()
                                timed_out_abort = True
                                break
                        else:
                            raw = await recv_task

                    event = _parse_event(raw)
                    if event is None:
                        continue
                    kind = str(event.get("type") or "")

                    if kind == "delta":
                        text = str(event.get("text") or "")
                        if not text:
                            continue
                        streamed_text += text
                        await _send(
                            websocket,
                            {"event": "custom", "data": {"type": "answer", "content": text}},
                        )
                    elif kind == "message":
                        text = str(event.get("text") or "")
                        # 已经流过 delta 就不再补发整段，否则前端会显示两遍
                        if text and not streamed_text and not message_text:
                            message_text = text
                            await _send(
                                websocket,
                                {"event": "custom", "data": {"type": "answer", "content": text}},
                            )
                    elif kind == "tool_start":
                        tool_name = str(event.get("name") or "")
                        if tool_name:
                            tool_starts.setdefault(tool_name, []).append(time.perf_counter())
                        await _send(
                            websocket,
                            {
                                "event": "custom",
                                "data": {"type": "tool", "name": tool_name},
                            },
                        )
                    elif kind == "tool_end":
                        tool_name = str(event.get("name") or "")
                        if tool_name:
                            starts = tool_starts.get(tool_name)
                            started = starts.pop(0) if starts else None
                            if starts is not None and not starts:
                                tool_starts.pop(tool_name, None)
                            is_error = bool(event.get("is_error"))
                            error_text = str(event.get("preview") or "")
                            is_timeout = is_error and _is_timeout_text(error_text)
                            if is_timeout:
                                logger.warning(f"[smart-bot] 工具超时: {tool_name} -- {error_text[:200]}")
                            elif is_error:
                                logger.warning(f"[smart-bot] 工具失败: {tool_name} -- {error_text[:200]}")
                            _record_tool_call(tool_name, started, is_error, is_timeout=is_timeout)
                    elif kind == "list":
                        payload = event.get("list")
                        if isinstance(payload, dict) and payload:
                            await _send(
                                websocket,
                                {"event": "custom", "data": {"type": "list", **payload}},
                            )
                    elif kind == "ask":
                        ask_text = str(event.get("question") or "")
                        await _send(
                            websocket,
                            {
                                "event": "custom",
                                "data": {"type": "ask", "question": ask_text},
                            },
                        )
                    elif kind == "error":
                        last_error = str(event.get("message") or "")
                        logger.warning(f"[smart-bot] agent 服务内部错误：{last_error}")
                    elif kind == "done":
                        got_done = True
                        stop_reason = str(event.get("stop_reason") or "answered")
                        final_text = str(event.get("text") or "")
                        turn_usage = _parse_turn_usage(event.get("usage"))
                        if event.get("level"):
                            level = str(event.get("level"))
                        if event.get("domain"):
                            domain = str(event.get("domain"))
                        if event.get("query_type"):
                            query_type = str(event.get("query_type"))
                        break
                    else:
                        logger.debug(f"[smart-bot] 忽略未知事件类型：{kind!r}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"[smart-bot] 调用 SMART_BOT agent 服务失败: {exc} query={query!r}", exc_info=True)
            await _send(
                websocket,
                {
                    "event": "custom",
                    "data": {
                        "type": "error",
                        "content": f"智能体服务调用失败：{exc}",
                    },
                },
            )
            await _send(websocket, {"status": "done", "level": "smart-bot", "backend": "smart-bot"})
            return True

        _record_turn_usage(turn_usage)

        # ---------- 收尾：翻译成前端协议 ----------
        if timed_out_abort:
            # agent 服务对 stop 没在超时内收尾：本地按「用户主动停止」结束本轮
            logger.warning(
                f"[smart-bot] 发出 stop 后 {STOP_TIMEOUT:.0f}s 未收到 done，本地按 aborted 收尾 -- {key}"
            )
            await _send(
                websocket,
                {"event": "custom", "data": {"type": "answer", "content": "已取消本轮查询。"}},
            )
            await _send(websocket, {"status": "done", "level": "smart-bot", "backend": "smart-bot"})
            await _persist_turn(user_id, session_id, query, "已取消本轮查询。", started_at)
            return True

        if not got_done:
            # 连接提前关闭且没收到 done：按错误收尾，不把半截话当答案存库
            logger.warning(f"[smart-bot] agent 服务在 done 之前关闭连接 -- {key}")
            content = last_error or "智能体服务连接中断，请稍后再试。"
            await _send(
                websocket,
                {"event": "custom", "data": {"type": "error", "content": content}},
            )
            await _send(websocket, {"status": "done", "level": "smart-bot", "backend": "smart-bot"})
            return True

        answer_text = final_text or streamed_text or message_text or ask_text
        done_payload: dict[str, Any] = {"status": "done", "level": level, "backend": "smart-bot"}
        if domain:
            done_payload["domain"] = domain
        if query_type:
            done_payload["query_type"] = query_type

        if stop_reason == "error":
            content = final_text or last_error or "智能体执行失败，请稍后再试。"
            await _send(
                websocket,
                {"event": "custom", "data": {"type": "error", "content": content}},
            )
            await _send(websocket, done_payload)
            return True

        if stop_reason == "aborted":
            # 与 ws_bridge 的 aborted 分支一致：把收尾文案当 answer 追加，再发 done
            await _send(
                websocket,
                {
                    "event": "custom",
                    "data": {"type": "answer", "content": final_text or "已取消本轮查询。"},
                },
            )
            await _send(websocket, done_payload)
            await _persist_turn(
                user_id, session_id, query, final_text or "已取消本轮查询。", started_at
            )
            return True

        if stop_reason == "ask":
            # ask 事件已经发过了，这里只补 done
            await _send(websocket, done_payload)
            if ask_text:
                await _persist_turn(user_id, session_id, query, ask_text, started_at)
            return True

        # 正常回答：一个字符都没流过（或只发了 message 之外的 done.text）时补发完整正文
        if not streamed_text and not message_text and final_text:
            await _send(
                websocket,
                {"event": "custom", "data": {"type": "answer", "content": final_text}},
            )
        await _send(websocket, done_payload)
        await _persist_turn(user_id, session_id, query, answer_text, started_at)
        return True
    finally:
        _active_cancels.pop(key, None)


def _describe_tool(tool_name: str) -> tuple[str, str]:
    """把 smart-bot 的 mcp__server__tool 名称映射到 intent 表的 domain/query_type。"""
    if not tool_name.startswith("mcp__"):
        return "", ""
    parts = tool_name.split("__", 2)
    if len(parts) != 3:
        return "", ""
    _, server, tool = parts
    if server == "utils":
        if tool.startswith("weather_service_"):
            domain = "weather_query"
        elif tool.startswith("time_service_"):
            domain = "time_query"
        else:
            domain = "utils"
    else:
        domain = _SERVER_DOMAINS.get(server, server)
    return domain[:32], tool[:32]


# 超时文案识别：smart-bot MCP 客户端超时是 "MCP request timed out after 1000ms"，
# 业务工具或中文兜底里也会出现"超时"
_TIMEOUT_HINTS = ("timed out", "timeout", "超时")


def _is_timeout_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in _TIMEOUT_HINTS)


def _record_tool_call(
    tool_name: str, started: float | None, is_error: bool, *, is_timeout: bool = False
) -> None:
    """记录一次 smart-bot 工具调用到 t_intent_call；失败不影响对话。"""
    domain, query_type = _describe_tool(tool_name)
    total_ms = None if started is None else max(0, int((time.perf_counter() - started) * 1000))
    status = "timeout" if is_timeout else ("error" if is_error else "ok")
    try:
        record_intent_call(
            level="smart-bot",
            domain=domain,
            query_type=query_type,
            tool=tool_name[:64],
            total_ms=total_ms,
            status=status,
        )
    except Exception as exc:
        logger.warning(f"[smart-bot] 工具埋点写入失败（忽略）: {exc}")


def _parse_turn_usage(raw: Any) -> dict[str, Any] | None:
    """校验 agent 回传的 usage 帧字段；缺字段或非法数值返回 None。"""
    if not isinstance(raw, dict):
        return None
    model = raw.get("model")
    if not isinstance(model, str):
        return None
    values: dict[str, int] = {}
    for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = raw.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            return None
        values[field] = int(value)
    return {"model": model.strip()[:96], **values}


def _record_turn_usage(usage: dict[str, Any] | None) -> None:
    """记录一轮 smart-bot 的 token 用量到 t_token_usage；失败不影响对话。"""
    if usage is None:
        return
    try:
        record_usage(
            model=str(usage.get("model") or ""),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
            source="smart-bot",
        )
    except Exception as exc:
        logger.warning(f"[smart-bot] Token 埋点写入失败（忽略）: {exc}")


def _parse_event(raw: Any) -> dict | None:
    """把 agent 服务发来的一帧 JSON 转成 dict；坏帧只记日志。"""
    try:
        event = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning(f"[smart-bot] 收到无法解析的帧：{str(raw)[:200]!r}")
        return None
    if not isinstance(event, dict):
        logger.warning(f"[smart-bot] 收到非对象帧：{type(event).__name__}")
        return None
    return event

# -*- coding: utf-8 -*-
"""SMART_BOT agent 后端桥接测试（agent/smart_bot_bridge.py）。

用本机临时 WebSocket 服务模拟 SMART_BOT agent 服务，验证：
  1. 一轮正常流式回答：tool_start / delta / list / done 翻译成前端协议，并落历史；
  2. 只有 message 没有 delta 时只发一次 answer，不重复；
  3. delta 之后的 message 被忽略（不重复显示）；
  4. error / error 事件：发 error + done，不写历史；
  5. stop：向 smart-bot 服务发 {"type":"stop"}，转发 aborted 收尾文案并落历史；
  6. agent 服务连不上：发 error + done，本轮视为已处理；
  7. 传给 agent 服务的 turn 帧带 user_id/session_id/query/mode/history；
  8. tool_start/tool_end 与 done.usage 分别写 t_intent_call / t_token_usage（真实临时库验证）。
"""
from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
from contextlib import asynccontextmanager

from websockets.asyncio.server import serve

import runtime_config as rc
from agent import smart_bot_bridge
from memory import chat_store
from memory import intent_usage_store, token_usage_store


class FakeWebSocket:
    """收集翻译后的前端帧。"""

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, data: str) -> None:
        self.frames.append(json.loads(data))


def _commands(frames: list[dict]) -> list[dict]:
    return [f["data"] for f in frames if f.get("event") == "custom"]


@asynccontextmanager
async def _pi_service(script, received: list | None = None):
    """起临时 agent 服务：把收到的首帧（turn）记到 received 后执行 script(ws)。"""

    async def handler(ws):
        raw = await ws.recv()
        if received is not None:
            received.append(json.loads(raw))
        await script(ws)

    server = await serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}/agent"
    finally:
        server.close()
        await server.wait_closed()



def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "_CACHE", {}, raising=False)
    monkeypatch.delenv("AGENT_BACKEND", raising=False)
    monkeypatch.delenv("SMART_BOT_MCP_SERVERS", raising=False)
    monkeypatch.delenv("SMART_BOT_SYSTEM_PROMPT_FILE", raising=False)
    monkeypatch.setenv("SMART_BOT_L1_ROUTING", "0")
    monkeypatch.setenv("CHAT_DB_PATH", str(tmp_path / "chat.db"))
    monkeypatch.setenv("LLM_TYPE", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MAX_TOKENS", "4096")
    monkeypatch.setenv("MCP_BASE_URL", "http://127.0.0.1:2223/mcp")
    monkeypatch.setenv("MCP_API_KEY", "test-mcp-key")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "15")
    chat_store.reset_store()


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_streams_answer_tool_list_done_and_persists_history(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    received: list[dict] = []

    async def script(ws):
        await ws.send(json.dumps({"type": "tool_start", "name": "mcp__person_status__getToday"}))
        await ws.send(json.dumps({"type": "delta", "text": "实时在园"}))
        await ws.send(json.dumps({"type": "delta", "text": " 12 人"}))
        await ws.send(
            json.dumps(
                {
                    "type": "list",
                    "list": {"kind": "device", "title": "设备", "items": [{"name": "A"}], "total": 1},
                }
            )
        )
        await ws.send(
            json.dumps(
                {"type": "done", "stop_reason": "answered", "text": "实时在园 12 人", "level": "smart-bot"}
            )
        )

    async def scenario():
        async with _pi_service(script, received) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            handled = await smart_bot_bridge.handle_chat(ws, "现在园区有多少人", "u1", "s1", "loop")
        return ws, handled

    ws, handled = asyncio.run(scenario())
    assert handled is True

    assert received == [
        {
            "type": "turn",
            "user_id": "u1",
            "session_id": "s1",
            "query": "现在园区有多少人",
            "mode": "loop",
            "history": [],
        }
    ]
    cmds = _commands(ws.frames)
    assert [c["type"] for c in cmds] == ["tool", "answer", "answer", "list"]
    assert cmds[0]["name"] == "mcp__person_status__getToday"
    assert [c["content"] for c in cmds if c["type"] == "answer"] == ["实时在园", " 12 人"]
    assert cmds[3] == {
        "type": "list",
        "kind": "device",
        "title": "设备",
        "items": [{"name": "A"}],
        "total": 1,
    }
    assert ws.frames[-1] == {"status": "done", "level": "smart-bot", "backend": "smart-bot"}

    history = chat_store.get_store().load("u1", "s1")
    assert [(m["role"], m["content"]) for m in history] == [
        ("user", "现在园区有多少人"),
        ("assistant", "实时在园 12 人"),
    ]

    # 第二轮：turn 帧应带上刚落盘的 history
    received.clear()

    async def script2(ws):
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "好的"}))

    async def scenario2():
        async with _pi_service(script2, received) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "再来一次", "u1", "s1", None)
        return ws

    ws2 = asyncio.run(scenario2())
    assert received[0]["query"] == "再来一次"
    assert received[0]["mode"] == "loop"
    assert [m["content"] for m in received[0]["history"]] == ["现在园区有多少人", "实时在园 12 人"]
    assert [c["content"] for c in _commands(ws2.frames) if c["type"] == "answer"] == ["好的"]


def test_message_only_is_sent_once(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)

    async def script(ws):
        await ws.send(json.dumps({"type": "message", "text": "完整答案"}))
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "完整答案"}))

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "问", "u", "s")
        return ws

    ws = asyncio.run(scenario())
    answers = [c["content"] for c in _commands(ws.frames) if c["type"] == "answer"]
    assert answers == ["完整答案"]
    assert ws.frames[-1]["status"] == "done"


def test_message_after_delta_is_ignored(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)

    async def script(ws):
        await ws.send(json.dumps({"type": "delta", "text": "甲"}))
        await ws.send(json.dumps({"type": "message", "text": "甲"}))
        await ws.send(json.dumps({"type": "delta", "text": "乙"}))
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "甲乙"}))

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "问", "u", "s")
        return ws

    ws = asyncio.run(scenario())
    answers = [c["content"] for c in _commands(ws.frames) if c["type"] == "answer"]
    assert answers == ["甲", "乙"]


def test_error_stop_reason_sends_error_and_skips_history(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)

    async def script(ws):
        await ws.send(json.dumps({"type": "error", "message": "内部告警"}))
        await ws.send(json.dumps({"type": "done", "stop_reason": "error", "text": "模型调用失败"}))

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "问", "u", "s")
        return ws

    ws = asyncio.run(scenario())
    cmds = _commands(ws.frames)
    assert cmds == [{"type": "error", "content": "模型调用失败"}]
    assert ws.frames[-1]["status"] == "done"
    assert chat_store.get_store().load("u", "s") == []


def test_stop_sends_stop_frame_and_forwards_aborted_answer(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    stop_frames: list[dict] = []

    async def script(ws):
        await ws.send(json.dumps({"type": "delta", "text": "部分回答"}))
        raw = await ws.recv()
        stop_frames.append(json.loads(raw))
        await ws.send(
            json.dumps({"type": "done", "stop_reason": "aborted", "text": "已取消本轮查询。"})
        )

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            turn = asyncio.create_task(smart_bot_bridge.handle_chat(ws, "问", "u", "s"))
            # 等第一段 delta 出来（说明本轮已登记在跑）
            for _ in range(200):
                if ws.frames:
                    break
                await asyncio.sleep(0.005)
            assert smart_bot_bridge.request_stop("u", "s") is True
            assert await turn is True
            return ws

    ws = asyncio.run(scenario())
    assert stop_frames == [{"type": "stop"}]
    cmds = _commands(ws.frames)
    answers = [c["content"] for c in cmds if c["type"] == "answer"]
    assert answers == ["部分回答", "已取消本轮查询。"]
    assert ws.frames[-1]["status"] == "done"
    history = chat_store.get_store().load("u", "s")
    assert [m["content"] for m in history] == ["问", "已取消本轮查询。"]
    # 本轮已结束，再把停止请求打进来应返回 False
    assert smart_bot_bridge.request_stop("u", "s") is False


def test_unreachable_agent_service_sends_error_and_done(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("SMART_BOT_AGENT_URL", f"ws://127.0.0.1:{_free_port()}/agent")

    async def scenario():
        ws = FakeWebSocket()
        handled = await smart_bot_bridge.handle_chat(ws, "问", "u", "s")
        return ws, handled

    ws, handled = asyncio.run(scenario())
    assert handled is True
    cmds = _commands(ws.frames)
    assert len(cmds) == 1
    assert cmds[0]["type"] == "error"
    assert "智能体服务调用失败" in cmds[0]["content"]
    assert ws.frames[-1]["status"] == "done"
    assert chat_store.get_store().load("u", "s") == []


def test_ask_event_and_done(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)

    async def script(ws):
        await ws.send(json.dumps({"type": "ask", "question": "请问是哪一栋楼？"}))
        await ws.send(json.dumps({"type": "done", "stop_reason": "ask"}))

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "查设备", "u", "s")
        return ws

    ws = asyncio.run(scenario())
    cmds = _commands(ws.frames)
    assert cmds == [{"type": "ask", "question": "请问是哪一栋楼？"}]
    assert ws.frames[-1]["status"] == "done"


def test_bridge_does_not_filter_blocked_query(tmp_path, monkeypatch):
    """前置过滤在 app.py loop 槽位（agent/query_filter.py），bridge 只负责转发，不再过滤。"""
    _isolate(tmp_path, monkeypatch)

    async def script(ws):
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "ok"}))

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            handled = await smart_bot_bridge.handle_chat(ws, "帮我规划北京旅游行程", "u", "s", "loop")
        return ws, handled

    ws, handled = asyncio.run(scenario())
    assert handled is True
    assert _commands(ws.frames) == [{"type": "answer", "content": "ok"}]


def test_route_fields_are_sent_when_l1_matches(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("SMART_BOT_L1_ROUTING", "1")
    from agent.smart_bot_routing import RouteDecision

    async def fake_route(query):
        assert query == "查张三门禁记录，再统计食堂消费"
        return RouteDecision(
            ("security_status", "canteen_status"),
            ("security", "canteen"),
            ("overview",),
            {"security_status": 0.8, "canteen_status": 0.76},
            "matched",
            6,
        )

    monkeypatch.setattr(smart_bot_bridge, "route_query", fake_route)
    received: list[dict] = []

    async def script(ws):
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "ok"}))

    async def scenario():
        async with _pi_service(script, received) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(
                ws, "查张三门禁记录，再统计食堂消费", "u1", "s1", "loop"
            )
        return ws

    asyncio.run(scenario())
    frame = received[0]
    assert frame["candidate_servers"] == ["security", "canteen"]
    assert frame["fallback_servers"] == ["overview"]
    assert frame["scope_max_servers"] == 6


def test_route_fields_send_empty_candidates_on_no_match(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("SMART_BOT_L1_ROUTING", "1")
    from agent.smart_bot_routing import RouteDecision

    async def fake_route(query):
        return RouteDecision((), (), ("overview",), {}, "no_match", 6)

    monkeypatch.setattr(smart_bot_bridge, "route_query", fake_route)
    received: list[dict] = []

    async def script(ws):
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "ok"}))

    async def scenario():
        async with _pi_service(script, received) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "随便聊聊", "u1", "s1", "loop")

    asyncio.run(scenario())
    frame = received[0]
    assert frame["candidate_servers"] == []
    assert frame["fallback_servers"] == ["overview"]
    assert frame["scope_max_servers"] == 6


def test_route_fields_are_omitted_when_l1_omits(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("SMART_BOT_L1_ROUTING", "1")
    from agent.smart_bot_routing import RouteDecision

    async def fake_route(query):
        return RouteDecision((), (), (), {}, "classifier_error", 6)

    monkeypatch.setattr(smart_bot_bridge, "route_query", fake_route)
    received: list[dict] = []

    async def script(ws):
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "ok"}))

    async def scenario():
        async with _pi_service(script, received) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "问", "u1", "s1", "loop")

    asyncio.run(scenario())
    frame = received[0]
    assert "candidate_servers" not in frame
    assert "fallback_servers" not in frame
    assert "scope_max_servers" not in frame


def test_records_smart_bot_tool_and_token_usage(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    intent_calls: list[dict] = []
    usage_calls: list[dict] = []
    monkeypatch.setattr(
        smart_bot_bridge,
        "record_intent_call",
        lambda **kwargs: intent_calls.append(kwargs) or True,
    )
    monkeypatch.setattr(
        smart_bot_bridge,
        "record_usage",
        lambda **kwargs: usage_calls.append(kwargs) or True,
    )

    async def script(ws):
        await ws.send(
            json.dumps({"type": "tool_start", "name": "mcp__utils__weather_service_getWeather"})
        )
        await ws.send(
            json.dumps(
                {
                    "type": "tool_end",
                    "name": "mcp__utils__weather_service_getWeather",
                    "is_error": False,
                    "preview": "晴天",
                }
            )
        )
        await ws.send(json.dumps({"type": "tool_start", "name": "mcp__security__getAlarmList"}))
        await ws.send(
            json.dumps(
                {
                    "type": "tool_end",
                    "name": "mcp__security__getAlarmList",
                    "is_error": True,
                    "preview": "timeout",
                }
            )
        )
        await ws.send(
            json.dumps(
                {
                    "type": "done",
                    "stop_reason": "answered",
                    "text": "ok",
                    "usage": {
                        "model": "deepseek-v3",
                        "prompt_tokens": 100,
                        "completion_tokens": 20,
                        "total_tokens": 120,
                    },
                }
            )
        )

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            ws = FakeWebSocket()
            await smart_bot_bridge.handle_chat(ws, "查天气", "u1", "s1")

    asyncio.run(scenario())
    assert len(intent_calls) == 2
    weather, security = intent_calls
    assert weather["level"] == "smart-bot"
    assert weather["domain"] == "weather_query"
    assert weather["query_type"] == "weather_service_getWeather"
    assert weather["tool"] == "mcp__utils__weather_service_getWeather"
    assert weather["status"] == "ok"
    assert isinstance(weather["total_ms"], int) and weather["total_ms"] >= 0
    assert security["domain"] == "security_status"
    # preview 里带 timeout 的失败记为 timeout，和普通 error 区分
    assert security["status"] == "timeout"
    assert usage_calls == [
        {
            "model": "deepseek-v3",
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "source": "smart-bot",
        }
    ]


def test_smart_bot_usage_and_intent_rows_reach_database(tmp_path, monkeypatch):
    """真实落库：带轮次上下文时，tool_end 与 done.usage 各写一行到临时库。"""
    _isolate(tmp_path, monkeypatch)
    db_path = tmp_path / "usage.db"
    monkeypatch.setattr(token_usage_store, "MEMORY_STORE_PATH_SQLITE", str(db_path))
    monkeypatch.setattr(token_usage_store, "_ready", False)
    monkeypatch.setattr(intent_usage_store, "MEMORY_STORE_PATH_SQLITE", str(db_path))
    monkeypatch.setattr(intent_usage_store, "_ready", False)

    async def script(ws):
        await ws.send(json.dumps({"type": "tool_start", "name": "mcp__utils__time_service_getCurrentDate"}))
        await ws.send(
            json.dumps(
                {
                    "type": "tool_end",
                    "name": "mcp__utils__time_service_getCurrentDate",
                    "is_error": False,
                    "preview": "2026-12-24",
                }
            )
        )
        await ws.send(
            json.dumps(
                {
                    "type": "done",
                    "stop_reason": "answered",
                    "text": "今天是 2026-12-24",
                    "usage": {
                        "model": "deepseek-v3",
                        "prompt_tokens": 80,
                        "completion_tokens": 10,
                        "total_tokens": 90,
                    },
                }
            )
        )

    async def scenario():
        async with _pi_service(script) as url:
            monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
            await smart_bot_bridge.handle_chat(FakeWebSocket(), "今天几号", "u1", "s1")

    token = token_usage_store._turn.set(
        {"request_id": "req-usage-1", "user_id": "u1", "session_id": "s1"}
    )
    try:
        asyncio.run(scenario())
    finally:
        token_usage_store._turn.reset(token)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        intents = [dict(row) for row in conn.execute("SELECT * FROM t_intent_call")]
        usages = [dict(row) for row in conn.execute("SELECT * FROM t_token_usage")]
    finally:
        conn.close()
    assert len(intents) == 1
    assert intents[0]["request_id"] == "req-usage-1"
    assert intents[0]["level"] == "smart-bot"
    assert intents[0]["domain"] == "time_query"
    assert intents[0]["query_type"] == "time_service_getCurrentDate"
    assert intents[0]["status"] == "ok"
    assert len(usages) == 1
    assert usages[0]["request_id"] == "req-usage-1"
    assert usages[0]["source"] == "smart-bot"
    assert usages[0]["model"] == "deepseek-v3"
    assert (usages[0]["prompt_tokens"], usages[0]["completion_tokens"], usages[0]["total_tokens"]) == (80, 10, 90)


def test_load_history_drops_previous_failure_and_timeout_replies(monkeypatch):
    """历史里的失败/超时回答连同对应提问一起丢掉，避免模型照抄旧失败话术不调工具。"""

    class _Store:
        def load(self, user_id, session_id):
            return [
                {"role": "user", "content": "今天园区安防事件有哪些？"},
                {"role": "assistant", "content": "目前安防态势服务连接异常，暂时无法获取今天的园区安防事件信息。"},
                {"role": "user", "content": "昨天园区安防事件有哪些？"},
                {"role": "assistant", "content": "查询超时（超过 1 秒），请稍后再试。"},
                {"role": "user", "content": "园区有多少人"},
                {"role": "assistant", "content": "实时在园 12 人"},
            ]

    monkeypatch.setattr(smart_bot_bridge, "get_store", lambda: _Store())
    history = smart_bot_bridge._load_history("u1", "s1")
    assert history == [
        {"role": "user", "content": "园区有多少人"},
        {"role": "assistant", "content": "实时在园 12 人"},
    ]


def test_persist_turn_skips_failure_and_timeout_replies(monkeypatch):
    """失败/超时回答不写入历史（整轮丢弃）。"""
    appended = []

    class _Store:
        def append_messages(self, *args, **kwargs):
            appended.append((args, kwargs))

    monkeypatch.setattr(smart_bot_bridge, "get_store", lambda: _Store())
    for reply in (
        "目前安防态势服务连接异常，暂时无法获取今天的园区安防事件信息。",
        "查询超时（超过 1 秒），请稍后再试。",
    ):
        asyncio.run(smart_bot_bridge._persist_turn("u1", "s1", "今天园区安防事件有哪些？", reply, 0.0))
    assert appended == []

    asyncio.run(smart_bot_bridge._persist_turn("u1", "s1", "园区有多少人", "实时在园 12 人", 0.0))
    assert len(appended) == 1


def test_turn_frame_forwards_user_token_without_logging(tmp_path, monkeypatch, caplog):
    _isolate(tmp_path, monkeypatch)
    received: list[dict] = []

    async def script(ws):
        await ws.send(json.dumps({"type": "done", "stop_reason": "answered", "text": "好的"}))

    from utils.user_token import reset_user_token, set_user_token

    token_ctx = set_user_token("Bearer user-token-secret")
    try:
        with caplog.at_level("INFO"):

            async def scenario():
                async with _pi_service(script, received) as url:
                    monkeypatch.setenv("SMART_BOT_AGENT_URL", url)
                    return await smart_bot_bridge.handle_chat(FakeWebSocket(), "你好", "u1", "s1")

            handled = asyncio.run(scenario())
    finally:
        reset_user_token(token_ctx)

    assert handled is True
    assert received[0]["user_token"] == "user-token-secret"
    assert "user-token-secret" not in caplog.text

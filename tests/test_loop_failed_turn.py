# -*- coding: utf-8 -*-
"""失败轮次不进对话历史。

背景：`chat_history.db` 里曾留下 "模型调用失败：Request timed out."、
"设备列表查询失败：调用设备查询接口超时" 这类文本 —— 它们是在 `stop_reason`
为 `answered`（L1 工具报错）或 `error`（模型失败）时被正常落盘的。下一轮
`restore_history()` 把它们当既有对话喂给模型，模型会顺着错误话术继续编。

`PipelineResult.failed` 就是给这种轮次打的标记：pipeline 判定，ws_bridge
据此把内存 history 截回本轮开始、并且不写盘。

覆盖：
  1. L1 工具报错 → failed=True，但 stop_reason 仍是 answered（前端展示不变）
  2. L1 正常 → failed=False
  3. L2 模型失败 / 步数用尽 / loop 未启用 → failed=True
  4. L2 用户主动停止 → failed=False（半截回答接着聊有意义）
  5. ws_bridge：failed 轮不写盘、内存 history 不增长
  6. ws_bridge：正常轮仍然写盘
"""
import asyncio
import json
from types import SimpleNamespace as NS

from agent.loop import ChatPipeline, Session, ToolOutcome
from agent.loop import pipeline as pipeline_mod
from agent.loop import ws_bridge
from agent.loop.pipeline import PipelineResult
from agent.loop.router import RoutePlan
from memory import chat_store


# ============================================================
# 假件
# ============================================================
class _Router:
    def __init__(self, plan=None):
        self.plan = plan

    async def route(self, query, pending=None):
        return self.plan


class _Executor:
    def __init__(self, outcome):
        self.outcome = outcome

    async def execute(self, tool, args=None):
        return self.outcome


class _Composer:
    async def compose(self, query, tool_text, history=None, on_delta=None):
        return f"回答：{tool_text}"


class _Loop:
    def __init__(self, stop_reason="answered", text="这是 L2 的回答"):
        self.stop_reason = stop_reason
        self.text = text

    async def run(self, query, history=None, cancel=None, on_event=None):
        return NS(stop_reason=self.stop_reason, text=self.text, tool_calls=[])


def _l1_plan() -> RoutePlan:
    return RoutePlan(
        level="L1",
        domain="device",
        tool="device_query",
        args={"floor": "5"},
        missing=[],
        query_type="device_list",
    )


def _pipeline(monkeypatch, *, outcome=None, plan=None, loop_agent=None) -> ChatPipeline:
    # 埋点会写库，与本测试无关，直接摘掉
    monkeypatch.setattr(pipeline_mod, "record_intent_call", lambda **kw: None)
    return ChatPipeline(
        router=_Router(plan),
        executor=_Executor(outcome or ToolOutcome("ok")),
        composer=_Composer(),
        loop_agent=loop_agent,
    )


def _handle(pipeline, query="5楼有哪些设备", session=None) -> PipelineResult:
    session = session or Session(user_id="u", session_id="s")
    return asyncio.run(pipeline.handle(query, session))


# ============================================================
# 1. L1 工具报错
# ============================================================
def test_l1_tool_error_marks_failed(monkeypatch):
    outcome = ToolOutcome("设备列表查询失败：调用设备查询接口超时", is_error=True)
    result = _handle(_pipeline(monkeypatch, outcome=outcome, plan=_l1_plan()))

    assert result.failed is True
    # stop_reason 保持 answered：前端照样按普通回答渲染，只是不进历史
    assert result.stop_reason == "answered"


def test_l1_success_is_not_failed(monkeypatch):
    outcome = ToolOutcome("5 楼共 14 台设备")
    result = _handle(_pipeline(monkeypatch, outcome=outcome, plan=_l1_plan()))

    assert result.failed is False
    assert result.stop_reason == "answered"


# ============================================================
# 2. L2 各种收尾
# ============================================================
def test_l2_error_marks_failed(monkeypatch):
    loop = _Loop(stop_reason="error", text="模型调用失败：Request timed out.")
    result = _handle(_pipeline(monkeypatch, loop_agent=loop), query="帮我查一下")

    assert result.failed is True
    assert result.stop_reason == "error"


def test_l2_max_steps_marks_failed(monkeypatch):
    loop = _Loop(stop_reason="max_steps", text="已达到最大步数")
    result = _handle(_pipeline(monkeypatch, loop_agent=loop), query="帮我查一下")

    assert result.failed is True


def test_l2_aborted_is_not_failed(monkeypatch):
    loop = _Loop(stop_reason="aborted", text="已停止")
    result = _handle(_pipeline(monkeypatch, loop_agent=loop), query="帮我查一下")

    # 用户主动停：那半截回答接着聊是有意义的上下文
    assert result.failed is False


def test_l2_unavailable_marks_failed(monkeypatch):
    result = _handle(_pipeline(monkeypatch, loop_agent=None), query="帮我查一下")

    assert result.stop_reason == "loop_unavailable"
    assert result.failed is True


# ============================================================
# 3. to_dict
# ============================================================
def test_to_dict_exposes_failed_flag():
    assert PipelineResult(text="x", level="L1", stop_reason="answered").to_dict()["failed"] is False
    failed = PipelineResult(text="x", level="L1", stop_reason="error", failed=True)
    assert failed.to_dict()["failed"] is True


# ============================================================
# 4. ws_bridge：失败轮不写盘、也不留在内存 history
# ============================================================
class _FakeWebSocket:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


class _FakePipeline:
    """模拟真实 pipeline：先把本轮写进 session.history，再返回结果。"""

    def __init__(self, result):
        self.result = result
        self.sessions = []

    async def handle(self, query, session, cancel=None, on_delta=None, on_event=None):
        session.add_turn(query, self.result.text)
        self.sessions.append(session)
        return self.result


def _wire(monkeypatch, pipeline, tmp_path, name="chat.db"):
    path = str(tmp_path / name)
    monkeypatch.setenv("CHAT_DB_PATH", path)
    chat_store.reset_store()
    monkeypatch.setattr(ws_bridge, "get_pipeline", lambda llm: pipeline)
    ws_bridge.reset_sessions()
    return path


def test_failed_turn_is_not_persisted(tmp_path, monkeypatch):
    result = PipelineResult(
        text="模型调用失败：Request timed out.",
        level="L2",
        stop_reason="error",
        failed=True,
    )
    fake = _FakePipeline(result)
    path = _wire(monkeypatch, fake, tmp_path)

    ws = _FakeWebSocket()
    asyncio.run(ws_bridge.handle_chat(ws, "帮我查一下", "u", "s", llm=None))

    session = fake.sessions[0]
    assert session.history == []                       # 内存也截回去了
    assert chat_store.get_store().load("u", "s") == []  # 库里没有
    assert chat_store.get_store().count_messages("u", "s") == 0


def test_failed_turn_keeps_earlier_history(tmp_path, monkeypatch):
    result = PipelineResult(
        text="设备列表查询失败：超时", level="L1", stop_reason="answered", failed=True
    )
    fake = _FakePipeline(result)
    _wire(monkeypatch, fake, tmp_path)

    session = Session(user_id="u", session_id="s")
    session.add_turn("之前的提问", "之前的回答")

    ws = _FakeWebSocket()
    asyncio.run(ws_bridge.handle_chat(ws, "5楼有哪些设备", "u", "s", llm=None))

    # 只截本轮，历史里已有的两条不受影响
    assert [m["content"] for m in session.history] == ["之前的提问", "之前的回答"]


def test_successful_turn_is_persisted(tmp_path, monkeypatch):
    result = PipelineResult(text="5 楼共 14 台设备", level="L1", stop_reason="answered")
    fake = _FakePipeline(result)
    _wire(monkeypatch, fake, tmp_path)

    ws = _FakeWebSocket()
    asyncio.run(ws_bridge.handle_chat(ws, "5楼有哪些设备", "u", "s", llm=None))

    loaded = chat_store.get_store().load("u", "s")
    assert [m["content"] for m in loaded] == ["5楼有哪些设备", "5 楼共 14 台设备"]

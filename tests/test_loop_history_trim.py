# -*- coding: utf-8 -*-
"""历史攒满后落库不能停摆（2026-12-14 生产实测缺陷）。

问题：ws_bridge 原本用 `new_messages = session.history[history_before:]` 取本轮
增量。但 `Session.add_turn` 在 `len(history) > max_history*2` 时会截断，
`len(history)` 不再增长 → 差值恒为空 → **历史满 24 条之后每轮都不再写盘**，
而且没有任何日志（`append_messages` 根本没被调用，所以连"写入失败"都没有）。

生产现场就是这条路：15:56 恢复 22 条 → 16:09 恢复 24 条（满了）→ 之后
16:09 / 16:34×2 全部 answered 也一条没写进 `chat_messages`。

修法：`Session` 自己记录本轮新增（`new_turn`），截断不影响它；ws_bridge 读它
并清空。失败轮按现在的 history 尾部条数撤回。

覆盖：
  1. add_turn 同时写入 new_turn
  2. history 已满时 new_turn 仍然是 2 条（截断不影响）
  3. ws_bridge：历史满的情况下仍然落库
  4. ws_bridge：失败轮把 new_turn 清掉、不落库、history 不被本轮污染
  5. ws_bridge：两轮连续，第二轮不会把第一轮再写一遍（new_turn 用完即清）
"""
import asyncio
import json

from agent.loop import ws_bridge
from agent.loop.pipeline import PipelineResult, Session
from memory import chat_store


def _fill(session: Session, turns: int = 12) -> None:
    """把 history 塞满到上限（12 轮 × 2 条 = 24 条）。"""
    session.history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"历史 {i}"}
        for i in range(turns * 2)
    ]
    session.new_turn.clear()


# ============================================================
# 1. Session.add_turn
# ============================================================
def test_add_turn_records_new_turn():
    session = Session(user_id="u", session_id="s")
    session.add_turn("问题", "回答")

    assert len(session.history) == 2
    assert len(session.new_turn) == 2
    assert session.new_turn[0] == {"role": "user", "content": "问题"}
    assert session.new_turn[1] == {"role": "assistant", "content": "回答"}


def test_new_turn_survives_history_truncation():
    session = Session(user_id="u", session_id="s", max_history=12)
    _fill(session)
    assert len(session.history) == 24

    session.add_turn("新一轮提问", "新一轮回答")

    # history 被截回 24 条（长度没变），但 new_turn 里仍然有本轮这两条
    assert len(session.history) == 24
    assert session.history[-2]["content"] == "新一轮提问"
    assert [m["content"] for m in session.new_turn] == ["新一轮提问", "新一轮回答"]


# ============================================================
# 2. ws_bridge 落库
# ============================================================
class _FakeWebSocket:
    async def send_text(self, text):
        return None


class _FakePipeline:
    """模拟真实 pipeline：add_turn 记本轮，返回给定结果。"""

    def __init__(self, result):
        self.result = result

    async def handle(self, query, session, cancel=None, on_delta=None, on_event=None):
        session.add_turn(query, self.result.text)
        return self.result


def _wire(monkeypatch, pipeline, tmp_path):
    path = str(tmp_path / "chat.db")
    monkeypatch.setenv("CHAT_DB_PATH", path)
    chat_store.reset_store()
    monkeypatch.setattr(ws_bridge, "get_pipeline", lambda llm: pipeline)
    ws_bridge.reset_sessions()
    return chat_store.get_store()


def test_persist_still_works_when_history_is_full(tmp_path, monkeypatch):
    result = PipelineResult(text="这是新回答", level="L1", stop_reason="answered")
    store = _wire(monkeypatch, _FakePipeline(result), tmp_path)

    session = ws_bridge.get_session("u", "s")
    _fill(session)

    asyncio.run(ws_bridge.handle_chat(_FakeWebSocket(), "新的提问", "u", "s", llm=None))

    loaded = store.load("u", "s")
    assert [m["content"] for m in loaded] == ["新的提问", "这是新回答"]


def test_failed_turn_clears_new_turn_and_history(tmp_path, monkeypatch):
    result = PipelineResult(
        text="模型调用失败：Request timed out.",
        level="L2",
        stop_reason="error",
        failed=True,
    )
    store = _wire(monkeypatch, _FakePipeline(result), tmp_path)

    session = ws_bridge.get_session("u", "s")
    _fill(session)
    before = [m["content"] for m in session.history]

    asyncio.run(ws_bridge.handle_chat(_FakeWebSocket(), "新的提问", "u", "s", llm=None))

    assert session.new_turn == []
    # 本轮那两条被撤回；由于 add_turn 先截断过，最老的两条也已经挤掉，
    # 所以剩下的是 before 去掉头两条（长度 22）—— 本轮内容不在里面
    contents = [m["content"] for m in session.history]
    assert "新的提问" not in contents
    assert "模型调用失败：Request timed out." not in contents
    assert contents == before[2:]
    assert store.load("u", "s") == []


def test_new_turn_is_cleared_between_turns(tmp_path, monkeypatch):
    result = PipelineResult(text="回答", level="L1", stop_reason="answered")
    store = _wire(monkeypatch, _FakePipeline(result), tmp_path)

    ws = _FakeWebSocket()
    asyncio.run(ws_bridge.handle_chat(ws, "问题一", "u", "s", llm=None))
    asyncio.run(ws_bridge.handle_chat(ws, "问题二", "u", "s", llm=None))

    loaded = [m["content"] for m in store.load("u", "s")]
    # 两轮共 4 条，第一轮没有被重复写
    assert loaded == ["问题一", "回答", "问题二", "回答"]

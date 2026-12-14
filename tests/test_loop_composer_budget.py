# -*- coding: utf-8 -*-
"""Composer 的 prompt 预算（T14 缺陷③）。

背景：L1 直连把「工具结果 + 24 条 history」原样拼进一条 user message，
原来没有任何长度校验。真正的爆点不是工具结果（域层 govern 已限 2000 行/50KB），
而是 history —— 清单类回答是 passthrough 直出的，原文会进 history，
而 history 只按条数（max_rows=12 轮）限制、不限长度，
`validate.compress_tool_messages` 又只认 role=="tool"，对 history 无效。

这里锁住四件事：按整轮丢、工具结果按行截、只压副本、预算可配。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from agent.loop import DomainSpec, LoopAgent, ToolRegistry
from agent.loop.composer import (
    COMPOSE_SYSTEM,
    DEFAULT_PROMPT_BUDGET,
    Composer,
    _trim_history,
    _trim_tool_text,
    fit_history,
    fit_prompt,
    prompt_budget,
)
def _rounds(n: int, chars: int = 100) -> list[dict]:
    """造 n 轮（2n 条）history。"""
    out: list[dict] = []
    for i in range(n):
        out.append({"role": "user", "content": f"第{i}轮问题"})
        out.append({"role": "assistant", "content": "答" * chars})
    return out


def _chars(messages: list[dict]) -> int:
    return sum(len(str(m.get("content") or "")) for m in messages)


# ============================================================
# 不裁的情形
# ============================================================

def test_short_prompt_is_untouched():
    history = _rounds(2, chars=20)
    tool = "共 14 台设备"
    tool_out, history_out, note = fit_prompt(tool, history, 60_000)
    assert note == ""
    assert tool_out == tool
    assert history_out == history


def test_none_history_and_empty_tool_are_safe():
    tool_out, history_out, note = fit_prompt("", None, 60_000)
    assert tool_out == "" and history_out == [] and note == ""


# ============================================================
# history：按整轮丢，保留最新的
# ============================================================

def test_history_dropped_by_whole_rounds():
    history = _rounds(12, chars=200)          # 24 条，约 2.6k 字符
    kept, dropped, dropped_chars = _trim_history(history, 1_000)
    assert dropped % 2 == 0, "必须按整轮丢，不能删半轮"
    assert dropped > 0 and dropped_chars > 0
    assert _chars(kept) <= 1_000
    # 保留的是最近几轮
    assert kept[-1] == history[-1]
    assert kept[0] == history[dropped]


def test_history_keeps_latest_even_if_first_round_huge():
    history = [
        {"role": "user", "content": "5楼有哪些设备"},
        {"role": "assistant", "content": "设" * 50_000},   # 一条清单原文
        {"role": "user", "content": "那 4 楼呢"},
        {"role": "assistant", "content": "共 8 台"},
    ]
    kept, dropped, _ = _trim_history(history, 1_000)
    assert dropped == 2, "超长的那一轮整轮丢掉"
    assert kept == history[2:]


def test_fit_prompt_reports_history_trim():
    history = _rounds(12, chars=500)
    _, history_out, note = fit_prompt("结果", history, 6_000)
    assert "history 丢最早" in note
    assert len(history_out) < len(history)


# ============================================================
# 工具结果：按行截 + 提示
# ============================================================

def test_tool_text_trimmed_on_line_boundary():
    text = "\n".join(f"设备{i:04d} 5F 监控摄像机 状态启用" for i in range(2_000))
    trimmed, cut = _trim_tool_text(text, 5_000)
    assert cut is True
    assert len(trimmed) <= 5_000
    assert "查询结果已截断" in trimmed
    assert "原始 2000 行" in trimmed
    # 最后一行正文完整（按行切，不留半行）
    body = trimmed.split("\n…[")[0]
    assert body.endswith("状态启用")


def test_tool_text_short_enough_not_trimmed():
    text = "共 14 台"
    out, cut = _trim_tool_text(text, 5_000)
    assert out == text and cut is False


def test_single_huge_line_still_trimmed():
    out, cut = _trim_tool_text("x" * 10_000, 1_000)
    assert cut is True
    assert len(out) <= 1_000


# ============================================================
# 分配：history 先占一半，工具结果拿剩下的
# ============================================================

def test_both_over_budget_stay_within_budget():
    history = _rounds(12, chars=2_000)        # 约 2.4 万字符
    tool = "\n".join(f"设备{i:04d} 5F 监控" for i in range(5_000))
    budget = 20_000
    tool_out, history_out, note = fit_prompt(tool, history, budget)
    total = len(COMPOSE_SYSTEM) + _chars(history_out) + len(tool_out) + len("用户问题：\n\n查询结果：\n")
    assert total <= budget, f"合计 {total} 超过预算 {budget}"
    assert note
    assert len(history_out) < len(history)
    assert len(tool_out) < len(tool)


def test_history_capped_at_half_of_room():
    """history 再大也只吃一半额度，另一半点留给工具结果。"""
    history = _rounds(12, chars=5_000)
    tool = "结果" * 10
    budget = 10_000
    tool_out, history_out, _ = fit_prompt(tool, history, budget)
    room = budget - len(COMPOSE_SYSTEM)
    assert _chars(history_out) <= int(room * 0.5)
    # 工具结果远小于剩余额度，不该被裁
    assert tool_out == tool


# ============================================================
# 只压副本：调用方的 history 不被改
# ============================================================

def test_original_history_is_not_mutated():
    history = _rounds(12, chars=2_000)
    snapshot = [dict(m) for m in history]
    fit_prompt("结果", history, 5_000)
    assert history == snapshot


# ============================================================
# 预算可配
# ============================================================

def test_prompt_budget_default(monkeypatch):
    monkeypatch.delenv("LOOP_PROMPT_BUDGET", raising=False)
    assert prompt_budget() == DEFAULT_PROMPT_BUDGET


def test_prompt_budget_env(monkeypatch):
    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "20000")
    assert prompt_budget() == 20_000


def test_prompt_budget_garbage_falls_back(monkeypatch):
    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "abc")
    assert prompt_budget() == DEFAULT_PROMPT_BUDGET


def test_prompt_budget_floor(monkeypatch):
    """配得过小会被兜到下限，避免把 prompt 压没。"""
    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "10")
    assert prompt_budget() >= 4_000


def test_composer_uses_env_budget(monkeypatch):
    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "5000")
    composer = Composer(client=None, model="x")
    tool = "\n".join(f"设备{i:04d} 5F 监控" for i in range(2_000))
    tool_out, history_out = composer._fit(tool, _rounds(6, chars=500))
    total = len(COMPOSE_SYSTEM) + _chars(history_out) + len(tool_out)
    assert total <= 5_000


def test_messages_keep_order_after_fit():
    """裁剪后 messages 结构不变：system 在最前、user 在最后。"""
    composer = Composer(client=None, model="x", prompt_budget=5_000)
    tool = "\n".join(f"设备{i:04d} 5F 监控" for i in range(1_000))
    tool_out, history_out = composer._fit(tool, _rounds(12, chars=500))
    messages = composer._messages("5楼设备正常吗", tool_out, history_out)
    assert messages[0]["role"] == "system"
    assert messages[-1]["role"] == "user"
    assert "用户问题：5楼设备正常吗" in messages[-1]["content"]
    assert len(messages) == 1 + len(history_out) + 1


@pytest.mark.parametrize("budget", [5_000, 20_000, 60_000])
def test_prompt_never_exceeds_budget(budget):
    history = _rounds(12, chars=3_000)
    tool = "\n".join(f"设备{i:04d} 5F 监控摄像机 状态启用" for i in range(3_000))
    tool_out, history_out, _ = fit_prompt(tool, history, budget)
    total = len(COMPOSE_SYSTEM) + _chars(history_out) + len(tool_out) + 40
    assert total <= budget


# ============================================================
# fit_history：L2 复用的那段（只压 history，返回剩余额度）
# ============================================================

def test_fit_history_returns_remaining_budget():
    history = _rounds(2, chars=20)
    kept, remaining, note = fit_history(history, budget=10_000, reserved=1_000)
    assert note == ""
    assert kept == history
    assert remaining == 10_000 - 1_000 - _chars(history)


def test_fit_history_reserved_hurts_more():
    """reserved 越大（system 越长），history 能留的越少、剩余额度也越小。"""
    history = _rounds(12, chars=1_000)
    kept_small, remaining_small, _ = fit_history(history, budget=10_000, reserved=500)
    kept_big, remaining_big, _ = fit_history(history, budget=10_000, reserved=6_000)
    assert len(kept_big) < len(kept_small)
    assert remaining_big < remaining_small


def test_fit_history_share_controls_split():
    """share 越大，history 能占的额度越多。"""
    history = _rounds(12, chars=1_000)
    kept_half, _, _ = fit_history(history, budget=10_000, reserved=0, share=0.5)
    kept_most, _, _ = fit_history(history, budget=10_000, reserved=0, share=0.9)
    assert _chars(kept_most) >= _chars(kept_half)


def test_fit_history_remaining_has_floor():
    """额度被 system 吃满时 remaining 仍有下限，别让 compress 拿到 0 把结果清空。"""
    _, remaining, _ = fit_history(_rounds(1, chars=10), budget=2_000, reserved=5_000)
    assert remaining >= 500


def test_fit_history_negative_reserved_is_clamped():
    kept, remaining, _ = fit_history(_rounds(1, chars=10), budget=5_000, reserved=-999)
    assert kept and remaining > 0


# ============================================================
# L2：LoopAgent 组装时用同一份预算（history 先裁，剩余给工具消息）
# ============================================================

class _RecordingClient:
    """记录每次请求的 messages；永远返回一条普通回答（不带 tool_calls）。"""

    def __init__(self):
        self.calls: list[dict] = []
        recorder = self

        class _Completions:
            async def create(self, **kwargs):
                recorder.calls.append(kwargs)
                return NS(
                    choices=[
                        NS(
                            message=NS(content="好的", tool_calls=None),
                            finish_reason="stop",
                        )
                    ]
                )

        self.chat = NS(completions=_Completions())


def _make_agent(client, system_chars: int = 2_000, **kwargs) -> LoopAgent:
    registry = ToolRegistry()
    registry.add_domain(DomainSpec(name="demo", description="演示域", tools=[]))
    return LoopAgent(
        client=client,
        model="x",
        registry=registry,
        system_prompt="S" * system_chars,
        stream=False,          # 假 client 不支持流式
        **kwargs,
    )


def test_loop_agent_trims_history_before_calling_model(monkeypatch):
    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "8000")
    client = _RecordingClient()
    agent = _make_agent(client)
    history = _rounds(12, chars=800)          # 24 条 ≈ 2 万字符，远超 8000
    asyncio.run(agent.run("5楼设备正常吗", history=history))
    sent = client.calls[0]["messages"]
    total = sum(len(m["content"]) for m in sent)
    assert total <= 8_000, f"实际 {total}"
    assert sent[0]["role"] == "system"
    assert sent[-1]["content"] == "5楼设备正常吗"
    assert len(sent) < len(history) + 2, "history 应被裁掉一部分"


def test_loop_agent_keeps_history_when_small(monkeypatch):
    monkeypatch.setenv("LOOP_PROMPT_BUDGET", "60000")
    client = _RecordingClient()
    agent = _make_agent(client)
    history = _rounds(2, chars=50)
    asyncio.run(agent.run("在吗", history=history))
    sent = client.calls[0]["messages"]
    # system + 4 条 history + 1 条 user
    assert len(sent) == 1 + len(history) + 1
    assert [m["content"] for m in sent[1:-1]] == [m["content"] for m in history]

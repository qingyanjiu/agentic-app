# -*- coding: utf-8 -*-
"""报告生成流水线（顺序调用版）的单元测试。

不连真实模型、不连 MCP：用假 llm 只验证编排逻辑 ——
六章是否都走、Word 是否落盘、推流事件是否齐全、单章失败会不会拖垮整体。
"""

import asyncio
import os

import pytest

import agent.report_pipeline as rp


class FakeLLM:
    """记录 prompt、固定返回几段文本。"""

    def __init__(self):
        self.prompts = []

    async def astream(self, prompt):
        self.prompts.append(prompt)
        for piece in ("第一节。", "第二节。"):
            yield piece


class FailFirstLLM:
    """前 N 次调用抛错，之后正常 —— 用来验证单章失败不中断。"""

    def __init__(self, fail_times=2):
        self.fail_times = fail_times
        self.calls = 0

    async def astream(self, prompt):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("mock 模型失败")
        yield "正常内容。"


@pytest.fixture
def tmp_reports(tmp_path, monkeypatch):
    """把报告目录指到 tmp，避免污染仓库里的 reports/。"""
    monkeypatch.setattr(rp, "REPORT_DIR", str(tmp_path))
    return tmp_path


def _run(coro):
    return asyncio.run(coro)


def test_pipeline_generates_all_six_chapters(tmp_reports):
    """六章全生成：五章单次调用 + 第四章的三个子维度 = 8 次 llm 调用。"""
    llm = FakeLLM()
    events = []

    async def emit(ev):
        events.append(ev)

    pipeline = rp.ReportPipeline(llm, "u1", "s1", company="测试园区")
    result = _run(pipeline.run(emit))

    assert len(result["chapters"]) == 6
    assert result["failed_chapters"] == []
    # 章节标题按顺序出现在推流事件里（6 个主章节 + 第四章的 3 个子维度 = 9 条）
    titles = [e.get("content") for e in events if e.get("type") == "chapter_title"]
    assert len(titles) == 9
    assert "报告概述" in titles[0]
    assert "安防维度分析" in titles[4]


def test_word_file_really_written(tmp_reports):
    """Word 文件真落盘，且能作为 docx 打开。"""
    from docx import Document

    pipeline = rp.ReportPipeline(FakeLLM(), "u1", "s1")
    result = _run(pipeline.run(None))

    path = os.path.join(str(tmp_reports), result["file_name"])
    assert os.path.exists(path)
    assert os.path.getsize(path) > 0
    # 能被 docx 解析，说明不是空壳
    doc = Document(path)
    assert len(doc.paragraphs) > 0


def test_stream_events_are_well_formed(tmp_reports):
    """推流事件类型齐全、字段可读。"""
    events = []

    async def emit(ev):
        events.append(ev)

    pipeline = rp.ReportPipeline(FakeLLM(), "u1", "s1")
    _run(pipeline.run(emit))

    types = {e["type"] for e in events}
    assert "doc_step" in types
    assert "chapter_title" in types
    assert "chapter_content" in types
    done = [e for e in events if e.get("step") == "generate" and e.get("status") == "done"]
    assert len(done) == 1
    assert done[0]["file_name"].endswith(".docx")


def test_single_chapter_failure_does_not_abort(tmp_reports):
    """第一章连续失败（含重试）后跳过，其余章照常生成。"""
    llm = FailFirstLLM(fail_times=2)
    pipeline = rp.ReportPipeline(llm, "u1", "s1")
    result = _run(pipeline.run(None))

    assert len(result["failed_chapters"]) == 1
    assert result["failed_chapters"][0] == "报告概述"
    # 剩下五章仍生成
    assert len(result["chapters"]) == 5
    assert os.path.exists(os.path.join(str(tmp_reports), result["file_name"]))


def test_prompt_contains_company_and_style_suffix(tmp_reports):
    """prompt 里带公司名和收尾指令。"""
    llm = FakeLLM()
    pipeline = rp.ReportPipeline(llm, "u1", "s1", company="智慧园区A")
    _run(pipeline.run(None))

    joined = "\n".join(llm.prompts)
    assert "智慧园区A" in joined
    assert "请严格按照以上全部要求生成本章节内容" in joined


def test_emit_exception_does_not_break_generation(tmp_reports):
    """前端断线导致 emit 抛错，不应中断报告生成。"""

    async def bad_emit(ev):
        raise RuntimeError("ws 已断开")

    pipeline = rp.ReportPipeline(FakeLLM(), "u1", "s1")
    result = _run(pipeline.run(bad_emit))

    assert len(result["chapters"]) == 6
    assert os.path.exists(os.path.join(str(tmp_reports), result["file_name"]))

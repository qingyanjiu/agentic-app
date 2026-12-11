"""报告生成流水线（顺序调用版，不依赖 langchain / langgraph）。

real-agent 那边的 ``graph/gen_doc_pipeline.py``（902 行）本质是：
6 个章节按顺序生成，每章「拼 prompt → LLM 流式写 → 追加进 Word」；
中间的 langgraph 只是把这件事写成了一个 while 循环
（``get_next_chapter`` → ``route_chapter`` → 直到 COMPLETE）。
这里用普通 for 直接写，其余能力原样复用：

- ``doc_tools/word_gen_json.py``   Word 排版（纯 python-docx）
- ``doc_tools/chart_generator.py`` 图表（matplotlib 延迟导入，缺库自动跳过）
- ``agent/doc_gen_prompt/*.py``    各章节 prompt（纯字符串）

不依赖：langchain、langgraph、dynamic_tools、agent/executor.py。
需要业务数据时由调用方传 ``dimension_data``（loop 侧用 McpToolbox 取数）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from agent.doc_gen_prompt.dimension_analysis.get_energy_analysis_prompt import (
    get_prompt as gen_energy_para_prompt,
)
from agent.doc_gen_prompt.dimension_analysis.get_operation_analysis_prompt import (
    get_prompt as gen_operation_para_prompt,
)
from agent.doc_gen_prompt.dimension_analysis.get_security_analysis_prompt import (
    get_prompt as gen_security_para_prompt,
)
from agent.doc_gen_prompt.get_comprehensive_evaluation_prompt import (
    get_prompt as gen_comprehensive_evaluation_prompt,
)
from agent.doc_gen_prompt.get_executive_summary_prompt import (
    get_prompt as gen_exec_summary_prompt,
)
from agent.doc_gen_prompt.get_improvement_suggestions_prompt import (
    get_prompt as gen_improvement_suggestions_prompt,
)
from agent.doc_gen_prompt.get_operation_metrics_prompt import (
    get_prompt as gen_operation_metrics_prompt,
)
from agent.doc_gen_prompt.get_report_overview_prompt import (
    get_prompt as gen_report_overview_prompt,
)
from doc_tools.word_gen_json import CustomWordGenerator

logger = logging.getLogger(__name__)

# 报告输出目录：与 app.py 的 /reports 静态挂载保持一致，且不依赖进程启动目录
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(BASE_DIR, "reports")

# 章节配置（与 real-agent 完全一致，改这里两边都要改）
CHAPTER_CONFIG: List[Dict[str, Any]] = [
    {"name": "报告概述", "index": "一、", "max_words": 500, "prompt_func": gen_report_overview_prompt},
    {"name": "执行摘要", "index": "二、", "max_words": 800, "prompt_func": gen_exec_summary_prompt},
    {"name": "园区运营总览指标", "index": "三、", "max_words": 1000, "prompt_func": gen_operation_metrics_prompt},
    {"name": "维度深度分析", "index": "四、", "max_words": 1500, "prompt_func": None},  # 按子维度单独生成
    {"name": "综合评估", "index": "五、", "max_words": 1000, "prompt_func": gen_comprehensive_evaluation_prompt},
    {"name": "改进建议", "index": "六、", "max_words": 800, "prompt_func": gen_improvement_suggestions_prompt},
]

DIMENSION_DATA_MAPPING = {"安防": "security", "能耗": "energy", "运营": "operation"}
DIMENSION_PROMPT_MAPPING = {
    "安防": gen_security_para_prompt,
    "能耗": gen_energy_para_prompt,
    "运营": gen_operation_para_prompt,
}

# loop 侧的 ChatClient.astream 只吃一个字符串 prompt（没有 system/user 之分），
# 所以把 real-agent 那条 system 提示直接拼进正文，再补一句收尾指令。
_PROMPT_SUFFIX = "\n\n请严格按照以上全部要求生成本章节内容。"

# 推流回调：往前端发一条自定义事件（app.py 里包成 websocket.send_text）
EmitFn = Callable[[Dict[str, Any]], Awaitable[None]]


def _safe_company(raw: Any) -> str:
    """公司名进文件名前去掉文件系统非法字符。"""
    return re.sub(r'[\\/:*?"<>|\s]+', "", str(raw or ""))[:24] or "园区"


class ReportPipeline:
    """一次报告生成 = 一个实例。用法见 ``run()``。

    ``llm`` 需要实现 ``async def astream(prompt: str) -> AsyncIterator[str]``
    —— loop 侧就是 ``models/llm.py`` 的 ``ChatClient``。
    """

    def __init__(
        self,
        llm,
        user_id: str = "",
        session_id: str = "",
        *,
        query: str = "",
        style: Any = None,
        company: str = "园区",
        start_date: str = "未知时间",
        end_date: str = "未知时间",
        dimension: Any = "综合",
        dimension_data: Optional[Dict[str, Any]] = None,
        max_retries_per_chapter: int = 2,
    ):
        self.llm = llm
        self.user_id = user_id
        self.session_id = session_id or "default"
        self.query = query
        self.style = style
        self.company = company
        self.start_date = start_date
        self.end_date = end_date
        self.dimension = dimension
        self.dimension_data = dimension_data or {}
        self.max_retries_per_chapter = max_retries_per_chapter

        self.word: Optional[CustomWordGenerator] = None
        self.word_file_path = ""
        self.word_file_name = ""
        self._added_chapter_set: set = set()
        self.chapter_contents: Dict[str, str] = {}

    # ------------------------------------------------------------------ #
    # 对外入口
    # ------------------------------------------------------------------ #
    async def run(self, emit: Optional[EmitFn] = None) -> Dict[str, Any]:
        """按顺序生成六章并落盘，返回文件信息。

        单章失败不中断整份报告：重试 ``max_retries_per_chapter`` 次后跳过，
        最后把失败章节一并返回，由调用方决定怎么说。
        """
        started = time.time()
        self._init_document()

        failed: List[str] = []
        for cfg in CHAPTER_CONFIG:
            name = cfg["name"]
            await self._emit(emit, {"type": "doc_step", "step": "start",
                                    "chapter": name, "message": f"开始生成{name}"})
            try:
                await self._gen_with_retry(cfg, emit)
            except Exception as exc:  # noqa: BLE001 —— 单章失败要能继续
                logger.warning("[report] 章节【%s】生成失败：%s", name, exc)
                failed.append(name)
                await self._emit(emit, {"type": "doc_step", "step": "chapter_failed",
                                        "chapter": name, "message": f"{name}生成失败：{exc}"})

        saved = self._save()
        result = {
            "file_name": self.word_file_name,
            "file_path": saved or self.word_file_path,
            # 不产出 /reports 地址：服务端已不挂那个静态目录，下载统一走
            # WS 的 download_report（分块推回），这里留空让调用方别无选择。
            "download_url": "",
            "chapters": list(self.chapter_contents),
            "failed_chapters": failed,
            "duration_ms": int((time.time() - started) * 1000),
        }
        await self._emit(emit, {
            "type": "doc_step", "step": "generate", "status": "done",
            "message": "报告生成完成",
            "file_name": self.word_file_name,
            "download_url": result["download_url"],
        })
        return result

    # ------------------------------------------------------------------ #
    # 文档初始化
    # ------------------------------------------------------------------ #
    def _init_document(self) -> None:
        style = self.style
        if isinstance(style, dict):
            style = json.dumps(style, ensure_ascii=False)
        self.word = CustomWordGenerator(config_json_str=style or None)
        self.word.create_document()
        self.word.add_heading(f"{self.company}智慧运营分析报告", level=1)

        timestamp = int(time.time())
        self.word_file_name = f"{_safe_company(self.company)}智慧运营分析报告_{timestamp}.docx"
        os.makedirs(REPORT_DIR, exist_ok=True)
        self.word_file_path = os.path.join(REPORT_DIR, self.word_file_name)
        logger.info("[report] 输出文件：%s", self.word_file_path)

    def _save(self) -> Optional[str]:
        try:
            return self.word.save(self.word_file_path)
        except Exception as exc:  # noqa: BLE001
            logger.error("[report] 保存 Word 失败：%s", exc)
            return None

    # ------------------------------------------------------------------ #
    # 单章生成
    # ------------------------------------------------------------------ #
    async def _gen_with_retry(self, cfg: Dict[str, Any], emit: Optional[EmitFn]) -> None:
        last: Optional[Exception] = None
        for attempt in range(1, self.max_retries_per_chapter + 1):
            try:
                if cfg["name"] == "维度深度分析":
                    await self._gen_dimension_analysis(cfg, emit)
                else:
                    await self._gen_simple_chapter(cfg, emit)
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
                logger.warning("[report] 章节【%s】第 %d 次失败：%s", cfg["name"], attempt, exc)
        raise last if last else RuntimeError("unknown")

    def _chapter_title(self, name: str) -> str:
        for cfg in CHAPTER_CONFIG:
            if cfg["name"] == name:
                return cfg["index"] + name
        return name

    async def _gen_simple_chapter(self, cfg: Dict[str, Any], emit: Optional[EmitFn]) -> None:
        name = cfg["name"]
        prompt_func = cfg["prompt_func"]
        if prompt_func is None:
            raise ValueError(f"{name} 没有配置 prompt_func")

        prompt = prompt_func(
            company=self.company,
            start_date=self.start_date,
            end_date=self.end_date,
            max_words=cfg["max_words"],
            dimension_data=self.dimension_data,
            dimension=self.dimension,
        )

        heading = f"\n## {self._chapter_title(name)}\n"
        await self._emit(emit, {"type": "chapter_title", "chapter": name, "content": heading})
        content = await self._stream_llm(prompt, name, emit)
        self._append_chapter(name, content)

    async def _gen_dimension_analysis(self, cfg: Dict[str, Any], emit: Optional[EmitFn]) -> None:
        """第四章：按安防 / 能耗 / 运营三个子维度各生成一节。"""
        name = cfg["name"]
        heading = f"\n## {self._chapter_title(name)}\n"
        await self._emit(emit, {"type": "chapter_title", "chapter": name, "content": heading})

        subs = self.dimension
        if not subs or "综合" in str(subs):
            subs = ["安防", "能耗", "运营"]
        elif isinstance(subs, str):
            subs = [subs]

        parts: List[str] = []
        for i, sub in enumerate(subs, start=1):
            prompt_func = DIMENSION_PROMPT_MAPPING.get(sub)
            if prompt_func is None:
                continue
            eng = DIMENSION_DATA_MAPPING.get(sub, "")
            sub_data = (self.dimension_data or {}).get(eng, {})
            prompt = prompt_func(
                company=self.company,
                start_date=self.start_date,
                end_date=self.end_date,
                dimension_data=json.dumps(sub_data, ensure_ascii=False)[:2400],
                max_words=cfg["max_words"] // 3,
            )
            sub_heading = f"\n### 4.{i} {sub}维度分析\n"
            await self._emit(emit, {"type": "chapter_title", "chapter": name, "content": sub_heading})
            body = await self._stream_llm(prompt, name, emit)
            parts.append(sub_heading + body)

        if not parts:
            raise ValueError("维度深度分析：没有可用的子维度 prompt")
        self._append_chapter(name, "\n".join(parts))

    async def _stream_llm(self, prompt: str, chapter: str, emit: Optional[EmitFn]) -> str:
        """跑一次 LLM 流式生成，边收边推前端，返回完整文本。"""
        full = ""
        async for piece in self.llm.astream(prompt + _PROMPT_SUFFIX):
            if not piece:
                continue
            full += piece
            await self._emit(emit, {"type": "chapter_content", "chapter": chapter, "content": piece})
        if not full.strip():
            raise RuntimeError("模型没有返回内容")
        return full

    def _append_chapter(self, name: str, content: str) -> None:
        """把一章追加进 Word 并立即落盘（中途失败也保留已生成的部分）。"""
        if name not in self._added_chapter_set:
            self.word.add_heading(self._chapter_title(name), level=2)
            self._added_chapter_set.add(name)
        self.word.add_markdown_content(content)
        self.chapter_contents[name] = content
        self._save()

    # ------------------------------------------------------------------ #
    @staticmethod
    async def _emit(emit: Optional[EmitFn], event: Dict[str, Any]) -> None:
        if emit is None:
            return
        try:
            await emit(event)
        except Exception as exc:  # noqa: BLE001 —— 推流失败不能拖垮生成
            logger.warning("[report] 推流失败：%s", exc)


async def create_pipeline(
    llm,
    user_id: str = "",
    session_id: str = "",
    **kwargs: Any,
) -> ReportPipeline:
    """与 real-agent 的 ``GenDocPipeline.create`` 对齐的异步构造入口。"""
    return ReportPipeline(llm, user_id, session_id, **kwargs)

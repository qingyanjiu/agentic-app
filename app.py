# uvicorn app:app --host 0.0.0.0 --port 8000 --reload
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

# ---- .env 支持（可选）----
# 仓库里只放 .env.example；真实 .env 被 .gitignore 忽略。
# 加载规则：**非空的环境变量优先**，.env 只补缺位。
# 注意"空串也算未设置"：docker-compose 的 ${VAR:-} 在宿主机没配时会注入空串，
# 若按"键存在即已设置"处理，代码目录 .env 里的值就再也进不来——ADMIN_API_TOKEN
# 曾因此静默失效（后端读到空串，鉴权那层被当成"未启用"直接跳过）。
# 没装 python-dotenv 也能跑，纯靠系统环境变量。
try:
    from dotenv import dotenv_values
except ImportError:  # 没装 python-dotenv 也能跑，纯靠系统环境变量
    dotenv_values = None

if dotenv_values is not None:
    _ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(_ENV_FILE):
        for _name, _value in dotenv_values(_ENV_FILE).items():
            if _value is not None and not os.environ.get(_name):
                os.environ[_name] = _value
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from agent.executor import AgentExecutorWrapper
from langchain_core.messages import HumanMessage, SystemMessage, BaseMessage, AIMessage, AIMessageChunk
from models.llm import CustomLLMFactory
# from graph.graph_pipeline import LangGraphPipeline
from graph.reactive_pipeline import InfoDoubleCheckPipeline
from graph.knowledge_qa_langgraph import KnowledgeQAPipeline
from graph.gen_doc_pipeline import GenDocPipeline
from tools.load_tools import load_tools
from agent.doc_data_collector import DocDataCollector
from mcp_client.mcp_loader import get_mcp_tools
# from skills.mcp_agent import McpSkillAgent
import logging
import uuid
import time
import asyncio

# 新增：人员态势/安防态势/食堂管理/车辆态势/信息发布/能源态势/会议管理意图识别相关导入
# classify_security_sub_type：安防态势子类型（event_type）判定，供安防 handler 追问/兜底使用
from agent.intent import is_scene_control_intent, has_strong_scene_cue, is_action_query, classify_intent_with_scene, should_route_scene, classify_intent, classify_security_sub_type, PersonStatusHandler, SecurityStatusHandler, CanteenStatusHandler, VehicleStatusHandler, InformationStatusHandler, EnergyStatusHandler, MeetingStatusHandler, EmergencyFireHandler, EmergencyPerimeterHandler, DeviceStatusHandler, CompositiveOverviewHandler, TwinsInspectionHandler, DeviceQueryHandler
from graph.person_status_langgraph import build_person_status_graph, load_person_status_tools
from graph.security_status_langgraph import build_security_status_graph, load_security_tools
from graph.canteen_status_langgraph import build_canteen_status_graph, load_canteen_tools
from graph.vehicle_status_langgraph import build_vehicle_status_graph, load_vehicle_status_tools
from graph.information_status_langgraph import build_information_status_graph, load_information_status_tools
from graph.energy_status_langgraph import build_energy_status_graph, load_energy_status_tools
from graph.meeting_status_langgraph import build_meeting_status_graph, load_meeting_status_tools
from graph.emergency_fire_langgraph import build_emergency_fire_graph, load_emergency_fire_tools
from graph.emergency_perimeter_langgraph import build_emergency_perimeter_graph, load_emergency_perimeter_tools
from graph.device_status_langgraph import build_device_status_graph, load_device_status_tools
from graph.compositive_overview_langgraph import build_compositive_overview_graph, load_compositive_overview_tools
from graph.device_query_langgraph import build_device_query_graph, load_device_query_tools
from graph.twins_inspection_langgraph import build_twins_inspection_graph, load_twins_inspection_tools
# UE 3D 场景控制：sidecar 的 /mcp/scene 是 direct_client（逐请求注入 X-Session-Id），
# 不走 langchain_mcp_adapters，由 SceneMcpClient 直连
from mcp_client.scene_mcp_client import SceneMcpClient
from graph.scene_control_langgraph import build_scene_control_graph
from memory.session_state import session_state, IntentState
from memory.token_usage_store import set_turn
from utils.turn_timer import TurnTimedWebSocket
from utils.connection_manager import (
    register_connection,
    unregister_connection,
    restore_opened_total,
    start_sampler,
    stop_sampler,
)
from utils.topology_probe import (
    start_sampler as start_topology_sampler,
    stop_sampler as stop_topology_sampler,
)
from admin_api import router as admin_api_router

# docker开发环境
# docker run -d -v /Users/louisliu/dev/AI_projects/agentic-app:/root/agentic-app --name langchain-agent-dev qingyanjiu/langchain:1.0.3 tail -f /dev/null

#日志
# logging.basicConfig(
#     filename='app.log',
#     # 追加模式 'a'，覆盖模式 'w' 
#     filemode='w',
#     level=logging.DEBUG,
#     format='%(asctime)s - %(levelname)s - %(name)s - %(message)s'
# )
logging.basicConfig(
    filename='app.log',
    filemode='a',  # 改成 'a'
    level=logging.DEBUG,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s'
)
# 同时打到控制台：debug 时在终端就能看到关键链路日志；文件里仍保留完整记录。
# 控制台只放 INFO 及以上，避免第三方库的 DEBUG 淹没输出。
_console_handler = logging.StreamHandler()
_console_handler.setLevel(logging.INFO)
_console_handler.setFormatter(
    logging.Formatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s')
)
logging.getLogger().addHandler(_console_handler)
logger = logging.getLogger(__name__)
# 三个默认文档端点全部关掉：8001 若被直接暴露，/docs 会把所有 HTTP 接口
# 连同入参结构一起公开。本地要调试时临时把下面三个参数删掉，不要提交回去。
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
# 添加 CORS 支持（解决跨域问题）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 运营后台只读接口：独立大屏项目通过内部网络调用，见 admin_api/
app.include_router(admin_api_router)
# 报告输出目录。不挂 /reports 静态目录：那个兜底会把整个报告目录暴露成一个
# 可枚举的 HTTP 路径（文件名 = 公司名 + 时间戳），收益小于风险。
# 前端下载统一走 WS /gen_doc 的 {"action": "download_report"}，分块推回。
REPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
os.makedirs(REPORT_DIR, exist_ok=True)

# ---- 报告 PDF 导出（docx -> pdf，与 Word 成品同一份渲染） ----
# 依赖服务器上的 LibreOffice；可用 SOFFICE_BIN 指定可执行文件路径。
_PDF_CONVERT_LOCK = threading.Lock()


# Debian/Ubuntu、CentOS、macOS 常见安装位置；PATH 被裁剪时也能找到
_SOFFICE_CANDIDATES = (
    "/usr/bin/soffice",
    "/usr/bin/libreoffice",
    "/usr/lib/libreoffice/program/soffice",
    "/usr/lib/libreoffice/program/soffice.bin",
    "/usr/lib64/libreoffice/program/soffice",
    "/usr/lib64/libreoffice/program/soffice.bin",
    "/usr/local/bin/soffice",
    "/opt/libreoffice/program/soffice",
    "/opt/libreoffice*/program/soffice",
    "/snap/bin/libreoffice",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
)


def _find_soffice() -> Optional[str]:
    """定位 LibreOffice 可执行文件。"""
    configured = os.environ.get("SOFFICE_BIN", "").strip()
    if configured and os.path.isfile(configured):
        return configured

    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found

    import glob as _glob

    for pattern in _SOFFICE_CANDIDATES:
        for candidate in _glob.glob(pattern):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate

    program_files = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ]
    for base in program_files:
        for candidate in _glob.glob(os.path.join(base, "LibreOffice*", "program", "soffice.exe")):
            if os.path.isfile(candidate):
                return candidate
    return None


logger.info("报告 PDF 转换：LibreOffice = %s", _find_soffice() or "未找到")


@app.get("/health")
async def health():
    """容器探活专用：不碰文档端点、不碰任何可选依赖，够快够稳。

    compose 的 healthcheck 原本探 /docs，而 /docs 已随暴露面收敛关掉，
    继续探它会让容器永远停在 unhealthy —— 这里单独给一个稳定端点。
    """
    return {"status": "ok"}


@app.get("/health/pdf")
async def health_pdf():
    """排查 PDF 转换环境：确认当前后端进程能否找到 LibreOffice。"""
    return {
        "soffice": _find_soffice(),
        "SOFFICE_BIN": os.environ.get("SOFFICE_BIN", ""),
        "PATH": os.environ.get("PATH", ""),
    }


def _convert_docx_to_pdf(docx_path: str) -> str:
    """用 LibreOffice 把 docx 转成 pdf，返回 PDF 绝对路径。

    转换在服务器上完成，内容和排版与下载的 Word 完全一致；同一个 docx
    只转一次（PDF 比 docx 新就直接复用）。
    """
    pdf_path = os.path.splitext(docx_path)[0] + ".pdf"
    try:
        if os.path.getmtime(pdf_path) >= os.path.getmtime(docx_path):
            return pdf_path
    except OSError:
        pass

    soffice = _find_soffice()
    if not soffice:
        raise RuntimeError(
            "服务器未安装 LibreOffice，无法把 Word 转成 PDF；"
            "请安装 libreoffice-writer（或设置 SOFFICE_BIN）后重试"
        )

    out_dir = os.path.dirname(docx_path) or REPORT_DIR
    timeout = int(os.environ.get("PDF_CONVERT_TIMEOUT", "120"))

    with _PDF_CONVERT_LOCK:
        # 等锁期间可能已经被另一个请求转好了
        try:
            if os.path.getmtime(pdf_path) >= os.path.getmtime(docx_path):
                return pdf_path
        except OSError:
            pass

        # 独立 profile，避免并发调用时争用默认的 LibreOffice 用户配置
        profile_dir = tempfile.mkdtemp(prefix="lo-pdf-")
        cmd = [
            soffice,
            f"-env:UserInstallation={Path(profile_dir).resolve().as_uri()}",
            "--headless",
            "--norestore",
            "--convert-to",
            "pdf",
            "--outdir",
            out_dir,
            docx_path,
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"PDF 转换超时（>{timeout}s）")
        finally:
            shutil.rmtree(profile_dir, ignore_errors=True)

    if not os.path.isfile(pdf_path):
        detail = (
            (proc.stderr or b"").decode("utf-8", "ignore").strip()
            or (proc.stdout or b"").decode("utf-8", "ignore").strip()
        )
        raise RuntimeError(detail[:200] or "LibreOffice 未生成 PDF 文件")
    return pdf_path
from fastapi.staticfiles import StaticFiles

# 挂载静态文件目录
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

# 图片上传目录
UPLOAD_FOLDER = "/root/agentic-app/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# 挂载图片目录
app.mount("/uploads", StaticFiles(directory=UPLOAD_FOLDER), name="uploads")
# 前端访问图片的地址（你的服务地址）
BASE_URL = "http://127.0.0.1:8001"
# 语音识别（ASR）/ 文本纠错已下线：前端（tf_park_ue）与 web 调试页都不再
# 调用 /asr，asr 里的 get_recognizer / get_corrector 工厂函数也已注释停用。
# 这里不再初始化，否则启动时必然抛 NameError，日志里天天一条假故障 ERROR。
# 运行时配置中心：页面改过的值存在库里，必须在模型 / 管线构造之前加载并
# 回写 os.environ。放晚了的话，启动时读到的还是 .env，页面上的改动等于失效。
import runtime_config as _runtime_config  # noqa: E402

_runtime_config.reload()

# 全局模型：配置来自环境变量（其中一部分会被运行时配置覆盖），见 models/llm.py
llm_factory = CustomLLMFactory()
llm = llm_factory.llm


def _rebuild_llm() -> None:
    """配置中心保存了 LLM_* 之后重建模型单例与 loop 管线。

    生效范围分两层：

    - **loop 主干**：`ws_bridge.get_pipeline()` 每轮都会被调用，这里已经
      `reset_pipeline()` 清了缓存，所以**下一轮对话**就用新模型；
    - **旧图的 `rag_pipeline`**：每个 WS 连接创建时把当时的 `llm` 收进了
      闭包，这一层要等重连才换。各域的回答生成是每轮重建 graph、跟着全局走，
      所以停在旧模型的只有意图识别。
    """
    global llm_factory, llm
    llm_factory = CustomLLMFactory()
    llm = llm_factory.llm
    try:
        from agent.loop import ws_bridge

        ws_bridge.reset_pipeline()
    except Exception as exc:  # 没有 loop 管线时不该影响模型切换本身
        logger.warning("[startup] 重建 loop 管线失败: %s", exc)
    logger.info("[startup] 模型已按运行时配置重建: %s", llm_factory.config["model_name"])


def _rebuild_rollout() -> None:
    """配置中心保存了运行模式 / 灰度之后重建分流单例。"""
    from agent.loop.rollout import reset_rollout

    reset_rollout()
    logger.info("[startup] 灰度分流已按运行时配置重建")


_runtime_config.register_reload_hook("llm", _rebuild_llm)
_runtime_config.register_reload_hook("rollout", _rebuild_rollout)


# 知识库管线是全局共享的：`KnowledgeQAPipeline` 不持有会话状态
# （`astream_run` 的 user_id/session_id 是每次调用传的，历史走 persistor），
# 所以不需要每个 WS 连接各建一份——这正是它以前"改了配置要重连"的原因。
_kb_pipeline = None
_kb_revision = -1


async def _ensure_kb_pipeline():
    """按配置版本号懒重建知识库管线，保证 KB_* 改动下一轮对话就生效。

    `create()` 会读 `KB_*` 环境变量构造检索客户端，所以配置一变就得重建；
    用全局 revision 比对而不是每轮重建，是为了避免每次问答都新开一组
    httpx 连接池。

    重建时把旧实例的连接关掉，否则改几次配置就漏几个连接池。
    """
    global _kb_pipeline, _kb_revision

    revision = _runtime_config.revision()
    if _kb_pipeline is not None and _kb_revision == revision:
        return _kb_pipeline

    old = _kb_pipeline
    _kb_pipeline = KnowledgeQAPipeline.create(llm=llm)
    _kb_revision = revision

    if old is not None:
        try:
            await old.aclose()
        except Exception as exc:
            logger.warning("[kb] 旧知识库管线释放失败(忽略): %s", exc)

    logger.info("[kb] 知识库管线已按配置版本 %s 重建", revision)
    return _kb_pipeline


# 打一行日志，避免"改了 .env 却不知道实际用了哪个模型"
logger.info(
    "[startup] 模型 %s / %s @ %s",
    llm_factory.config["type"],
    llm_factory.config["model_name"],
    llm_factory.config["model_url"],
)
@app.on_event("startup")
async def startup():
    if not (os.getenv("ADMIN_API_TOKEN") or "").strip():
        logger.warning(
            "[admin] 未设置 ADMIN_API_TOKEN，/admin/api/* 仅依赖内网隔离，"
            "不要把 8001 暴露到公网"
        )
    # 埋点表在启动时建好：大屏接口不会因为「还没人提问」而查不到表
    try:
        from memory.chat_event_store import ensure_table as ensure_event_table
        from memory.intent_usage_store import ensure_table as ensure_intent_table
        from memory.token_usage_store import ensure_table as ensure_token_table

        ensure_token_table()
        ensure_event_table()
        ensure_intent_table()
    except Exception as exc:  # 埋点初始化失败不影响服务启动
        logger.warning(f"[startup] 埋点表初始化失败（忽略）: {exc}")

    # 在线连接采样：建表 + 从当天最后一条采样恢复「今日累计」，再起后台采样任务。
    # 不恢复的话每次重启大屏的「今日累计」都会被打回 0。
    try:
        from memory.connection_store import (
            ensure_table as ensure_conn_table,
            latest_opened_total_today,
        )

        ensure_conn_table()
        restore_opened_total(latest_opened_total_today())
        start_sampler()
    except Exception as exc:  # 采样起不来不影响对话
        logger.warning(f"[startup] 连接采样初始化失败（忽略）: {exc}")

    # 逐跳探活：建表 + 清理过期样本 + 起后台探测。
    # 只写统计表，不改任何对话链路；探测失败也不会影响服务启动。
    try:
        from memory.topology_store import (
            ensure_table as ensure_topology_table,
            cleanup as cleanup_topology_samples,
        )

        ensure_topology_table()
        cleanup_topology_samples()
        start_topology_sampler()
    except Exception as exc:  # 探活起不来不影响对话
        logger.warning(f"[startup] 逐跳探活初始化失败（忽略）: {exc}")
    logger.info("[startup] 开始预加载意图识别模型...")
    from agent.intent import get_classifier
    await get_classifier()
    logger.info("[startup] 意图识别模型预加载完成")
    # 后台预热场景 MCP / 各业务域图，避免第一个用户承担握手和工具加载时间
    #
    # 动态发现参数简单的 MCP 工具（试点 devicequery 的统计类接口）。
    # 必须在首次构建 pipeline 之前完成：loop 的 system prompt 里的工具概览是
    # LoopAgent 构造时固化的，晚到的工具进不去。失败只告警，只用显式工具。
    # 出问题可以用 LOOP_DISCOVER=0 一键退回（只保留手写的 14 个工具）。
    if os.getenv("LOOP_DISCOVER", "1").strip().lower() not in ("0", "false", "off", "no"):
        try:
            from agent.loop.discover import warm_discovered

            found = await asyncio.wait_for(warm_discovered(), timeout=10)
            tool_count = sum(len(domain.tools) for domain in found)
            logger.info(
                f"[startup] MCP 工具发现完成：{len(found)} 个域 / {tool_count} 个工具"
            )
        except BaseException as e:  # noqa: BLE001
            # 必须是 BaseException：MCP 不可达时 wait_for 超时会抛 CancelledError，
            # 早期写 except Exception 接不住，直接把 startup 带崩（服务起不来）。
            # 工具发现是可选项，失败就该退回只用 14 个显式工具。
            logger.warning(
                f"[startup] MCP 工具发现跳过（仅使用显式工具）: {type(e).__name__} {e}"
            )
    else:
        logger.info("[startup] LOOP_DISCOVER=0，跳过 MCP 工具发现")
    # 启动级路由：AGENT_MODE=loop 全量走新链路 / legacy 全走旧逻辑 / auto 走灰度
    # 只影响路由判定，不改变任何链路内部行为；改完重启生效
    try:
        from agent.loop.rollout import get_rollout

        logger.info(f"[startup] 路由模式: {get_rollout().describe()}")
    except Exception as e:  # noqa: BLE001 日志不该带崩启动
        logger.warning(f"[startup] 读取路由模式失败: {type(e).__name__} {e}")
    _start_prewarm()
    # 会话池监控：与预热无关，PREWARM_ON_STARTUP=0 时也要开
    _prewarm_tasks.append(asyncio.create_task(_watch_session_pool()))


@app.on_event("shutdown")
async def shutdown():
    """进程退出时释放场景 MCP 直连的 HTTP 会话（全局单例，不能按连接关闭）"""
    global _scene_client, _scene_graph
    stop_sampler()
    stop_topology_sampler()
    if _scene_client is not None:
        try:
            await _scene_client.aclose()
        except Exception:
            logger.warning("SceneMcpClient 释放失败(忽略)")
        _scene_client = None
        _scene_graph = None


def _safe_serialize(obj):
    """递归将 BaseMessage 转为 dict（解决WebSocket传输序列化问题）"""
    if isinstance(obj, BaseMessage):
        return obj.model_dump()
    elif isinstance(obj, list):
        return [_safe_serialize(i) for i in obj]
    elif isinstance(obj, dict):
        return {k: _safe_serialize(v) for k, v in obj.items()}
    else:
        return obj


async def _stream_graph_to_ws(websocket, graph, graph_input):
    """流式执行业务图，把 LLM 回答分块即时推给前端。

    业务图的回答节点通过 graph.stream_utils.stream_llm_text 走 LangGraph 的
    custom 通道；这里收到一个 chunk 就转发一个，首字不必等整段生成完。
    返回 (final_state, streamed_answer)：streamed_answer 为 True 时，调用方
    转发最终 events 要跳过完整 answer，避免前端把同一段回答显示两遍。
    """
    final_state = dict(graph_input)
    streamed_answer = False

    async for mode, chunk in graph.astream(
        graph_input, stream_mode=["custom", "values"]
    ):
        if mode == "custom":
            if not isinstance(chunk, dict) or chunk.get("type") != "answer":
                continue
            if not chunk.get("content"):
                continue
            streamed_answer = True
            event = _safe_serialize({"event": "custom", "data": chunk})
            await websocket.send_text(json.dumps(event, ensure_ascii=False))
        elif mode == "values":
            # values 是节点执行后的完整状态快照，最后一个就是 final_state
            final_state = chunk

    return final_state, streamed_answer

# ============================================================
# 人员态势 LangGraph 执行助手
# build_person_status_graph 需要传入 MCP tools，加载会 fork 子进程，故模块级缓存
# ============================================================
_person_status_graph = None

async def get_person_status_graph():
    """懒加载：首次调用时从 MCP 加载人员态势工具并编译图，之后复用"""
    global _person_status_graph
    if _person_status_graph is None:
        tools = await load_person_status_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("人员态势 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 根据 query_type 分析 MCP 返回生成回答
        _person_status_graph = build_person_status_graph(tools, llm=llm)
    return _person_status_graph


async def run_person_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行人员态势流程：
      1. 把 IntentState(dataclass) 转成图需要的 PersonStatusGraphState(TypedDict)
      2. ainvoke 跑图（call_tool 是异步节点，必须用 ainvoke）
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_person_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 安防态势 LangGraph 执行助手
# build_security_status_graph 需要传入 MCP tools，加载会 fork 子进程，故模块级缓存
# ============================================================
_security_status_graph = None

async def get_security_status_graph():
    """懒加载：首次调用时从 MCP 加载安防工具并编译图，之后复用"""
    global _security_status_graph
    if _security_status_graph is None:
        tools = await load_security_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("安防 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _security_status_graph = build_security_status_graph(tools, llm=llm)
    return _security_status_graph


async def run_security_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行安防态势流程（与人员态势对称）：
      1. 把 IntentState(dataclass) 转成图需要的 SecurityStatusGraphState(TypedDict)
      2. ainvoke 跑图（call_tool 是异步节点，必须用 ainvoke）
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_security_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 食堂管理 LangGraph 执行助手
# 与安防态势对称：懒加载图，用图执行食堂管理流程
# ============================================================
_canteen_status_graph = None

async def get_canteen_status_graph():
    """懒加载：首次调用时从 MCP 加载食堂工具并编译图，之后复用"""
    global _canteen_status_graph
    if _canteen_status_graph is None:
        tools = await load_canteen_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("食堂 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _canteen_status_graph = build_canteen_status_graph(tools, llm=llm)
    return _canteen_status_graph


async def run_canteen_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行食堂管理流程（与人员/安防态势对称）：
      1. 把 IntentState(dataclass) 转成图需要的 CanteenStatusGraphState(TypedDict)
      2. ainvoke 跑图（call_tool 是异步节点，必须用 ainvoke）
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_canteen_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)

# ============================================================
# 车辆态势 LangGraph 执行助手
# 与人员/安防/食堂态势对称：懒加载图，用图执行车辆态势流程
# ============================================================
_vehicle_status_graph = None

async def get_vehicle_status_graph():
    """懒加载：首次调用时从 MCP 加载车辆态势工具并编译图，之后复用"""
    global _vehicle_status_graph
    if _vehicle_status_graph is None:
        tools = await load_vehicle_status_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("车辆 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _vehicle_status_graph = build_vehicle_status_graph(tools, llm=llm)
    return _vehicle_status_graph


async def run_vehicle_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行车辆态势流程（与人员/安防/食堂态势对称）：
      1. 把 IntentState(dataclass) 转成图需要的 VehicleStatusGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_vehicle_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 信息发布 LangGraph 执行助手
# 与人员/安防/食堂/车辆态势对称：懒加载图，用图执行信息发布流程
# ============================================================
_information_status_graph = None

async def get_information_status_graph():
    """懒加载：首次调用时从 MCP 加载信息发布工具并编译图，之后复用"""
    global _information_status_graph
    if _information_status_graph is None:
        tools = await load_information_status_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("信息发布 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _information_status_graph = build_information_status_graph(tools, llm=llm)
    return _information_status_graph


async def run_information_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行信息发布流程（与人员/安防/食堂/车辆态势对称）：
      1. 把 IntentState(dataclass) 转成图需要的 InformationStatusGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_information_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 能源态势 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布态势对称：懒加载图，用图执行能源态势流程
# ============================================================
_energy_status_graph = None

async def get_energy_status_graph():
    """懒加载：首次调用时从 MCP 加载能源态势工具并编译图，之后复用"""
    global _energy_status_graph
    if _energy_status_graph is None:
        tools = await load_energy_status_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("能源 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _energy_status_graph = build_energy_status_graph(tools, llm=llm)
    return _energy_status_graph


async def run_energy_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行能源态势流程（与人员/安防/食堂/车辆/信息发布态势对称）：
      1. 把 IntentState(dataclass) 转成图需要的 EnergyStatusGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_energy_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 会议管理 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布/能源态势对称：懒加载图，用图执行会议管理流程
# ============================================================
_meeting_status_graph = None

async def get_meeting_status_graph():
    """懒加载：首次调用时从 MCP 加载会议管理工具并编译图，之后复用"""
    global _meeting_status_graph
    if _meeting_status_graph is None:
        tools = await load_meeting_status_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("会议管理 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _meeting_status_graph = build_meeting_status_graph(tools, llm=llm)
    return _meeting_status_graph


async def run_meeting_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行会议管理流程（与人员/安防/食堂/车辆/信息发布/能源态势对称）：
      1. 把 IntentState(dataclass) 转成图需要的 MeetingStatusGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_meeting_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 消防态势 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布/能源态势/会议管理对称：懒加载图，用图执行消防态势流程
# ============================================================
_emergency_fire_graph = None

async def get_emergency_fire_graph():
    """懒加载：首次调用时从 MCP 加载消防态势工具并编译图，之后复用"""
    global _emergency_fire_graph
    if _emergency_fire_graph is None:
        tools = await load_emergency_fire_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("消防 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _emergency_fire_graph = build_emergency_fire_graph(tools, llm=llm)
    return _emergency_fire_graph


async def run_emergency_fire_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行消防态势流程（与人员/安防/食堂/车辆/信息发布/能源态势/会议管理对称）：
      1. 把 IntentState(dataclass) 转成图需要的 EmergencyFireGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_emergency_fire_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 周界态势 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布/能源态势/会议管理/消防态势对称：懒加载图，用图执行周界态势流程
# ============================================================
_emergency_perimeter_graph = None

async def get_emergency_perimeter_graph():
    """懒加载：首次调用时从 MCP 加载周界态势工具并编译图，之后复用"""
    global _emergency_perimeter_graph
    if _emergency_perimeter_graph is None:
        tools = await load_emergency_perimeter_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("周界 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _emergency_perimeter_graph = build_emergency_perimeter_graph(tools, llm=llm)
    return _emergency_perimeter_graph


async def run_emergency_perimeter_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行周界态势流程（与人员/安防/食堂/车辆/信息发布/能源态势/会议管理对称）：
      1. 把 IntentState(dataclass) 转成图需要的 EmergencyPerimeterGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_emergency_perimeter_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 设备态势 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布/能源态势/会议管理/消防态势对称：懒加载图，用图执行设备态势流程
# ============================================================
_device_status_graph = None

async def get_device_status_graph():
    """懒加载：首次调用时从 MCP 加载设备态势工具并编译图，之后复用"""
    global _device_status_graph
    if _device_status_graph is None:
        tools = await load_device_status_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("设备 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _device_status_graph = build_device_status_graph(tools, llm=llm)
    return _device_status_graph


async def run_device_status_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行设备态势流程（与人员/安防/食堂/车辆/信息发布/能源态势/会议管理/消防态势对称）：
      1. 把 IntentState(dataclass) 转成图需要的 DeviceStatusGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_device_status_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 综合态势总览 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布/能源态势/会议管理/消防态势/设备态势对称：
# 懒加载图，用图执行综合态势总览流程
# ============================================================
_compositive_overview_graph = None

async def get_compositive_overview_graph():
    """懒加载：首次调用时从 MCP 加载综合态势总览工具并编译图，之后复用"""
    global _compositive_overview_graph
    if _compositive_overview_graph is None:
        tools = await load_compositive_overview_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("综合态势总览 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _compositive_overview_graph = build_compositive_overview_graph(tools, llm=llm)
    return _compositive_overview_graph


async def run_compositive_overview_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行综合态势总览流程（与其它态势域对称）：
      1. 把 IntentState(dataclass) 转成图需要的 CompositiveOverviewGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_compositive_overview_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 孪生巡检 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布/能源态势/会议管理/消防态势/周界态势对称：
# 懒加载图，用图执行孪生巡检流程
# ============================================================
_twins_inspection_graph = None

async def get_twins_inspection_graph():
    """懒加载：首次调用时从 MCP 加载孪生巡检工具并编译图，之后复用"""
    global _twins_inspection_graph
    if _twins_inspection_graph is None:
        tools = await load_twins_inspection_tools()
        if not tools:
            # 空工具不入缓存：保持 None，下次查询自动重试加载（排查记录案例 9）
            logger.warning("孪生巡检 MCP 工具为空，本次不编译图，待下次查询重试")
            return None
        # 传入 llm,让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        _twins_inspection_graph = build_twins_inspection_graph(tools, llm=llm)
    return _twins_inspection_graph


async def run_twins_inspection_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行孪生巡检流程（与其它态势域对称）：
      1. 把 IntentState(dataclass) 转成图需要的 TwinsInspectionGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_twins_inspection_graph()
    if graph is None:
        # MCP 工具不可用：发明确错误，状态按完成态保留（done），下轮可重新分类重试（排查记录案例 9）
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)
        chunk = _safe_serialize({
            "event": "custom",
            "data": {"type": "error", "content": "MCP 工具暂时不可用，请稍后再试。"},
        })
        await websocket.send_text(json.dumps(chunk, ensure_ascii=False))
        return

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「昨天呢 / 那上周呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


# ============================================================
# 设备查询 LangGraph 执行助手
# 与人员/安防/食堂/车辆/信息发布/能源态势/会议管理/消防态势/设备态势/综合态势总览对称：
# 懒加载图，用图执行设备查询流程（设备列表 / 设备详情）
# ============================================================
_device_query_graph = None

async def get_device_query_graph():
    """懒加载：首次调用时从 MCP 加载设备查询工具并编译图，之后复用"""
    global _device_query_graph
    if _device_query_graph is None:
        tools = await load_device_query_tools()
        # 传入 llm，让 call_tool 节点用 LLM 组织 MCP 返回生成回答
        graph = build_device_query_graph(tools, llm=llm)
        # 工具没加载到（sidecar 未启动/地址不可达/超时）时不要把空工具图缓存下来，
        # 否则 sidecar 恢复后进程内仍然一直报「工具未加载」；下次查询会重新加载
        if tools:
            _device_query_graph = graph
        return graph
    return _device_query_graph


async def run_device_query_graph(websocket, state, user_id, session_id):
    """
    用 LangGraph 图执行设备查询流程（与其它域对称）：
      1. 把 IntentState(dataclass) 转成图需要的 DeviceQueryGraphState(TypedDict)
      2. ainvoke 跑图
      3. 把图更新后的 slots/ask_count/last_question 回写到会话状态
      4. 发送 events；有 ask 事件则保留状态等下一轮，否则标记 done 保留（供省略式追问继承）
    """
    graph = await get_device_query_graph()

    # 组装喂给图的输入状态
    graph_input = {
        "slots": state.slots,
        "missing_params": state.missing_params,
        "ask_count": state.ask_count,
        "unrelated_count": state.unrelated_count,
        "last_question": state.last_question,
        "original_query": state.original_query,
        "answer": None,
        "error": None,
        "done": state.done,
        "events": [],
    }
    print(f"[GRAPH INPUT] user={user_id}, session={session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state, streamed_answer = await _stream_graph_to_ws(websocket, graph, graph_input)

    print(f"[GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 图内多轮追问会更新这些字段，回写供下一轮 handle_reply 使用
    state.slots = final_state["slots"]
    state.missing_params = final_state["missing_params"]
    state.ask_count = final_state["ask_count"]
    state.last_question = final_state["last_question"]

    # 发送事件；存在 ask 事件说明进入追问，保留状态等待用户补充
    keep_state = False
    for chunk in final_state["events"]:
        # 回答已经按 token 流式推过：跳过收尾的完整 answer，避免重复显示
        data = chunk.get("data", {}) if chunk.get("event") == "custom" else {}
        if streamed_answer and data.get("type") == "answer":
            continue
        # 设备 list 存一份，下一轮「其中一个」才能跨通道解析；
        # 其他域没有 list 事件，这段是空操作。
        if data.get("type") == "list":
            from agent.loop.recent_entities import remember_entities
            remember_entities(user_id, str(session_id), data)
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if data.get("type") == "ask":
            keep_state = True

    if keep_state:
        session_state.set(user_id, session_id, state)
    else:
        # 查询已结束（已出答案或报错）：不清空状态，标记 done 留在会话中，
        # 供下一轮「那A栋呢」类省略式追问拼接上下文重新分类（情况 1.5）；
        # 靠 SessionStateManager 的 300 秒超时自动过期
        state.done = True
        state.missing_params = []
        session_state.set(user_id, session_id, state)


async def safe_send_message(websocket: WebSocket, message: dict):
    """安全地发送WebSocket消息，处理连接断开的情况"""
    try:
        # 最重要：先判断连接状态
        if not websocket.client_state.CONNECTED:
            return False
        
        await websocket.send_text(json.dumps(message, ensure_ascii=False))
        return True
    except (WebSocketDisconnect, RuntimeError, OSError):
        # 静默失败，不打冗余日志
        return False
    except Exception as e:
        logger.error(f"消息发送失败: {str(e)}")
        return False
# ============================================================
# 各业务域的 handler / graph 执行器映射
# 供「追问态新意图接管」复用情况 2 的新意图启动流程
# ============================================================
# ============================================================
# 收尾/告别语识别（排查记录案例 15）
# 「请问您还有其他问题吗？」→「没有了」这类回复是对开放问题的礼貌收尾，
# 不是可分类的业务查询：give_up 清空状态后它必然分类成 other，若不拦住
# 会掉进旧 pipeline 回生硬的「无法解决你的问题」；done 态也会被情况 1.5
# 拼接上轮问题把已完成的查询重新执行一遍。故在意图分发前整句匹配拦截。
# 整句匹配 + 长度上限，避免把「没有告警吗」「没有什么新闻」这类真查询误吞。
# ============================================================
_CONVERSATION_CLOSE_RE = re.compile(
    r"^(?:我说|就是|那个|额)*"                       # 口头铺垫（可无）
    r"(?:"
    r"没有(?:了|什么|啥|(?:其他|别的)(?:问题|的事?)?)?"   # 没有了/没有其他问题/没什么…
    r"|没了"
    r"|不用了?"
    r"|暂时没有"
    r"|木有了?"
    r"|再见"
    r"|拜拜"
    r"|谢谢"
    r"|辛苦了"
    r"|好的"
    r")"
    r"(?:谢谢|多谢|辛苦了)?"                          # 后置致谢（没有了谢谢）
    r"(?:[吧啦呀哦哈的了~～!！。,，]*)$"
)


def is_conversation_close(query: str) -> bool:
    """无任务态下，整句命中收尾/告别语时返回 True"""
    if not query or len(query.strip()) > 12:
        return False
    return bool(_CONVERSATION_CLOSE_RE.match(query.strip()))


# 省略式追问形状白名单（情况 1.5 放行条件，2026-09-23 用户裁定）：
# other 且上轮 done 的输入，只有「时间词/域动词 + 语气词」这种真正的
# 省略句才拼接上轮问题重新分类；其余 other（「今天日期」「今天是哪天」
# 「你好」等）一律直接走 other 兜底，不能被上轮问题拽回业务域把上轮
# 查询重跑一遍。背景（2026-09-23 冒烟）：车辆查询完成后问「今天是哪天」，
# 拼接「停车场还有多少空位 今天是哪天」被判回车辆域、停车数据重答一遍。
_ELLIPSIS_FOLLOWUP_RE = re.compile(
    r"^(?:那|再|就)?"                              # 指示前缀（那上周呢）
    r"(?:"
    # ① 时间词省略：昨天呢 / 那上周呢 / 今天早上呢
    r"(?:大前天|大后天|前天|后天|今天|明天|昨天|上周|本周|下周|上个月|上月|这个月|本月|下个月|下月|今年|去年|前年|刚才|现在|(?:今天|昨天|明天)?(?:早上|上午|中午|下午|晚上))"
    r"(?:的时候)?的?(?:呢|吗|么|怎么样|咋样|又如何|再看看|看看|又是多少|有多少)"
    # ② 域动词省略：出去的呢 / 那走了呢
    r"|(?:出去|进来|进入|离开|离园|入园|来了?|走了?)(?:的人)?的?(?:呢|人数|有多少|多少)"
    # ③ 时间+动词：昨天出去的呢 / 上周进来的呢
    r"|(?:大前天|大后天|前天|后天|今天|明天|昨天|上周|本周|下周|上个月|上月|这个月|本月|下个月|下月|今年|去年|前年|刚才|现在|(?:今天|昨天|明天)?(?:早上|上午|中午|下午|晚上))的?(?:出去|进来|进入|离开|离园|入园|来了?|走了?)(?:的人)?的?(?:呢|人数|有多少|多少)"
    r")"
    r"[吧呢吗啊呀]?$"
)


def is_ellipsis_followup(query: str) -> bool:
    """整句是省略式追问形状（「昨天呢」「那上周呢」「出去的呢」）时返回 True。

    情况 1.5 的放行白名单：other 输入只有长得像省略追问才拼接上轮
    问题重新分类；其余 other 直接走 other 兜底（用户裁定：所有意图
    都不包含就直接进 other）。
    """
    if not query or len(query.strip()) > 12:
        return False
    q = re.sub(r"[\s，,。.!！?？~～]+$", "", query.strip())
    return bool(_ELLIPSIS_FOLLOWUP_RE.fullmatch(q))


# 各域抽取器的子类型兜底值（与 slots.py 各 extract_*_slots 的初始值对齐）：
# 省略式追问（情况 1.5）本轮抽到这些值说明输入本身不含子类型信息
# （如「昨天呢」），才继承上轮子类型；本轮明确抽出具体子类型
# （如「出去呢」→ leave）时以本轮为准（排查记录案例 13 / 案例 17）
_SUBTYPE_FALLBACKS = {
    "query_type": {"count", "basic_info", "device_list"},
    "event_type": {"count", "alarm_list", "week_menu", "info_view"},
}


MODULE_HANDLERS = {
    "person_status": PersonStatusHandler,
    "security_status": SecurityStatusHandler,
    "canteen_status": CanteenStatusHandler,
    "vehicle_status": VehicleStatusHandler,
    "information_status": InformationStatusHandler,
    "energy_status": EnergyStatusHandler,
    "emergency_fire": EmergencyFireHandler,
    "emergency_perimeter": EmergencyPerimeterHandler,
    "meeting_status": MeetingStatusHandler,
    "device_status": DeviceStatusHandler,
    "compositive_overview": CompositiveOverviewHandler,
    "device_query": DeviceQueryHandler,
    "twins_inspection": TwinsInspectionHandler,
}

MODULE_RUNNERS = {
    "person_status": run_person_status_graph,
    "security_status": run_security_status_graph,
    "canteen_status": run_canteen_status_graph,
    "vehicle_status": run_vehicle_status_graph,
    "information_status": run_information_status_graph,
    "energy_status": run_energy_status_graph,
    "emergency_fire": run_emergency_fire_graph,
    "emergency_perimeter": run_emergency_perimeter_graph,
    "meeting_status": run_meeting_status_graph,
    "device_status": run_device_status_graph,
    "compositive_overview": run_compositive_overview_graph,
    "device_query": run_device_query_graph,
    "twins_inspection": run_twins_inspection_graph,
}

# 业务域模块名（场景控制不在其中，走独立通道）
BUSINESS_MODULES = tuple(MODULE_HANDLERS)


async def start_module_flow(websocket, query: str, module: str, user_id: str, session_id,
                            slots: dict = None, original_query: str = None) -> None:
    """
    启动某业务域的全新查询流程（与情况 2 的新意图分支同构）：
      1. 用对应 handler 抽取初始 slots 与缺失参数
      2. 创建会话状态
      3. 用对应 LangGraph 图执行（内部会回写/保留会话状态）

    slots / original_query：省略式追问的继承式启动可选传入——
      slots 由调用方用本轮输入单独抽取（拼接串整体抽槽会把实体查成上轮的）；
      original_query 固定传首轮原话（拼接串回写会滚雪球，稀释后续分类得分）。
      缺省时维持现状：从 query 抽取、原话即 query。
    """
    handler = MODULE_HANDLERS[module]()
    if slots is None:
        slots = await handler.extract_slots(query)
    missing = handler._get_missing_params(slots)

    state = IntentState(
        module=module,
        slots=slots,
        missing_params=missing,
        ask_count=0,
        unrelated_count=0,
        original_query=original_query or query,
        done=False
    )
    session_state.set(user_id, session_id, state)

    await MODULE_RUNNERS[module](websocket, state, user_id, session_id)


# ============================================================
# UE 3D 场景控制（MCP sidecar /mcp/scene）
# ------------------------------------------------------------
# 链路：前端 WS hello 声明 scene session → 聊天请求 payload 带上该 id
#       → app.py 取出 → SceneMcpClient 以 X-Session-Id 头逐请求调用
#       → sidecar 通过自己的 WS 把动作帧推给对应场景页面。
# 红线：X-Session-Id 只能来自前端/会话状态，绝不能让 LLM 生成或补全。
# ============================================================
_scene_client = None
_scene_graph = None


# 「这层 / 当前层 / 本层」需要场景页的当前楼层。前端没带 floor 时，
# 向场景 MCP 的 get_scene_state 读一次（只读缓存，不下发动作）。
async def _resolve_floor_context(
    query: str,
    payload: dict,
    scene_session_id: Optional[str],
) -> str:
    """把「这层 / 当前层」替换成具体楼层；拿不到就原样返回。"""
    from agent.floor_context import (
        FLOOR_CONTEXT_RE,
        parse_scene_floor,
        payload_floor,
        replace_floor_context,
    )

    text = query or ""
    if not FLOOR_CONTEXT_RE.search(text):
        return text
    floor = payload_floor(payload)
    if floor is None and scene_session_id:
        try:
            client = _scene_client
            if client is None and _scene_mcp_url():
                await get_scene_graph()
                client = _scene_client
            if client is not None:
                raw = await asyncio.wait_for(
                    client.get_scene_state(scene_session_id), timeout=2.0
                )
                floor = parse_scene_floor(raw)
        except Exception as e:
            logger.info(f"[场景] 取当前楼层失败，按原话继续: {e}")
    return replace_floor_context(text, floor)


def _extract_scene_session_id(payload: dict) -> Optional[str]:
    """从前端 payload 里取场景页面会话 id（即业务路由头 X-Session-Id 的值）。

    前端字段命名未完全统一，这里兼容常见几种驼峰/下划线写法；
    取不到返回 None，sidecar 会走单场景会话兜底。
    """
    for key in (
        "scene_session_id", "sceneSessionId", "sceneId", "scene_id",
        "X-Session-Id", "x_session_id",
    ):
        value = payload.get(key)
        if value:
            return str(value)
    return None


_scene_url_cache = None


def _scene_mcp_url() -> str:
    """场景服务地址：优先环境变量，其次 mcp_server_config.yaml 的 scene 条目

    结果缓存：场景控制现在参与每轮意图分流，避免每条消息都读一遍 yaml。
    没配置时返回空串，分流逻辑据此关闭场景自动识别。
    """
    global _scene_url_cache
    if _scene_url_cache is not None:
        return _scene_url_cache
    url = os.getenv("SCENE_MCP_URL")
    if not url:
        try:
            from mcp_client.mcp_loader import load_mcp_config
            conf = load_mcp_config(os.path.join(BASE_DIR, "mcp_client", "mcp_server_config.yaml"))
            url = ((conf.get("scene") or {}).get("url")) or ""
        except Exception as e:
            logger.warning(f"读取 scene MCP 配置失败(仅场景控制不可用): {e}")
            url = ""
    _scene_url_cache = url
    return url


async def get_scene_graph():
    """懒加载场景控制图（懒握手：sidecar 未就绪不影响服务启动）"""
    global _scene_graph, _scene_client
    if _scene_graph is None:
        url = _scene_mcp_url()
        if not url:
            logger.warning("未配置 scene MCP 地址，场景控制不可用")
            return None
        _scene_client = SceneMcpClient(url)
        _scene_graph = build_scene_control_graph(_scene_client, llm=llm)
        logger.info(f"SceneControlGraph创建成功: {url}")
    return _scene_graph


# ============================================================
# 启动预热：把首个用户要付的握手/工具加载成本挪到后台
#   - 场景：MCP initialize + tools/list（首次场景指令不再等握手）
#   - 业务：各域图编译 + MCP 工具加载（首次查询不再等 15s 工具加载）
# 可用 PREWARM_ON_STARTUP=0 关闭。
# ============================================================
_prewarm_tasks = []

_BUSINESS_GRAPH_GETTERS = (
    ("person_status", get_person_status_graph),
    ("security_status", get_security_status_graph),
    ("canteen_status", get_canteen_status_graph),
    ("vehicle_status", get_vehicle_status_graph),
    ("information_status", get_information_status_graph),
    ("energy_status", get_energy_status_graph),
    ("meeting_status", get_meeting_status_graph),
    ("emergency_fire", get_emergency_fire_graph),
    ("emergency_perimeter", get_emergency_perimeter_graph),
    ("device_status", get_device_status_graph),
    ("compositive_overview", get_compositive_overview_graph),
    ("twins_inspection", get_twins_inspection_graph),
    ("device_query", get_device_query_graph),
)


async def _watch_session_pool() -> None:
    """每分钟打一次会话池大小（T16 的临时观察手段）。

    两处会话存储都没有容量上限；`session_state` 的过期只在**被访问时**才清理，
    过期后没人再访问的会话不会释放。有这行日志就能看出是真增长还是理论风险。
    上了 Redis（T15）之后可以删掉。
    """
    from agent.loop import ws_bridge
    from memory.session_state import session_state

    while True:
        await asyncio.sleep(60)
        try:
            logger.info(
                "[session] states=%d loop_sessions=%d",
                len(session_state.states),
                len(ws_bridge._sessions),
            )
        except Exception as e:  # 统计失败不能影响服务
            logger.warning(f"[session] 会话池统计失败（忽略）: {e}")


def _start_prewarm() -> None:
    if os.getenv("PREWARM_ON_STARTUP", "1").strip().lower() in ("0", "false", "off", "no"):
        logger.info("[startup] PREWARM_ON_STARTUP 已关闭，跳过预热")
        return
    _prewarm_tasks.append(asyncio.create_task(_prewarm_scene_mcp()))
    _prewarm_tasks.append(asyncio.create_task(_prewarm_business_graphs()))


async def _prewarm_scene_mcp() -> None:
    try:
        graph = await get_scene_graph()
        if graph is None or _scene_client is None:
            return
        # 首轮 initialize + tools/list 一次付清；失败只告警，不影响服务
        await asyncio.wait_for(_scene_client.list_tools(), timeout=8.0)
        logger.info("[startup] 场景 MCP 预热完成")
    except Exception as e:
        logger.warning(f"[startup] 场景 MCP 预热失败（不影响启动）: {e}")


async def _prewarm_business_graphs() -> None:
    for name, getter in _BUSINESS_GRAPH_GETTERS:
        try:
            graph = await getter()
            if graph is None:
                logger.warning(f"[startup] {name} 图预热跳过（MCP 工具为空）")
            else:
                logger.info(f"[startup] {name} 图预热完成")
        except Exception as e:
            # 单个域失败不能影响其他域和服务启动
            logger.warning(f"[startup] {name} 图预热失败（忽略）: {e}")
        await asyncio.sleep(0)


# 新的设备查询（「7楼得设备」「2楼的门禁」）不是场景追问的补答，
# 不能被 `_scene_followup_pending` 拦下来交给旧业务链路。
_DEVICE_QUERY_HINT = re.compile(
    r"设备|监控|摄像头|画面|视频|门禁|道闸|梯控|广播|电表|水表"
)


def _scene_followup_pending(user_id: str, session_id: str, query: str) -> bool:
    """上一轮场景追问还没结束、本轮像是补答 → 交回场景通道处理。

    loop 链路在场景分支之前，不挡一下会把「第三个」「这个」当成新问题，
    模型手上没有候选清单，只能回一句"没有可对应的内容"。
    """
    prev = session_state.get(user_id, session_id)
    if prev is None or prev.module != "scene_control" or prev.done:
        return False
    text = (query or "").strip()
    if not text:
        return False
    # 「7楼有哪些监控」也是短句，但它是在要清单、不是在补答参数。
    # 放给 loop，否则会被拼回场景通道，回用户一句"选哪台设备"。
    from agent.loop.router import asks_for_list

    if asks_for_list(text):
        return False
    # 「7楼得设备」是新的设备查询，不是“选哪台设备”的补答；
    # 明确带场景动作词（打开2楼的监控）时仍按场景追问处理。
    if _DEVICE_QUERY_HINT.search(text) and not has_strong_scene_cue(text):
        return False
    # 短句（「第三个」「7F中通道东向西」）或序号/指代开头，都算补答
    return len(text) <= 12 or bool(re.match(r"^(第|这|那|\d)", text))


# 多步/流程类场景指令：一次只能执行一个动作，不能静默降级成单步。
# 与 graph/scene_control_langgraph.py 的 _MULTI_STEP_RE 保持同口径。
_SCENE_MULTI_STEP_RE = re.compile(
    r"一层一层|一层层|逐层|逐个|依次|挨个|每一层|每层|从下往上|从上往下|循环|自动巡游"
)
# 多步判定只认楼层切换/巡游类动词；「依次打开每层监控」这类由
# has_strong_scene_cue 负责，避免把「显示每层的设备」这种清单问法抢到场景。
_SCENE_ACTION_WORD_RE = re.compile(r"切|换|巡")
# 数据词否决：带“多少/统计/清单”的多步问法是业务查询，不能抢到场景。
_SCENE_DATA_VETO_RE = re.compile(
    r"数据|统计|数量|多少|在线率|占比|排名|趋势|报表|明细|清单|列表|情况|记录|日志|台账"
)


def _is_new_scene_instruction(query: str) -> bool:
    """追问态下的这句话，是不是一条新的场景指令（而不是对上一问的补答）。

    典型：「按楼层一层一层从下往上切楼」「重置视角」「打开7楼监控」。
    这些不能拼进上一轮追问，否则旧参数会污染本轮规划。
    """
    text = (query or "").strip()
    if not text:
        return False
    if _SCENE_MULTI_STEP_RE.search(text) and _SCENE_ACTION_WORD_RE.search(text) \
            and not _SCENE_DATA_VETO_RE.search(text):
        return True
    return has_strong_scene_cue(text)


def _business_followup_pending(user_id: str, session_id, query: str) -> bool:
    """业务域正在等参数，且本轮像是补值 → 优先交给业务追问，别被 loop/场景截胡。

    典型：业务问「查哪一层」→ 用户回「三楼」。如果没有这条，loop 会先跑，
    裸楼层可能被场景向量接走（UE-FAIL-006）。
    """
    prev = session_state.get(user_id, session_id)
    if prev is None or prev.done or prev.module not in BUSINESS_MODULES:
        return False
    text = (query or "").strip()
    if not text:
        return False
    # 明确的新场景指令 / 要清单，不算补值
    if _is_new_scene_instruction(text):
        return False
    from agent.loop.router import asks_for_list

    if asks_for_list(text):
        return False
    return len(text) <= 12 or bool(re.match(r"^(第|这|那|\d)", text))


# 场景动作常以设备名称指代点位（「打开7F西通道监控」），而 scene_show_camera
# 要的是点位 tag = 设备编号。这里用设备台账（走 device_query 的缓存）把名字换成编号：
#   唯一命中 → 注入 slots.device_tag，场景图直接用，不再追问；
#   多台/没有 → 回一句追问，引导用户补设备类型或编号。
# 设备线索判定已挪到 scene_resolve.has_device_reference（要区分"视角指令"和"点设备"）
# 话术里已经有设备编码的，不用再解析
_DEVICE_CODE_HINT = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}")
_scene_device_toolbox = None


async def _resolve_scene_device_tag(
    query: str,
    candidates: Optional[list] = None,
) -> tuple[Optional[str], Optional[str], list]:
    """把场景话术里的设备名解析成点位 tag（逻辑见 agent/loop/scene_resolve.py）。

    :param candidates: 上一轮追问时列给用户的候选，用来解析「第三个」「这个」
    :return: (tag, 追问话术, 候选列表)，tag 与追问话术互斥。
    """
    global _scene_device_toolbox
    from agent.loop.runtime import McpToolbox
    from agent.loop.scene_resolve import resolve_scene_device_tag

    if _scene_device_toolbox is None:
        _scene_device_toolbox = McpToolbox()
    return await resolve_scene_device_tag(_scene_device_toolbox, query, candidates)

async def run_scene_control_graph(websocket, query: str, user_id: str, session_id,
                                  scene_session_id: Optional[str] = None,
                                  resolve_query: Optional[str] = None) -> None:
    """
    执行一轮 UE 场景控制。

    :param query: 本轮要规划的话术（追问轮由调用方把上一轮原话拼进来，给规划器看）
    :param scene_session_id: 前端声明的场景页面会话，逐请求注入 X-Session-Id
    :param resolve_query: 解析设备名用的话术，默认同 query。
        追问轮里 query 是拼接句（「打开7F西侧的监控 打开7F西通道西向东监控」），
        拿它去抽设备名会抽出整句、永远匹配不到，所以必须传本轮原话。
    """
    # 追问时把候选转成结构化列表（可点），见下面的 clarify 分支
    from agent.loop.scene_resolve import clarify_entities, clarify_headline
    from agent.loop.scene_resolve import ESCAPE_CLARIFY, has_device_reference

    graph = await get_scene_graph()
    if graph is None:
        await websocket.send_text(json.dumps({
            "event": "custom",
            "data": {"type": "error", "content": "场景服务未配置或不可用，请稍后重试。"},
        }, ensure_ascii=False))
        await websocket.send_text(json.dumps({
            "event": "custom", "data": {"type": "done"},
        }, ensure_ascii=False))
        return

    # 追问态：继承上一轮的首问原话（拼接串回写会滚雪球）和追问次数
    prev = session_state.get(user_id, session_id)
    ask_count = 0
    persist_query = query
    last_question = ""
    if prev is not None and prev.module == "scene_control" and not prev.done:
        ask_count = prev.ask_count
        persist_query = prev.original_query or query
        last_question = prev.last_question
        if not scene_session_id:
            scene_session_id = (prev.slots or {}).get("scene_session_id")

    # 名称 → 点位 tag：scene_show_camera 要的是设备编号，用户通常只说名字。
    # 解析不出来（多台/没有）就发一句追问，让用户补设备类型或编号，别让场景图瞎猜。
    # 追问时把候选存进 slots，用户下一轮说「第三个」「这个」时据此解析。
    scene_slots = {"scene_session_id": scene_session_id} if scene_session_id else {}
    prev_candidates = []
    if prev is not None and prev.module == "scene_control":
        prev_candidates = (prev.slots or {}).get("device_candidates") or []
    # 上一轮是业务/loop 列出的设备清单时，场景会话里没有候选。
    # 从跨通道的“最近一次清单”补上，用户说「其中一个 / 第三个」才有对象。
    if not prev_candidates:
        from agent.loop.recent_entities import (
            get_recent_entities, recent_entities_to_rows,
        )
        snapshot = get_recent_entities(user_id, str(session_id))
        if snapshot:
            prev_candidates = recent_entities_to_rows(snapshot)
            if prev_candidates:
                logger.info(
                    f"[场景] 使用最近一次清单作候选：{len(prev_candidates)} 台"
                )

    # 有候选时也要走解析：用户可能只回「第三个」，句子里没有设备类型词
    # 只有本轮真说了设备线索才去查台账。追问态下「切回整栋楼」这类视角指令
    # 之前也会被拉去查全表，回用户一句「匹配到 268 台设备」。
    asks_device = resolve_query or query
    needs_device = bool(asks_device) and has_device_reference(asks_device)
    if needs_device and not _DEVICE_CODE_HINT.search(query):
        try:
            device_tag, clarify, candidates = await _resolve_scene_device_tag(
                resolve_query or query, prev_candidates
            )
        except Exception as e:
            logger.warning(f"[场景] 设备名称解析失败，交给场景图追问: {e}")
            device_tag, clarify, candidates = None, None, prev_candidates
        if clarify:
            # 追问出口：用户既没说序号也没说设备名 → 清状态、放开追问，
            # 否则下一句又会被当成补答，形成死循环。
            if clarify == ESCAPE_CLARIFY:
                session_state.clear(user_id, session_id)
                await websocket.send_text(json.dumps({
                    "event": "custom", "data": {"type": "ask", "question": clarify},
                }, ensure_ascii=False))
                await websocket.send_text(json.dumps({
                    "event": "custom", "data": {"type": "done"},
                }, ensure_ascii=False))
                return
            if candidates:
                scene_slots["device_candidates"] = candidates
                # 候选也给结构化列表：前端渲染成可点设备标签，点一下直接开画面。
                # 同时把追问话术里的候选明细行去掉，避免和标签重复。
                entities = clarify_entities(clarify, candidates)
                if entities:
                    payload = entities.to_dict()
                    from agent.loop.recent_entities import remember_entities
                    remember_entities(user_id, str(session_id), payload)
                    await websocket.send_text(json.dumps({
                        "event": "custom",
                        "data": {"type": "list", **payload},
                    }, ensure_ascii=False))
                    clarify = clarify_headline(clarify) or clarify
            await websocket.send_text(json.dumps({
                "event": "custom", "data": {"type": "ask", "question": clarify},
            }, ensure_ascii=False))
            await websocket.send_text(json.dumps({
                "event": "custom", "data": {"type": "done"},
            }, ensure_ascii=False))
            session_state.set(user_id, session_id, IntentState(
                module="scene_control",
                slots=dict(scene_slots),
                missing_params=[],
                ask_count=ask_count,
                unrelated_count=0,
                last_question=clarify,
                original_query=persist_query,
                done=False,
            ))
            return
        if device_tag:
            scene_slots["device_tag"] = device_tag

    graph_input = {
        "slots": scene_slots,
        "missing_params": [],
        "ask_count": ask_count,
        "unrelated_count": 0,
        "last_question": last_question,
        "original_query": query,
        "current_query": resolve_query or query,
        "answer": None,
        "error": None,
        "done": False,
        "events": [],
        "scene_session_id": scene_session_id,
        "plan": None,
        "tool_result": None,
    }
    print(f"[SCENE GRAPH INPUT] user={user_id}, session={session_id}, scene_session={scene_session_id}")
    print(json.dumps(graph_input, ensure_ascii=False, default=str))

    final_state = await graph.ainvoke(graph_input)

    print(f"[SCENE GRAPH OUTPUT] user={user_id}, session={session_id}")
    print(json.dumps(final_state, ensure_ascii=False, default=str))

    # 发事件；出现 ask 说明在追问，保留状态等用户补充，否则标记 done 留作上下文
    keep_state = False
    for chunk in final_state.get("events", []):
        text = _safe_serialize(chunk)
        await websocket.send_text(json.dumps(text, ensure_ascii=False))
        if chunk.get("event") == "custom" and chunk.get("data", {}).get("type") == "ask":
            keep_state = True

    new_state = IntentState(
        module="scene_control",
        slots={"scene_session_id": scene_session_id} if scene_session_id else {},
        missing_params=[],
        ask_count=final_state.get("ask_count") or 0,
        unrelated_count=0,
        last_question=final_state.get("last_question") or "",
        original_query=persist_query,
        done=not keep_state,
    )
    session_state.set(user_id, session_id, new_state)


# 上传图片接口
@app.post("/upload/image")
async def upload_image(file: UploadFile = File(...)):
    # 生成唯一文件名，防止重名
    ext = file.filename.split(".")[-1]
    filename = f"{uuid.uuid4()}.{ext}"
    save_path = os.path.join(UPLOAD_FOLDER, filename)

    # 保存图片
    with open(save_path, "wb") as f:
        f.write(await file.read())

    # 返回可访问的URL
    image_url = f"{BASE_URL}/uploads/{filename}"
    return {
        "image_url": image_url,
        "filename": filename
    }

'''
对话智能体
user_id - 用户id，必填
session_id - 会话id，可以为空，为空就新建session
'''
@app.websocket("/chat/{user_id}/{session_id}")
async def agent_ws(websocket: WebSocket, user_id: str, session_id: Optional[str] = None):
    # 在线连接计数：连接建立即登记，断开（含异常/提前 return）一定注销。
    # 包一层而不是散落在内部 return 点，少一个出口就少一处泄漏。
    conn_id = register_connection(user_id)
    try:
        await _agent_ws_impl(websocket, user_id, session_id)
    finally:
        unregister_connection(conn_id)


async def _agent_ws_impl(websocket: WebSocket, user_id: str, session_id: Optional[str] = None):
    await websocket.accept()# 接受客户端WebSocket连接
    # 计时代理：统计首字时长/总时长，识别 answer 与 done 事件（见 utils/turn_timer.py）
    websocket = TurnTimedWebSocket(websocket)

    # 新对话，生成新的sessionid
    if (not session_id):
        session_id = uuid.uuid4()
        
    thread_id = f'{user_id}-{session_id}'# 会话唯一标识（用户+会话，隔离不同对话上下文）
    
    tools = await load_tools()# 异步加载Agent工具集（如搜索、计算器、数据库等）
    
    '''
    @@@@@ # 创建LangGraph核心流水线（信息核验Agent）
    '''
    try:
        rag_pipeline = await InfoDoubleCheckPipeline.create(
            llm=llm,
            tools=tools,
            user_id=user_id,
            session_id=session_id,
            use_evaluator=False # 是否启用结果评估器（可选
        )
        logging.info("chatPipeline创建成功")
    except Exception as e:
        error_msg = f"Pipeline创建失败：{str(e)}"
        logging.error(error_msg)
        await websocket.send_text(json.dumps({
            "type": "error",
            "message": error_msg,
            "code": "PIPELINE_CREATE_FAILED"
        }))
        await websocket.close()
        return

    # 知识库直连管线不在这里创建：它是全局共享的，按配置版本号懒重建，
    # 见 _ensure_kb_pipeline()。这样 KB_* 改动下一轮对话就生效，不需要重连。
    # 上一轮执行期间又收到的消息（用户抢着补一句），按顺序在这一轮结束后处理
    pending_payloads: list = []
    # 收包单独一个 task，主循环只从队列取：本轮还在跑时也能读到 stop，
    # 而且取消的只是 Queue.get()，不会损坏 socket（见 _await_turn_with_stop 注释）
    inbox: asyncio.Queue = asyncio.Queue()

    async def _pump_incoming() -> None:
        try:
            while True:
                await inbox.put(await websocket.receive_text())
        except Exception:
            # 客户端断开 / 连接异常：塞一个 None 让主循环退出
            await inbox.put(None)

    pump_task = asyncio.create_task(_pump_incoming())
    while True:
        try:
            if pending_payloads:
                payload = pending_payloads.pop(0)
                if payload is None:
                    logging.info(f"客户端已断开 -- {user_id}-{session_id}")
                    websocket.abort_turn()
                    pump_task.cancel()
                    return
            else:
                # 接收客户端发送的JSON数据（格式：{"query": "用户问题"}）
                raw = await inbox.get()
                if raw is None:
                    logging.info(f"客户端已断开 -- {user_id}-{session_id}")
                    websocket.abort_turn()
                    pump_task.cancel()
                    return
                payload = json.loads(raw)
            # 停止指令不是一轮查询：本轮之外收到就直接告诉用户没有在跑的请求
            if str(payload.get("type") or "").lower() == "stop":
                await websocket.send_text(json.dumps({
                    "event": "custom",
                    "data": {"type": "answer", "content": "已收到停止请求，当前没有进行中的查询。"},
                }, ensure_ascii=False))
                await websocket.send_text(json.dumps({"status": "done"}))
                continue
            # 从 payload 中获取用户输入
            query = payload.get("query", "")
            # Token 埋点：标记这一轮的身份。loop 用 create_task 启动时会继承
            # 当前上下文，所以下游不需要再层层传 user/session；每轮换一个
            # request_id，用来把同一轮里的多次模型调用聚合成一次提问。
            set_turn(
                request_id=uuid.uuid4().hex,
                user_id=user_id,
                session_id=str(session_id),
                source="graph",
            )
            # 开始计时：done/error 时写一行 t_chat_event（首字时长 + 总时长）
            websocket.begin_turn()
            # 每轮开头打一行：谁、哪个会话、问了什么（排查时全靠它对齐时间线）
            logging.info(
                f"[chat] 收到提问 user={user_id} session={session_id} "
                f"mode={payload.get('mode') or 'agent'} query={query!r}"
            )

            # ============================================================
            # 知识库问答模式：前端切到"知识库问答"后 payload 带 mode=kb，
            # 跳过下面的意图识别/会话状态，直接走知识库直连管线
            # ============================================================
            if payload.get("mode") == "kb" and query:
                try:
                    kb_pipeline = await _ensure_kb_pipeline()
                except Exception as exc:
                    logger.error(f"知识库管线不可用: {exc}")
                    await websocket.send_text(json.dumps({
                        "event": "custom",
                        "data": {"type": "error", "content": "知识库服务未就绪，请稍后重试或切回智能体问答。"}
                    }, ensure_ascii=False))
                    await websocket.send_text(json.dumps({"status": "done"}))
                    continue

                # 本轮来源改为 kb：同一 request_id 下，知识库链路的 token 单独归因
                set_turn(source="kb")
                async for chunk in kb_pipeline.astream_run(query, user_id, session_id):
                    text = _safe_serialize(chunk)
                    # 过滤 token 级事件，与主流程的转发口径一致
                    if text.get("event") != "token":
                        await websocket.send_text(json.dumps(text, ensure_ascii=False))
                await websocket.send_text(json.dumps({"status": "done"}))
                logging.info(f"kb answer done -- {user_id}-{session_id}")
                continue

            # 「这层 / 当前层」需要场景页的当前楼层：
            # 前端可以在聊天 payload 里带 floor；没带就向场景 MCP 读一次
            # get_scene_state（只读缓存）。拿不到就保持原话，由业务侧追问。
            if query:
                _scene_sid_for_floor = _extract_scene_session_id(payload)
                if not _scene_sid_for_floor:
                    _prev_floor = session_state.get(user_id, session_id)
                    if _prev_floor and _prev_floor.module == "scene_control":
                        _scene_sid_for_floor = (_prev_floor.slots or {}).get("scene_session_id")
                resolved_query = await _resolve_floor_context(
                    query, payload, _scene_sid_for_floor
                )
                if resolved_query != query:
                    logging.info(
                        f"[场景] 当前楼层补全: {query!r} → {resolved_query!r}"
                    )
                    query = resolved_query

            # ============================================================
            # Loop Agent 灰度（新链路）
            # 命中条件：payload.mode=loop，或灰度比例/白名单命中
            # 任何异常都回落旧链路，存量功能不受影响
            # 配置见 docs/loop-agent-改造文档.md 第 8 节
            # ============================================================
            if query:
                try:
                    from agent.loop.rollout import get_rollout
                    from agent.loop.ws_bridge import handle_chat as loop_handle_chat

                    loop_decision = get_rollout().decide(
                        user_id, str(session_id), payload.get("mode")
                    )
                    # 场景追问态（上轮列了候选等用户选）优先交回场景通道：
                    # 否则 loop 会把「第三个」「这个」当成新问题，模型手上没有清单。
                    if loop_decision.enabled \
                            and not _scene_followup_pending(user_id, session_id, query) \
                            and not _business_followup_pending(user_id, session_id, query):
                        # 本轮放任务里跑，主循环趁机继续收消息 →
                        # 用户点"停止"能立刻置 cancel，不用等这一轮跑完
                        turn_task = asyncio.create_task(
                            loop_handle_chat(
                                websocket, query, user_id, str(session_id), llm, loop_decision
                            )
                        )
                        from agent.loop.ws_flow import await_turn_with_stop

                        loop_handled = await await_turn_with_stop(
                            turn_task, user_id, str(session_id), inbox, pending_payloads
                        )
                        if loop_handled:
                            continue
                except Exception as loop_err:
                    logging.error(
                        f"[loop] 灰度链路异常，回落旧链路: {loop_err} query={query!r}",
                        exc_info=True,
                    )

            # ============================================================
            # UE 3D 场景控制（MCP sidecar /mcp/scene）
            # 场景指令和业务查询共用同一个聊天入口，自动识别（先于业务状态机）：
            #   ① payload.mode == "scene"：显式模式，保留给前端/脚本强制走场景；
            #   ② 上一轮场景指令正在等参数（追问态）；
            #   ③ 本轮同时判业务意图与场景意图，命中场景就分流：
            #      · 业务意图为 other → 直接走场景；
            #      · 业务域也命中时，只有出现明确场景操作词、或场景分比业务分
            #        高出 SCENE_ROUTE_MARGIN 才走场景，避免「摄像头在线率」
            #        「各防区告警统计」这类问法被场景通道抢走；
            #   ④ 未配置 scene.url 时自动识别自动关闭，只保留显式 mode=scene。
            # ============================================================
            scene_session_id = _extract_scene_session_id(payload)
            scene_prev = session_state.get(user_id, session_id)
            # 同一场景页面的会话在 300s 内稳定：payload 没带时沿用上轮记录的
            if not scene_session_id and scene_prev and scene_prev.module == "scene_control":
                scene_session_id = (scene_prev.slots or {}).get("scene_session_id")
            scene_waiting = bool(
                scene_prev and scene_prev.module == "scene_control" and not scene_prev.done
            )
            # 追问态下用户下了新指令（重置视角 / 打开某监控 / 多步流程）：
            # 不能把新指令拼进旧追问，否则上一轮的设备/楼层参数会污染本轮规划。
            if scene_waiting and _is_new_scene_instruction(query):
                logging.info(f"[场景] 追问态下收到新指令，放弃旧追问: {query!r}")
                session_state.clear(user_id, session_id)
                scene_prev = None
                scene_waiting = False
            route_to_scene = False
            scene_query = query
            # 自动识别时顺带算出的业务意图，供下面复用，避免重复编码
            precomputed_top_intent = None

            if query and payload.get("mode") == "scene":
                route_to_scene = True
            elif query and scene_waiting:
                # 追问轮：拼上一轮首问原话再判意图，避免单看参数值（如「3 楼」）判不出来
                merged_query = f"{scene_prev.original_query} {query}"
                try:
                    route_to_scene = await is_scene_control_intent(merged_query)
                except Exception as e:
                    logging.warning(f"[场景分流] 意图判定失败，维持追问: {e}")
                    route_to_scene = True  # 判定失败时仍按追问处理，由场景图兜底

                if not route_to_scene and len(query) <= 12:
                    # 短回答（「3楼」「A-01」「第二个」）大概率是在补参数：
                    # 只要没明确落到别的业务域，就继续交给场景图（它内部会再确认）
                    try:
                        other_intent = (await classify_intent(query))["intent"]
                    except Exception:
                        other_intent = "other"
                    route_to_scene = other_intent not in MODULE_HANDLERS

                # 「7楼有哪些监控」这类是在要清单，不是补答场景追问：
                # 不拦的话会拿上一轮场景上下文再问一次"选哪台设备"。
                from agent.loop.router import asks_for_list

                if route_to_scene and asks_for_list(query):
                    route_to_scene = False

                if route_to_scene:
                    scene_query = merged_query
                else:
                    # 用户跑题去问别的业务域了：放弃场景追问，交回主流程
                    session_state.clear(user_id, session_id)
            elif query:
                # 无显式模式/无场景追问：业务查询与场景指令混在一起，自动分流
                business_waiting = bool(
                    scene_prev and not scene_prev.done
                    and scene_prev.module in BUSINESS_MODULES
                )
                intent_info = None
                try:
                    intent_info = await classify_intent_with_scene(query)
                except Exception as e:
                    logging.warning(f"[场景分流] 意图判定失败，按业务问答处理: {e}")

                if intent_info is not None:
                    precomputed_top_intent = intent_info["intent"]
                    scene_available = bool(_scene_mcp_url())
                    if should_route_scene(intent_info, query) and scene_available:
                        # 业务追问中的简短补参（「3楼」「A-01」）不被场景截胡，
                        # 除非本轮是明确的场景操作（切到3楼/重置视角…）
                        if business_waiting and len(query.strip()) <= 6 \
                                and not has_strong_scene_cue(query):
                            route_to_scene = False
                        else:
                            route_to_scene = True
                    logging.info(
                        f"[场景分流] query={query}, business={intent_info['intent']}"
                        f"({intent_info['score']:.4f}), scene={intent_info['scene_score']:.4f},"
                        f" biz_center={intent_info.get('business_query_score', -1.0):.4f},"
                        f" matched={intent_info['scene_matched']}, route={route_to_scene}"
                    )

                # 多步/流程类场景指令：分类器很可能给 other，但必须交给场景图
                # 回“一次只能做一步”的能力话术，不能掉到业务兜底。
                if _SCENE_MULTI_STEP_RE.search(query) \
                        and _SCENE_ACTION_WORD_RE.search(query) \
                        and not _SCENE_DATA_VETO_RE.search(query) \
                        and _scene_mcp_url():
                    route_to_scene = True

            if route_to_scene:
                await run_scene_control_graph(
                    websocket, scene_query, user_id, session_id, scene_session_id,
                    # 设备名一律用本轮原话解析：scene_query 可能是拼接句
                    resolve_query=query,
                )
                continue

            # ============================================================
            # 人员态势 / 安防态势 MVP 分支
            # 先判断是否有正在进行的追问状态
            # 再判断是否为新的人员/安防态势意图
            # 否则走原有 pipeline
            # ============================================================
            active_state = session_state.get(user_id, session_id)

            # 区分两种留状态的情况：
            #   追问态   = 有状态且未完成（系统在等用户补充参数）→ 走情况 1 追问分支
            #   已完成态 = 上一轮查询刚结束（done=True，见各 run_xxx_graph 尾部）
            #              → 不进追问分支，仅在情况 1.5 里充当省略式追问的上下文
            is_waiting = bool(
                active_state and not active_state.done
                and active_state.module in BUSINESS_MODULES
            )

            # 预计算顶层意图（人员态势 / 安防态势 / 食堂管理 / 车辆态势 / 信息发布 / 能源态势 / 会议管理 / 消防态势 / other），只算一次
            # 有进行中任务时不调用模型，避免追问轮重复编码；
            # 场景分流时已经算过业务意图的话直接复用，不重复 encode
            if is_waiting:
                top_intent = None
            elif precomputed_top_intent is not None:
                top_intent = precomputed_top_intent
            else:
                top_intent = (await classify_intent(query))["intent"]

            # 情况 1：当前有进行中的追问状态（人员态势 / 安防态势 / 食堂管理 / 车辆态势 / 信息发布 / 能源态势 / 会议管理 / 消防态势）
            if is_waiting:
                print("[DEBUG] 进入追问分支, module:", active_state.module)

                # 按模块选择对应 handler（人员态势 / 安防态势 / 食堂管理 / 车辆态势 / 信息发布 / 能源态势 / 会议管理 / 消防态势）
                if active_state.module == "person_status":
                    handler = PersonStatusHandler()
                elif active_state.module == "security_status":
                    handler = SecurityStatusHandler()
                elif active_state.module == "canteen_status":
                    handler = CanteenStatusHandler()
                elif active_state.module == "vehicle_status":
                    handler = VehicleStatusHandler()
                elif active_state.module == "information_status":
                    handler = InformationStatusHandler()
                elif active_state.module == "energy_status":
                    handler = EnergyStatusHandler()
                elif active_state.module == "emergency_fire":
                    handler = EmergencyFireHandler()
                elif active_state.module == "emergency_perimeter":
                    handler = EmergencyPerimeterHandler()
                elif active_state.module == "device_status":
                    handler = DeviceStatusHandler()
                elif active_state.module == "compositive_overview":
                    handler = CompositiveOverviewHandler()
                elif active_state.module == "device_query":
                    handler = DeviceQueryHandler()
                elif active_state.module == "twins_inspection":
                    handler = TwinsInspectionHandler()
                else:
                    handler = MeetingStatusHandler()
                
                # 让 handler 判断用户回复是否相关，并更新状态
                result = await handler.handle_reply(active_state, query, llm)
                
                # 情况 1.1：连续不相关超过阈值，放弃任务
                if result["action"] == "give_up":
                    # 清空会话状态
                    session_state.clear(user_id, session_id)

                    await websocket.send_text(json.dumps({
                        "event": "custom",
                        "data": {"type": "answer", "content": result["answer"]}
                    }, ensure_ascii=False))
                    # answer 之后必须补 done：前端收到 done 才收起加载指示、
                    # 解锁输入框；只发 answer 会让前端永久转圈且无法继续
                    # 发消息（排查记录案例 14）
                    await websocket.send_text(json.dumps({
                        "event": "custom",
                        "data": {"type": "done"}
                    }, ensure_ascii=False))
                    continue  # 跳过原有 pipeline
                
                # 情况 1.2：用户回复不相关，但未超限，再次追问
                elif result["action"] == "re_ask":
                    # ====== 追问态新意图接管 ======
                    # is_related 是关键词启发式，用户跑题说新需求时会被误判"不相关"。
                    # 这里补跑一次意图分类：识别出其他业务域意图且过阈值
                    # （classify_top_intent 低于阈值返回 other）→ 放弃当前任务，
                    # 按新意图走全新流程；仍是本域 / other → 维持追问。
                    takeover_module = None
                    try:
                        cls = await classify_intent(query)
                        t_intent = cls.get("intent")
                        if t_intent in MODULE_HANDLERS and t_intent != active_state.module:
                            takeover_module = t_intent
                    except Exception as e:
                        logging.warning(f"[追问分流] 意图分类失败，维持追问: {e}")

                    if takeover_module:
                        logging.info(
                            f"[追问分流] 追问态识别到新意图 {takeover_module}，"
                            f"放弃当前任务 {active_state.module}"
                        )
                        session_state.clear(user_id, session_id)
                        await start_module_flow(websocket, query, takeover_module, user_id, session_id)
                        continue

                    # 保存更新后的状态
                    session_state.set(user_id, session_id, result["state"])
                    
                    await websocket.send_text(json.dumps({
                        "event": "custom",
                        "data": {
                            "type": "ask",
                            "question": result["answer"],
                            "missing_params": result["state"].missing_params,
                            "unrelated_count": result["state"].unrelated_count
                        }
                    }, ensure_ascii=False))
                    continue  # 跳过原有 pipeline
                
                # 情况 1.3：用户回复相关，继续执行 pipeline
                elif result["action"] == "continue":
                    # 保存更新后的状态
                    session_state.set(user_id, session_id, result["state"])
                    
                    if active_state.module == "person_status":
                        # 用 LangGraph 图执行人员态势流程（内部会回写/保留会话状态）
                        await run_person_status_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "security_status":
                        # 用 LangGraph 图执行安防态势流程（内部会回写/保留会话状态）
                        await run_security_status_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "canteen_status":
                        # 用 LangGraph 图执行食堂管理流程（内部会回写/保留会话状态）
                        await run_canteen_status_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "vehicle_status":
                        # 用 LangGraph 图执行车辆态势流程（内部会回写/保留会话状态）
                        await run_vehicle_status_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "information_status":
                        # 用 LangGraph 图执行信息发布流程（内部会回写/保留会话状态）
                        await run_information_status_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "energy_status":
                        # 用 LangGraph 图执行能源态势流程（内部会回写/保留会话状态）
                        await run_energy_status_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "emergency_fire":
                        # 用 LangGraph 图执行消防态势流程（内部会回写/保留会话状态）
                        await run_emergency_fire_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "emergency_perimeter":
                        # 用 LangGraph 图执行周界态势流程（内部会回写/保留会话状态）
                        await run_emergency_perimeter_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "device_status":
                        # 用 LangGraph 图执行设备态势流程（内部会回写/保留会话状态）
                        await run_device_status_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "compositive_overview":
                        # 用 LangGraph 图执行综合态势总览流程（内部会回写/保留会话状态）
                        await run_compositive_overview_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "device_query":
                        # 用 LangGraph 图执行设备查询流程（内部会回写/保留会话状态）
                        await run_device_query_graph(websocket, result["state"], user_id, session_id)
                    elif active_state.module == "twins_inspection":
                        # 用 LangGraph 图执行孪生巡检流程（内部会回写/保留会话状态）
                        await run_twins_inspection_graph(websocket, result["state"], user_id, session_id)
                    else:
                        # 用 LangGraph 图执行会议管理流程（内部会回写/保留会话状态）
                        await run_meeting_status_graph(websocket, result["state"], user_id, session_id)

                    continue  # 跳过原有 pipeline

            # 情况 1.4：无任务态的收尾语（「没有了」「不用了」「拜拜」等）——
            # 是对「还有其他问题吗」这类开放问题的礼貌回答，不是可分类的查询。
            # 须排在情况 1.5 之前：done 态下收尾语若落到 1.5，会被拼接上轮
            # 问题重新分类，把已完成的查询再执行一遍（排查记录案例 15）
            elif top_intent == "other" and is_conversation_close(query):
                await websocket.send_text(json.dumps({
                    "event": "custom",
                    "data": {"type": "answer", "content": "好的，如需查询园区相关数据随时找我。"}
                }, ensure_ascii=False))
                # answer 必配 done，否则前端回合不结束（排查记录案例 14）
                await websocket.send_text(json.dumps({
                    "event": "custom",
                    "data": {"type": "done"}
                }, ensure_ascii=False))
                continue

            # 情况 1.45：操作类话术（只查不控）——分类器已判 other，
            # 不让它进旧管线重新选工具，直接礼貌拒绝。
            # 2026-12-11：线上「帮我把这条告警处理掉」被判 other 后仍进场景/
            # 设备解析，回了 579 台设备候选；这里加硬短路。
            elif top_intent == "other" and is_action_query(query):
                await websocket.send_text(json.dumps({
                    "event": "custom",
                    "data": {
                        "type": "answer",
                        "content": "我现在只支持园区数据查询，暂不支持处理告警、预定会议室或控制设备等操作。",
                    },
                }, ensure_ascii=False))
                await websocket.send_text(json.dumps({
                    "event": "custom", "data": {"type": "done"}
                }, ensure_ascii=False))
                continue

            # 情况 1.5：上一轮查询已完成（done=True）且本轮识别不出业务意图（other）
            # → 仅当输入是省略式追问形状（is_ellipsis_followup 白名单：
            #   「昨天呢」「那上周呢」「出去的呢」这类时间词/域动词+语气词）
            #   才视为省略式追问：
            #   用上一轮原问题拼接本轮输入重新分类；命中业务域则按继承式启动——
            #   拼接串只喂分类器，槽位只用本轮输入抽取（拼接串整体抽槽会把
            #   "那李四呢"的实体查成上轮的张三）；同域继承本轮没抽到的实体槽
            #   （时间不继承，"那上周呢"的时间必须来自本轮）；original_query
            #   保持首轮原话不回写拼接串（连续追问不滚雪球）；
            #   仍未命中则不 continue，掉到下方原有 pipeline。
            #   非省略形状的 other（「今天日期」「你好」等）不再拼接——所有
            #   意图都不包含就直接走 other 兜底，不能被上轮问题拽回业务域把
            #   上轮查询重跑一遍（2026-09-23 冒烟：车辆完成后问「今天是哪天」
            #   被拼成停车查询重答；用户裁定 2026-09-23）
            elif (top_intent == "other" and active_state is not None
                  and active_state.done and is_ellipsis_followup(query)):
                merged_query = f"{active_state.original_query} {query}"
                merged_intent = (await classify_intent(merged_query))["intent"]
                if merged_intent in MODULE_HANDLERS:
                    logging.info(
                        f"[省略式追问] 拼接上轮问题({active_state.module})重新分类命中 {merged_intent}，本轮输入：{query}"
                    )
                    handler = MODULE_HANDLERS[merged_intent]()
                    # ① 槽位只用本轮输入抽取
                    slots = await handler.extract_slots(query)
                    # ② 同域继承本轮没抽到的实体槽；时间不继承（必须来自本轮）
                    if merged_intent == active_state.module:
                        for k in ("person_name", "area", "alarm_id", "meal"):
                            if not slots.get(k) and active_state.slots.get(k):
                                slots[k] = active_state.slots[k]
                        # ③ 子类型继承上轮：仅当本轮抽取落到兜底值（输入本身
                        # 不含子类型信息，如「昨天呢」）才继承；本轮明确抽出
                        # 具体子类型时以本轮为准——「出去呢」要把子类型从
                        # 进入切到离开，不能被子类型继承压回上轮
                        # （案例 13 建立、案例 17 修正边界）
                        for k in ("query_type", "event_type"):
                            prev_subtype = active_state.slots.get(k)
                            if not prev_subtype:
                                continue
                            fresh_subtype = slots.get(k)
                            if not fresh_subtype or fresh_subtype in _SUBTYPE_FALLBACKS.get(k, ()):
                                slots[k] = prev_subtype
                    # ④ original_query 传首轮原话，不回写拼接串
                    await start_module_flow(websocket, query, merged_intent, user_id, session_id,
                                            slots=slots, original_query=active_state.original_query)
                    continue  # 跳过原有 pipeline

            # 情况 2：没有进行中状态，但新意图属于人员态势
            elif top_intent == "person_status":
                print("[DEBUG] 进入新意图分支, query:", query)
                
                handler = PersonStatusHandler()
                
                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)
                
                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)
                
                # 创建新的会话状态
                state = IntentState(
                    module="person_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)
                
                # 用 LangGraph 图执行人员态势流程（内部会回写/保留会话状态）
                await run_person_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.1：没有进行中状态，但新意图属于安防态势
            elif top_intent == "security_status":
                print("[DEBUG] 进入安防态势新意图分支, query:", query)

                handler = SecurityStatusHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="security_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行安防态势流程（内部会回写/保留会话状态）
                await run_security_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.2：没有进行中状态，但新意图属于食堂管理
            elif top_intent == "canteen_status":
                print("[DEBUG] 进入食堂管理新意图分支, query:", query)

                handler = CanteenStatusHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="canteen_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行食堂管理流程（内部会回写/保留会话状态）
                await run_canteen_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.3：没有进行中状态，但新意图属于车辆态势
            elif top_intent == "vehicle_status":
                print("[DEBUG] 进入车辆态势新意图分支, query:", query)

                handler = VehicleStatusHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="vehicle_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行车辆态势流程（内部会回写/保留会话状态）
                await run_vehicle_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.4：没有进行中状态，但新意图属于信息发布
            elif top_intent == "information_status":
                print("[DEBUG] 进入信息发布新意图分支, query:", query)

                handler = InformationStatusHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="information_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行信息发布流程（内部会回写/保留会话状态）
                await run_information_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.5：没有进行中状态，但新意图属于能源态势
            elif top_intent == "energy_status":
                print("[DEBUG] 进入能源态势新意图分支, query:", query)

                handler = EnergyStatusHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="energy_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行能源态势流程（内部会回写/保留会话状态）
                await run_energy_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.6：没有进行中状态，但新意图属于会议管理
            elif top_intent == "meeting_status":
                print("[DEBUG] 进入会议管理新意图分支, query:", query)

                handler = MeetingStatusHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="meeting_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行会议管理流程（内部会回写/保留会话状态）
                await run_meeting_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.7：没有进行中状态，但新意图属于消防态势
            elif top_intent == "emergency_fire":
                print("[DEBUG] 进入消防态势新意图分支, query:", query)

                handler = EmergencyFireHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="emergency_fire",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行消防态势流程（内部会回写/保留会话状态）
                await run_emergency_fire_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.8：没有进行中状态，但新意图属于设备态势
            elif top_intent == "device_status":
                print("[DEBUG] 进入设备态势新意图分支, query:", query)

                handler = DeviceStatusHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="device_status",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行设备态势流程（内部会回写/保留会话状态）
                await run_device_status_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.9：没有进行中状态，但新意图属于综合态势总览
            elif top_intent == "compositive_overview":
                print("[DEBUG] 进入综合态势总览新意图分支, query:", query)

                handler = CompositiveOverviewHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="compositive_overview",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 总览图执行综合态势总览流程（内部会回写/保留会话状态）
                await run_compositive_overview_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.10：没有进行中状态，但新意图属于设备查询（设备列表 / 设备详情）
            elif top_intent == "device_query":
                print("[DEBUG] 进入设备查询新意图分支, query:", query)

                handler = DeviceQueryHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整（详情查询缺设备名称/编码时进入追问）
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="device_query",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行设备查询流程（内部会回写/保留会话状态）
                await run_device_query_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.11：没有进行中状态，但新意图属于周界态势
            elif top_intent == "emergency_perimeter":
                print("[DEBUG] 进入周界态势新意图分支, query:", query)

                handler = EmergencyPerimeterHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="emergency_perimeter",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行周界态势流程（内部会回写/保留会话状态）
                await run_emergency_perimeter_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

            # 情况 2.12：没有进行中状态，但新意图属于孪生巡检
            elif top_intent == "twins_inspection":
                print("[DEBUG] 进入孪生巡检新意图分支, query:", query)

                handler = TwinsInspectionHandler()

                # 从用户输入中抽取初始 slots
                slots = await handler.extract_slots(query)

                # 判断初始 slots 是否完整
                missing = handler._get_missing_params(slots)

                # 创建新的会话状态
                state = IntentState(
                    module="twins_inspection",
                    slots=slots,
                    missing_params=missing,
                    ask_count=0,
                    unrelated_count=0,
                    original_query=query,
                    done=False
                )
                session_state.set(user_id, session_id, state)

                # 用 LangGraph 图执行孪生巡检流程（内部会回写/保留会话状态）
                await run_twins_inspection_graph(websocket, state, user_id, session_id)

                continue  # 跳过原有 pipeline

             # ======================== 【多模态核心：统一入口解析】 ========================
            query = payload.get("query", "")
            image_url = payload.get("image_url", "")        # 新增：url图片

            # 构建多模态消息内容（兼容文本+图片）
            content = []
            # 1. 添加文本内容
            if query:
                content.append({"type": "text", "text": query})
            
            # 2. 添加图片（优先base64，其次url）
            if image_url:
                content.append({
                    "type": "image_url",
                    "image_url": {"url": image_url}
                })
            # 如果最终没有任何内容，返回错误
            if not content:
                await websocket.send_text(json.dumps({"error": "empty query or image"}))
                continue
           
            
            # 核心：流式运行LangGraph流水线，返回Agent执行过程
            # 假设 agent 是通过 create_agent 创建的，并且支持 astream
            
            async for chunk in rag_pipeline.astream_run(content, user_id, session_id):
                 # 序列化chunk（解决LangChain对象无法JSON化问题）
                text = _safe_serialize(chunk)
                ##################################
                # 如果直接用agentWrapper，就用这个逻辑
                ##################################
                # 如果是最后结束的消息，直接拿message
                # if(text['event'] == 'on_chain_end'
                #     and 'output' in text['data'] 
                #     and text['name'] == 'executor_agent'):
                #     # 取最后 messagetext['name'] == 'executor_agent'):
                #     output_json = {
                #         "event": "final_answer", 
                #         "data": text['data']['output']['messages'][-1]['content']
                #     }
                # await websocket.send_text(json.dumps(text, ensure_ascii=False))
            
                ##################################
                # 如果是用langgraph，就用这个逻辑
                ##################################
                # 把 AIMessageChunk 信息过滤掉
                # 过滤掉token级流式输出（只返回阶段型结果，减少传输量）
                if(text['event'] != 'token'):
                     # 向客户端发送JSON数据（ensure_ascii=False支持中文）
                    await websocket.send_text(json.dumps(text, ensure_ascii=False))
             # 流水线执行完成：发送结束标识    
            await websocket.send_text(json.dumps({"status": "done"}))
             # 记录日志：会话完成
            logging.info(f"answer done -- {user_id}-{session_id}")
        # 异常处理：捕获所有错误，返回给客户端
        except Exception as e:
            error_msg = f"处理消息异常: {str(e)}"
            logger.error(error_msg, exc_info=True)  # 关键：打印完整堆栈
            try:
                await websocket.send_text(json.dumps({"error": error_msg}))
            except Exception:
                logger.warning("客户端已断开，无法发送错误消息")
            # 异常轮次也要落一行，否则会话/时长统计会漏
            websocket.abort_turn()
            break
        # except Exception as e:
        #     await websocket.send_text(json.dumps({"error": str(e)}))

    # 知识库管线是全局共享的，连接结束时不关闭：
    # 否则 A 用户断开会把 B 用户正在用的连接池一起关掉。
    # 它只在配置变更时由 _ensure_kb_pipeline() 重建并释放旧实例。



'''
统计文档生成智能体
user_id - 用户id，必填
session_id - 会话id，可以为空，为空就新建session
'''
@app.websocket("/gen_doc/{user_id}/{session_id}")
async def doc_ws(websocket: WebSocket, user_id: str, session_id: Optional[str] = None):
    # 同一套在线连接计数：报告生成和对话共用 ConnectionManager
    conn_id = register_connection(user_id)
    try:
        await _doc_ws_impl(websocket, user_id, session_id)
    finally:
        unregister_connection(conn_id)


async def _doc_ws_impl(websocket: WebSocket, user_id: str, session_id: Optional[str] = None):
    # 1. 接受WebSocket连接
    await websocket.accept()
    # 计时代理：报告生成没有 answer 事件，只统计总时长（见 utils/turn_timer.py）
    websocket = TurnTimedWebSocket(websocket)

    # 新对话，生成新的sessionid
    if (not session_id):
        session_id = uuid.uuid4()
    
    # 工具加载添加异常处理
    try:
        tools = await load_tools()
        logging.info(f"成功加载{len(tools)}个工具")
    except Exception as e:
        error_msg = f"工具加载失败：{str(e)}"
        logging.error(error_msg)
        await safe_send_message(websocket, {
            "type": "error",
            "message": error_msg,
            "code": "TOOL_LOAD_FAILED"
        })
        return

  
    '''
    @@@@@ 创建langgraph pipeline
    '''
    try:
        doc_gen_pipeline = await GenDocPipeline.create(
            llm=llm,
            tools=tools,
            user_id=user_id,
            session_id=session_id,
        )
        logging.info("GenDocPipeline创建成功")
    except Exception as e:
        error_msg = f"Pipeline创建失败：{str(e)}"
        logging.error(error_msg)
        await safe_send_message(websocket, {
            "type": "error",
            "message": error_msg,
            "code": "PIPELINE_CREATE_FAILED"
        })
        return

    collector = DocDataCollector(llm)
    # 本连接内缓存 MCP 业务工具，避免每次生成都重新连接所有 sidecar
    mcp_tools = None

    async def send_event(payload: dict):
        """报告生成过程中的结构化进度事件。"""
        return await safe_send_message(
            websocket,
            {"event": "custom", "data": _safe_serialize(payload)},
        )

    async def finish_with_error(message: str):
        await send_event({"type": "error", "content": message})
        await safe_send_message(websocket, {"status": "done"})

    while True:
        try:
            # 接收前端传入的JSON数据
            data = await websocket.receive_text()
            payload = json.loads(data)

            # ========== 报告文件下载（走同一条 WS，避免前端还要能访问 8001） ==========
            # 前端点「下载 DOCX」时发 {"action": "download_report", "file_name": "..."}，
            # 这里把文件按 base64 分块推回去。文件只在"生成它的那个智能体实例"上，
            # 用 HTTP /reports 可能落到另一个实例而 404。
            action = str(payload.get("action") or "").strip()
            if action in ("download", "download_report", "download_report_pdf"):
                file_name = os.path.basename(str(payload.get("file_name") or "").strip())
                if not file_name.lower().endswith(".docx"):
                    await send_event({"type": "report_file_error", "content": "文件名不合法"})
                    continue

                file_path = os.path.join(REPORT_DIR, file_name)
                if not os.path.isfile(file_path):
                    await send_event({
                        "type": "report_file_error",
                        "file_name": file_name,
                        "content": "报告文件不存在，请重新生成",
                    })
                    continue

                want_pdf = (
                    action == "download_report_pdf"
                    or str(payload.get("format") or "").strip().lower() == "pdf"
                )
                if want_pdf:
                    # LibreOffice 转换是阻塞调用，放到线程里跑，避免卡住事件循环
                    try:
                        file_path = await asyncio.to_thread(_convert_docx_to_pdf, file_path)
                    except Exception as exc:  # noqa: BLE001 - 失败原因原样回给前端
                        logger.exception("报告转 PDF 失败: %s", file_path)
                        await send_event({
                            "type": "report_file_error",
                            "file_name": file_name,
                            "content": f"PDF 转换失败：{exc}",
                        })
                        continue
                    file_name = os.path.basename(file_path)
                    mime = "application/pdf"
                else:
                    mime = (
                        "application/vnd.openxmlformats-officedocument"
                        ".wordprocessingml.document"
                    )

                try:
                    with open(file_path, "rb") as f:
                        raw = f.read()
                    encoded = base64.b64encode(raw).decode("ascii")
                except OSError as e:
                    await send_event({
                        "type": "report_file_error",
                        "content": f"读取报告失败：{e}",
                    })
                    continue

                # 分块发送：sidecar 的 WS 单帧/缓冲区可能只有 8KB，不能一次发整份文件
                chunk_size = 6000
                total = max(1, (len(encoded) + chunk_size - 1) // chunk_size)
                for seq in range(total):
                    ok = await send_event({
                        "type": "report_file_chunk",
                        "file_name": file_name,
                        "seq": seq,
                        "total": total,
                        "content": encoded[seq * chunk_size:(seq + 1) * chunk_size],
                        "mime": mime,
                    })
                    if not ok:
                        break
                continue

            instruction = (payload.get("instruction") or "").strip()
            query = payload.get("query")
            style = payload.get("style")

            # Token 埋点：报告生成也是一轮提问，单独标记 request_id/user/session
            set_turn(
                request_id=uuid.uuid4().hex,
                user_id=user_id,
                session_id=str(session_id),
                source="gen_doc",
            )
            websocket.begin_turn()

            if not instruction and not query:
                await finish_with_error("缺少生成指令或报告数据")
                continue

            if instruction:
                # ========== 新链路：自然语言指令 → 真实业务数据 → 报告 ==========
                await send_event({
                    "type": "doc_step", "step": "parse", "status": "running",
                    "message": "正在理解生成指令…",
                })

                if not mcp_tools:
                    await send_event({
                        "type": "doc_step", "step": "connect", "status": "running",
                        "message": "正在连接园区数据服务…",
                    })
                    try:
                        mcp_tools = await asyncio.wait_for(
                            get_mcp_tools("mcp_client/mcp_server_config.yaml"),
                            timeout=30.0,
                        )
                    except Exception as e:
                        logging.error(f"报告数据服务工具加载失败: {e}")
                        mcp_tools = []
                    await send_event({
                        "type": "doc_step",
                        "step": "connect",
                        "status": "done" if mcp_tools else "failed",
                        "message": (
                            f"数据服务已连接（{len(mcp_tools)} 个工具）"
                            if mcp_tools else "数据服务连接失败"
                        ),
                    })

                overrides = {
                    k: payload.get(k)
                    for k in (
                        "company", "start_date", "end_date", "dimensions",
                        "period", "topics",
                    )
                    if payload.get(k)
                }
                params = await collector.parse_instruction(instruction, overrides)
                await send_event({"type": "doc_params", **params})
                await send_event({
                    "type": "doc_step", "step": "parse", "status": "done",
                    "message": "已解析生成指令",
                })

                if not mcp_tools:
                    await finish_with_error(
                        "园区数据服务未连接，无法获取真实业务数据。"
                        "请确认 Java MCP sidecar 已启动后重试。"
                    )
                    continue

                tool_map = {t.name: t for t in mcp_tools}
                dimension_data = await collector.collect(params, tool_map, send_event)
                if not any(dimension_data.values()):
                    await finish_with_error("未获取到任何维度的业务数据，报告未生成")
                    continue

                query = json.dumps(
                    {
                        "company": params.get("company", "园区"),
                        "start_date": params.get("start_date"),
                        "end_date": params.get("end_date"),
                        "dimensions": params.get("dimensions"),
                        "data": dimension_data,
                    },
                    ensure_ascii=False,
                )
            else:
                # ========== 兼容旧链路：前端直接传完整业务数据 ==========
                try:
                    query_obj = json.loads(query) if isinstance(query, str) else query
                except (ValueError, TypeError):
                    await finish_with_error("query 不是合法的 JSON")
                    continue
                if not isinstance(query_obj, dict):
                    await finish_with_error("query 必须是 JSON 对象")
                    continue
                if not query_obj.get("data"):
                    await finish_with_error("缺少报告数据 data，拒绝生成空报告")
                    continue

            await send_event({
                "type": "doc_step", "step": "generate", "status": "running",
                "message": "正在生成报告章节…",
            })

            # ========== 核心：调用pipeline的流式接口 ==========
            async for chunk in doc_gen_pipeline.astream_run(query, style, user_id, session_id):
                text = _safe_serialize(chunk)

                # 把 AIMessageChunk 信息过滤掉
                if text.get('event') == 'token':
                    continue

                # 完成事件：确保带上可访问的下载地址
                if (text.get('event') == 'custom'
                        and text.get('data', {}).get('type') == 'final_file'):
                    file_name = text['data'].get('file_name')
                    # 不再补 /reports 地址：静态挂载已移除，给出去只会让前端
                    # 在超时兜底时打到一个必然 404 的路径。下载只走 download_report。
                    if file_name:
                        text['data']['download_url'] = ""
                    await send_event({
                        "type": "doc_step", "step": "generate", "status": "done",
                        "message": "报告生成完成",
                    })

                if not await safe_send_message(websocket, text):
                    return

            if not await safe_send_message(websocket, {"status": "done"}):
                websocket.abort_turn()
                return

            logging.info(f"doc done -- {user_id}-{session_id}")

        except WebSocketDisconnect:
            logging.info(f"客户端已断开 -- {user_id}-{session_id}")
            websocket.abort_turn()
            return
        except Exception as e:
            logging.error(f"报告生成异常: {e}", exc_info=True)
            try:
                await finish_with_error(f"报告生成失败：{str(e)}")
            except Exception:
                websocket.abort_turn()
                return


'''
MCP Skill Agent — 单Agent智能调用MCP工具
用户只需用自然语言描述想查什么，Agent自动判断用哪个MCP工具、提取参数、调用并返回结果
'''
# @app.websocket("/mcp_skill/{user_id}/{session_id}")
# async def mcp_skill_ws(websocket: WebSocket, user_id: str, session_id: Optional[str] = None):
#     await websocket.accept()

#     if not session_id:
#         session_id = str(uuid.uuid4())

#     # 初始化 Agent（连接MCP服务器、创建AgentExecutor）
#     try:
#         agent = McpSkillAgent(
#             llm=llm,
#             mcp_yaml_path="mcp_client/mcp_server_config.yaml",
#         )
#         await agent.initialize()
#         logging.info("McpSkillAgent 初始化成功，可用工具: %s", agent.available_tools)
#     except Exception as e:
#         error_msg = f"McpSkillAgent 初始化失败: {str(e)}"
#         logging.error(error_msg)
#         await websocket.send_text(json.dumps({
#             "type": "error",
#             "message": error_msg,
#             "code": "AGENT_INIT_FAILED"
#         }))
#         await websocket.close()
#         return

#     # 对话循环
#     while True:
#         try:
#             data = await websocket.receive_text()
#             payload = json.loads(data)
#             query = payload.get("query", "")

#             if not query:
#                 await websocket.send_text(json.dumps({"type": "error", "message": "empty query"}))
#                 continue

#             # 流式执行 Agent
#             async for event in agent.stream_chat(query):
#                 await websocket.send_text(json.dumps(event, ensure_ascii=False))

#             await websocket.send_text(json.dumps({"type": "done"}))

#         except WebSocketDisconnect:
#             logging.info("客户端断开连接: %s-%s", user_id, session_id)
#             break
#         except Exception as e:
#             logging.exception("对话异常")
#             await websocket.send_text(json.dumps({"type": "error", "message": str(e)}))

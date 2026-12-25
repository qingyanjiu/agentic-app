"""运行时配置中心：进程内内存缓存，数据库只是持久化落点。

## 为什么这么分层

- **表（`memory/runtime_config_store.py`）**：只负责怎么存，本分支落 SQLite。
- **这里**：白名单、校验、内存缓存、回写 `os.environ`。
- **`admin_api/config.py`**：只做 HTTP 外壳。

## 读取

不查库。`get()` 走内存 dict，O(1)。一次对话会读十几个配置项，每次都查库
就是每轮十几条 SQL 加十几组连接池借还，没有意义。

## 写入（顺序不能反）

先写库，全部成功之后再刷内存。反过来的话，库写失败（磁盘满 / 库文件被锁）
时页面会提示"保存成功"、进程也真的用上了新值，但重启后一切丢失——
这种 bug 极难排查。

## 回写 os.environ

`reload()` 会把白名单内的值同步写进 `os.environ`。这样项目里现有的
30 多处 `os.getenv` 一行都不用改，下一次读取自然拿到新值。

只写白名单内的项：绝不能因为表里多了个键就往环境变量里塞 `PATH`
或 `ADMIN_API_TOKEN`。

## 单进程前提

`deploy/docker-start.sh` 起的是 `uvicorn app:app`，没有 `--workers`。
每个进程各存一份内存缓存，在这个前提下是安全的。将来加多 worker
需要加版本号轮询，接口已经留好了 `reload()`。

## 生效时机

- `immediate`：下一次读取就生效（超时、TTL、采样间隔等）
- `new_session`：配置值立即变了，但对象在建立时已快照（KB 客户端在新连接
  `agent_ws` 里建、LLM 单例要用 `reload` 钩子重建），所以新会话才用得上
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Iterable

from memory import runtime_config_store as store

logger = logging.getLogger(__name__)

# 生效时机
IMMEDIATE = "immediate"
NEW_SESSION = "new_session"

# 保存后需要触发的重建动作
RELOAD_NONE = "none"
RELOAD_LLM = "llm"


# 配置项适用的 Agent 后端（Spec.backend）：
# - both：两套后端都用（默认）
# - python：只有 AGENT_BACKEND=python（agent/loop）才用得到
# - smart-bot：只有 AGENT_BACKEND=smart-bot（SMART_BOT agent 服务）才用得到
BACKEND_BOTH = "both"
BACKEND_PYTHON = "python"
BACKEND_SMART_BOT = "smart-bot"

@dataclass(frozen=True)
class Spec:
    """一个可配置项的元数据。

    `default` 只用于页面展示「默认值」和校验兜底，真正的默认值仍在各模块
    代码里——这里不持有业务默认，避免两处默认值打架。
    """

    name: str
    label: str
    group: str
    kind: str                      # text | json | int | float | bool | enum | secret
    desc: str = ""
    unit: str = ""
    default: str = ""
    min: float | None = None
    max: float | None = None
    step: float | None = None
    options: tuple[str, ...] = ()
    effect: str = IMMEDIATE
    reload: str = RELOAD_NONE
    # 页面上的额外提醒（例如「留空 = 关闭该通道」）
    note: str = ""
    # 文本类是否用多行文本域展示（提示词、长 JSON 等）
    multiline: bool = False
    # 适用的 Agent 后端：both = 两套后端都用，python / smart-bot = 只对某个后端生效
    backend: str = BACKEND_BOTH
    # 置顶项：不进左侧分组，配置页固定渲染在最上方（AGENT_BACKEND 总开关）
    pinned: bool = False

    # 不在页面上展示，但仍留在白名单里（可通过环境变量 / 接口修改）。
    # 用于"后台先留着、页面先不放"的参数，避免为了隐藏几项就删注册表。
    hidden: bool = False


# ==================================================================
# 注册表：允许页面修改的全部配置项
# ==================================================================
# 这张表是唯一白名单。不在表里的环境变量永远不会被写进 os.environ，
# 也不会出现在接口返回里——加新配置项就在这里加一行。

SPECS: tuple[Spec, ...] = (
    # ---------- 一、知识库检索（新会话生效） ----------
    Spec(
        "KB_BASE_URL", "平台检索地址", "知识库检索", "text",
        desc="平台知识库检索接口的根地址",
        note="留空 = 关闭直连通道，知识库问答回落 sidecar",
    ),
    Spec(
        "KB_API_KEY", "平台密钥", "知识库检索", "secret",
        desc="平台检索接口的 API Key",
        note="留空 = 关闭直连通道",
    ),
    Spec(
        "KB_DATASET_IDS", "知识库 ID", "知识库检索", "text",
        desc="要检索的数据集 ID，多个用逗号分隔",
        note="留空时很多平台会返回空结果，建议显式配置",
    ),
    Spec(
        "KB_RETRIEVAL_PATH", "检索路径", "知识库检索", "text",
        default="/v1/api_key/datasets/draft",
    ),
    Spec(
        "KB_TOP_K", "检索条数", "知识库检索", "int",
        desc="检索返回的片段数，过大增加首答延迟",
        unit="条", default="10", min=1, max=50, step=1,
    ),
    Spec(
        "KB_SCORE_THRESHOLD", "相似度阈值", "知识库检索", "float",
        desc="低于该值的片段不进入上下文",
        default="0.5", min=0, max=1, step=0.05,
        note="填 0 = 不做阈值过滤（放行全部片段）",
    ),
    Spec(
        "KB_VECTOR_WEIGHT", "语义权重", "知识库检索", "float",
        desc="混合检索里语义召回占的比重，与关键词权重通常相加为 1",
        default="1.0", min=0, max=1, step=0.05,
    ),
    Spec(
        "KB_KEYWORD_WEIGHT", "关键词权重", "知识库检索", "float",
        desc="混合检索里关键词召回占的比重",
        default="0.0", min=0, max=1, step=0.05,
        note="两者都为 0 会回退成纯语义（1.0 / 0.0）",
    ),
    Spec(
        "KB_RERANK_ENABLE", "重排开关", "知识库检索", "bool",
        desc="对召回结果再走一次重排模型", default="1",
        hidden=True,
    ),
    Spec(
        "KB_RERANK_PROVIDER", "重排厂商", "知识库检索", "text",
        default="tong_yi",
        hidden=True,
    ),
    Spec(
        "KB_RERANK_MODEL", "重排模型", "知识库检索", "text",
        default="gte-rerank",
        hidden=True,
    ),
    Spec(
        "KB_TIMEOUT", "检索超时", "知识库检索", "float",
        unit="秒", default="20", min=1, max=180, step=1,
    ),
    Spec(
        "KB_SEGMENT_MAX_CHARS", "片段最大长度", "知识库检索", "int",
        desc="单个片段截断到多少字符",
        unit="字符", default="800", min=100, max=5000, step=100,
    ),

    # ---------- 二、模型（新会话生效） ----------
    Spec(
        "LLM_TYPE", "接口类型", "模型", "enum",
        desc="OpenAI 兼容接口或本地 Ollama",
        default="openai", options=("openai", "ollama"),
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),
    Spec(
        "LLM_BASE_URL", "服务地址", "模型", "text",
        desc="OpenAI 兼容接口的 base URL",
        default="https://api.deepseek.com/v1",
        note="留空 = 使用该类型的默认地址（ollama 是 http://localhost:11434）",
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),
    Spec(
        "LLM_MODEL", "模型名", "模型", "text",
        desc="具体模型名",
        default="deepseek-flash",
        note="留空 = 使用该类型的默认模型（ollama 是 qwen3:8b）",
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),
    Spec(
        "LLM_API_KEY", "模型密钥", "模型", "secret",
        desc="模型服务的 API Key",
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),
    Spec(
        "LLM_THINKING", "思考模式", "模型", "enum",
        backend=BACKEND_PYTHON,
        desc="DeepSeek 的 thinking 字段（走 extra_body）；off = 不传该字段",
        default="disabled", options=("enabled", "disabled", "off"),
        note="换非 DeepSeek 的 OpenAI 兼容服务商时，把它和「思考强度」都设成 off",
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),
    Spec(
        "LLM_REASONING_EFFORT", "思考强度", "模型", "enum",
        backend=BACKEND_PYTHON,
        desc="思考链的投入程度（reasoning_effort），仅在「思考模式」启用时生效",
        default="low", options=("low", "high", "max", "off"),
        note="medium 会被服务端映射成 high；off = 不传该字段",
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),
    Spec(
        "LLM_MAX_TOKENS", "最大输出", "模型", "int",
        desc="单次回复的最大 token 数",
        unit="tokens", default="8192", min=256, max=32768, step=256,
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),
    Spec(
        "LLM_CONTEXT_WINDOW", "上下文窗口", "模型", "int",
        backend=BACKEND_SMART_BOT,
        desc="模型的上下文窗口（token）：smart-bot 写入 models.json 的 contextWindow，也是 smartbot 自动压缩阈值的基准",
        unit="tokens", default="128000", min=1024, max=2000000, step=1024,
        note="必须与实际模型一致：配大了自动压缩触发太晚，配小了会提前压缩",
        effect=NEW_SESSION, reload=RELOAD_LLM,
    ),

    # ---------- 三、超时 ----------
    Spec(
        "MCP_CALL_TIMEOUT", "MCP 调用超时", "超时", "float",
        desc="单次 MCP 工具调用超时",
        unit="秒", default="15", min=1, max=120, step=1,
        note="不要超过「工具总超时」，否则外层会先断开",
    ),
    Spec(
        "MCP_CONNECT_TIMEOUT", "MCP 连接超时", "超时", "float",
        backend=BACKEND_PYTHON,
        desc="建立 MCP 会话的超时",
        unit="秒", default="10", min=1, max=120, step=1,
    ),
    Spec(
        "LOOP_TOOL_TIMEOUT", "工具总超时", "超时", "float",
        backend=BACKEND_PYTHON,
        desc="最外层兜底，超过就判定这一轮工具失败",
        unit="秒", default="17", min=1, max=180, step=1,
    ),

    # ---------- 四、会话与缓存 ----------
    Spec(
        "SESSION_TTL_SECONDS", "会话空闲超时", "会话与缓存", "float",
        desc="空闲多久回收会话状态与追问态",
        unit="秒", default="1800", min=60, max=86400, step=60,
        note="注意单位是秒：1800 = 30 分钟",
    ),
    Spec(
        "DEVICE_CACHE_TTL", "设备清单缓存", "会话与缓存", "float",
        backend=BACKEND_PYTHON,
        desc="设备全量清单的缓存时长",
        unit="秒", default="300", min=0, max=3600, step=30,
        note="0 = 不缓存（每次都重新拉取）",
    ),

    # ---------- 五之二、Agent 后端 ----------
    Spec(
        "AGENT_BACKEND", "Agent 后端", "后端选择", "enum",
        desc="python 走现有 agent/loop；smart-bot 走 SMART_BOT agent 服务（WS 桥接）",
        default="python", options=("python", "smart-bot"),
        note="总开关：切换后页面只展示对应后端的配置；下一轮对话生效，场景控制与知识库不受影响",
        pinned=True,
    ),
    Spec(
        "SMART_BOT_AGENT_URL", "Agent 服务地址", "smart-bot 配置", "text",
        backend=BACKEND_SMART_BOT,
        desc="SMART_BOT agent 服务的 WebSocket 地址",
        note="仅 Agent 后端 = smart-bot 时生效；留空用默认 ws://127.0.0.1:8100/agent",
    ),
    Spec(
        "SMART_BOT_SYSTEM_PROMPT", "业务提示词", "smart-bot 配置", "text",
        backend=BACKEND_SMART_BOT,
        desc="smart-bot 的业务口径系统提示词文本；优先于 SMART_BOT_SYSTEM_PROMPT_FILE",
        note="留空 = 读 SMART_BOT_SYSTEM_PROMPT_FILE 或 config/smart_bot_prompt.md（页面默认显示文件里的内容）；下一次拉取生效",
        multiline=True,
    ),
    Spec(
        "SMART_BOT_L1_ROUTING", "smart-bot L1 模块路由", "smart-bot 配置", "bool",
        backend=BACKEND_SMART_BOT,
        desc="按问题意图选择候选 MCP 模块并收敛 smart-bot 每轮工具面",
        default="1",
        note="关闭后不下发路由字段，smart-bot 使用全部已配置 MCP server（旧行为）",
    ),
    Spec(
        "SMART_BOT_L1_ROUTE_MAX_SERVERS", "L1 单轮模块上限", "smart-bot 配置", "int",
        backend=BACKEND_SMART_BOT,
        desc="L1 每轮最多选出的候选 MCP server 数",
        unit="个", default="4", min=1, max=20, step=1,
    ),
    Spec(
        "SMART_BOT_L1_SESSION_MAX_SERVERS", "L1 会话模块上限", "smart-bot 配置", "int",
        backend=BACKEND_SMART_BOT,
        desc="smart-bot 会话累积保留的 MCP server 上限，通过 turn 帧 scope_max_servers 下发",
        unit="个", default="6", min=1, max=20, step=1,
    ),
    Spec(
        "SMART_BOT_L1_FALLBACK_SERVERS", "L1 兜底模块", "smart-bot 配置", "text",
        backend=BACKEND_SMART_BOT,
        desc="无候选且无会话范围时使用的 MCP server（逗号分隔）；留空不使用兜底",
        default="",
        note="留空 = 不启用兜底；无候选且无会话范围时不暴露 MCP 工具；只保留已配置且允许下发的 server",
    ),
    Spec(
        "SMART_BOT_SESSION_TTL_SECONDS", "smart-bot 会话空闲超时", "smart-bot 配置", "int",
        backend=BACKEND_SMART_BOT,
        desc="smart-bot 空闲多久回收 smartbot 会话（秒），随配置拉取下发 runtime.session_ttl_seconds",
        unit="秒", default="1800", min=60, max=86400, step=60,
        note="下一次拉取生效；与 python 后端的 SESSION_TTL_SECONDS 各自独立",
        effect=IMMEDIATE,
    ),
    Spec(
        "SMART_BOT_MCP_STARTUP_WAIT_MS", "MCP 启动等待", "smart-bot 配置", "int",
        backend=BACKEND_SMART_BOT,
        desc="新建会话时等待 MCP server 启动的时间（毫秒），随配置拉取下发 runtime.mcp_startup_wait_ms",
        unit="毫秒", default="10000", min=1000, max=60000, step=1000,
        note="下一次拉取生效",
        effect=IMMEDIATE,
    ),

    # ---------- 上下文与压缩（smart-bot 自动压缩） ----------
    Spec(
        "SMART_BOT_COMPACTION_RESERVE_TOKENS", "压缩预留 token", "上下文与压缩", "int",
        backend=BACKEND_SMART_BOT,
        desc="自动压缩触发阈值：contextTokens > contextWindow - reserveTokens（compaction.reserveTokens）",
        unit="tokens", default="16384", min=1024, max=65536, step=1024,
        note="必须小于上下文窗口；下一次拉取生效",
        effect=IMMEDIATE,
    ),
    Spec(
        "SMART_BOT_COMPACTION_KEEP_RECENT_TOKENS", "压缩保留最近 token", "上下文与压缩", "int",
        backend=BACKEND_SMART_BOT,
        desc="压缩后保留最近多少 token 的对话（compaction.keepRecentTokens）",
        unit="tokens", default="20000", min=1024, max=131072, step=1024,
        note="下一次拉取生效",
        effect=IMMEDIATE,
    ),
    # ---------- 五之三、业务 MCP 配置 ----------
    Spec(
        "MCP_BASE_URL", "MCP 服务地址", "MCP 配置", "text",
        desc="sidecar 的 MCP base 地址；覆盖 MCP 配置文件的 mcp_base_url",
        note="python 直连、场景/知识库与 smart-bot 拉取都用它；改完新会话/下一次拉取生效",
        effect=NEW_SESSION,
    ),
    Spec(
        "MCP_SERVERS_JSON", "MCP 服务列表（JSON）", "MCP 配置", "json",
        desc="MCP 配置文件（config/mcp_servers.yaml）的等价 JSON：顶层 mcp_base_url + mcp_servers（name: {transport,url,headers,direct_client,command,args,env}）",
        note="优先于 MCP_SERVERS_FILE / config/mcp_servers.yaml；留空回落文件；支持 HTTP 与 stdio（不支持 sse，见 config/README.md）",
        effect=NEW_SESSION,
    ),
    Spec(
        "SMART_BOT_MCP_SERVERS", "smart-bot MCP 白名单", "MCP 配置", "text",
        backend=BACKEND_SMART_BOT,
        desc="只暴露这些 MCP server（逗号分隔，写配置里的键名，如 local,devicequery）",
        note="留空 = 全部非 direct_client server；仅 smart-bot 生效，下一次拉取生效",
    ),

    # ---------- 九、会话与缓存（补充：上下文预算 / 历史条数） ----------
    Spec(
        "LOOP_PROMPT_BUDGET", "Prompt 字符预算", "会话与缓存", "int",
        backend=BACKEND_PYTHON,
        desc="python 后端单轮 prompt 的字符预算（L1/L2 共用，下限 4000）",
        unit="字符", default="60000", min=4000, max=200000, step=1000,
        note="只影响 python 后端（L1 回答与 L2 工具循环）；smart-bot 不受影响",
        effect=IMMEDIATE,
    ),
    Spec(
        "CHAT_RETENTION_DAYS", "历史保留天数", "会话与缓存", "int",
        desc="对话历史保留天数：每天首次取用 store 时清理超过 N 天的消息与会话行",
        unit="天", default="30", min=0, max=3650, step=1,
        note="0 = 不清理；改完最迟次日首次清理时生效",
        effect=IMMEDIATE,
    ),
    Spec(
        "CHAT_HISTORY_MESSAGES", "历史消息条数", "会话与缓存", "int",
        desc="还原并喂给模型的历史消息条数上限（1 轮 = 2 条），同时决定内存会话保留轮数",
        unit="条", default="24", min=2, max=200, step=2,
        note="下一次加载历史/新建会话生效；smart-bot 侧另受 smartbot seed 上限 40 条 / 20000 字符约束",
        effect=IMMEDIATE,
    ),

    # ---------- 十、运行与观测 ----------
    Spec(
        "LOOP_DISCOVER", "MCP 工具动态发现", "运行与观测", "bool",
        backend=BACKEND_PYTHON,
        desc="python 后端是否注册启动时动态发现的 MCP 工具（0 = 只用显式工具）",
        default="1",
        note="改后新会话生效（重建工具注册表）；smart-bot 不受影响",
        effect=NEW_SESSION,
    ),
    Spec(
        "CONN_SAMPLE_INTERVAL", "在线连接采样间隔", "运行与观测", "float",
        desc="在线连接数采样并写入 t_conn_sample 的间隔",
        unit="秒", default="60", min=10, max=3600, step=10,
        effect=IMMEDIATE,
    ),
    Spec(
        "TOKEN_USAGE_STREAM_OPTIONS", "流式 token 统计", "运行与观测", "bool",
        backend=BACKEND_PYTHON,
        desc="流式请求是否带 stream_options.include_usage（服务端不认时关掉）",
        default="1",
        note="关掉后 token 用量退化为本地估算",
        effect=IMMEDIATE,
    ),
    Spec(
        "TOPOLOGY_PROBE_ENABLED", "逐跳探活开关", "运行与观测", "bool",
        desc="是否后台采样逐跳探活（样本存进程内存，不落库）",
        default="1",
        note="多实例部署时除一台外其余关闭；关闭后采样任务空转、不探测",
        effect=IMMEDIATE,
    ),
    Spec(
        "TOPOLOGY_PROBE_INTERVAL", "逐跳探活间隔", "运行与观测", "float",
        desc="逐跳探活采样间隔（秒）",
        unit="秒", default="10", min=5, max=300, step=1,
        effect=IMMEDIATE,
    ),
    Spec(
        "TOPOLOGY_SIDECAR_URL", "sidecar 探针地址", "运行与观测", "text",
        desc="sidecar 这一跳的探测地址",
        note="留空 = 取 MCP_BASE_URL 的 origin",
        effect=IMMEDIATE,
    ),
    Spec(
        "TOPOLOGY_AGENT_URL", "agent 探针地址", "运行与观测", "text",
        desc="agent 自身 /admin/api/ping 的探测地址",
        note="留空 = 自动尝试 8001 / 8000",
        effect=IMMEDIATE,
    ),
    Spec(
        "TOPOLOGY_PLATFORM_URL", "平台合成探针地址", "运行与观测", "text",
        desc="园区中台合成探针地址（近 5 分钟无真实流量时才用）",
        note="留空 = 只认 sidecar 上报的真实样本",
        effect=IMMEDIATE,
    ),
    Spec(
        "TOPOLOGY_FRONTEND_URL", "前端站点探针地址", "运行与观测", "text",
        desc="前端站点可达性探测地址（服务端主动 GET，写入 hop=frontend）",
        note="留空 = 无样本标 down",
        effect=IMMEDIATE,
    ),

    # ---------- 十一、MCP 配置（补充：场景 MCP 地址） ----------
    Spec(
        "SCENE_MCP_URL", "场景 MCP 地址", "MCP 配置", "text",
        desc="场景控制的 MCP 完整地址（覆盖配置文件里的 scene 条目）",
        note="留空 = 回退配置文件 config/mcp_servers.yaml 的 scene 条目；改后下一轮场景判定生效",
        effect=IMMEDIATE,
    ),
)

_SPEC_BY_NAME: dict[str, Spec] = {s.name: s for s in SPECS}

# 按 group 的展示顺序
# 展示顺序：AGENT_BACKEND 是总开关（决定下面哪些项适用），单独放第一组；
# smart-bot 专属项紧跟其后（python 后端下该组为空，不显示）。
GROUP_ORDER: tuple[str, ...] = (
    "后端选择", "smart-bot 配置", "知识库检索", "模型", "上下文与压缩", "超时", "会话与缓存",
    "MCP 配置", "运行与观测",
)

# 进程内唯一事实：库里的覆盖值。
# 注意"无 key"和"值为空串"是两回事：
#   无 key    → 没有覆盖，回落 os.environ
#   值为 ""   → 显式覆盖成空串（很多项的空串是有语义的，比如关闭 KB 直连）
_CACHE: dict[str, str] = {}

# 配置版本号：每次 reload 自增。持有"建好时就快照了配置"的实例按它判断
# 要不要重建——比逐项比对省事，也不会漏掉某一项。
_REVISION = 0


# ==================================================================
# 读取
# ==================================================================

def _raw_env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def get(name: str) -> str:
    """取一项的当前生效值（字符串）。

    内存有覆盖就用覆盖，否则读环境变量。不查库。
    """
    if name in _CACHE:
        return _CACHE[name]
    return _raw_env(name)


def get_float(name: str, default: float) -> float:
    raw = get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("[runtime-config] %s=%r 不是数字，回落默认 %s", name, raw, default)
        return default


def get_int(name: str, default: int) -> int:
    raw = get(name)
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        logger.warning("[runtime-config] %s=%r 不是整数，回落默认 %s", name, raw, default)
        return default


def get_bool(name: str, default: bool) -> bool:
    """`0/false/off/no` 为假，其余非空为真；空串回落默认。"""
    raw = get(name).strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def revision() -> int:
    """当前配置版本号。每次 `reload()` 自增，供"按需重建"的实例判断是否过期。"""
    return _REVISION


def is_overridden(name: str) -> bool:
    return name in _CACHE


# ==================================================================
# 校验
# ==================================================================

class ConfigError(ValueError):
    """配置值不合法。接口层把它转成 400。"""

    def __init__(self, name: str, message: str) -> None:
        self.name = name
        self.message = message
        super().__init__(f"{name}: {message}")


# 布尔值的可接受写法（前端传 "true"/"false"，人肉可能传 1/0/on/off）
_TRUE_WORDS = {"1", "true", "yes", "on", "是", "开"}
_FALSE_WORDS = {"0", "false", "no", "off", "否", "关"}


# 密钥类在接口里只回这两个状态值。整表提交时前端会原样回传，
# 必须识别出来当作「未改动」，否则会把打码文案当成新密钥写进库。
_SECRET_PLACEHOLDERS = {"已配置", "未配置"}


def validate(name: str, value: str) -> str:
    """校验并归一化一项，返回要落库的字符串。

    空串是合法值（= 清除覆盖或显式置空），原样返回。
    """
    spec = _SPEC_BY_NAME.get(name)
    if spec is None:
        raise ConfigError(name, "不是可配置项")

    text = (value if value is not None else "")
    text = str(text).strip()

    if text == "":
        return ""

    if spec.kind == "json":
        return _validate_json(name, text)

    if spec.kind == "int":
        try:
            number = int(float(text))
        except ValueError:
            raise ConfigError(name, "必须是整数") from None
        _check_range(spec, number)
        return str(number)

    if spec.kind == "float":
        try:
            number = float(text)
        except ValueError:
            raise ConfigError(name, "必须是数字") from None
        _check_range(spec, number)
        return str(number)

    if spec.kind == "bool":
        lowered = text.lower()
        if lowered in _TRUE_WORDS:
            return "1"
        if lowered in _FALSE_WORDS:
            return "0"
        raise ConfigError(name, "必须是 true / false")

    if spec.kind == "enum":
        allowed = [o for o in spec.options if o != ""]
        if text not in allowed:
            raise ConfigError(name, f"必须是 {' / '.join(allowed)} 之一")
        return text

    return text


def _validate_json(name: str, text: str) -> str:
    """JSON 类配置先保证是合法对象，再校验已知配置项的结构。"""
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ConfigError(name, f"不是合法 JSON：{exc}") from None
    if not isinstance(value, dict):
        raise ConfigError(name, "必须是 JSON 对象")
    if name == "MCP_SERVERS_JSON":
        _validate_mcp_servers_json(name, value)
    return text

def _validate_mcp_servers_json(name: str, value: dict[str, Any]) -> None:
    """校验 MCP_SERVERS_JSON 与 config/mcp_servers.yaml 同结构（HTTP 或 stdio）。"""
    base = value.get("mcp_base_url")
    if base is not None and not isinstance(base, str):
        raise ConfigError(name, "mcp_base_url 必须是字符串")
    servers = value.get("mcp_servers")
    if servers is None:
        return
    if not isinstance(servers, dict):
        raise ConfigError(name, "mcp_servers 必须是对象")
    for server_name, server in servers.items():
        if not isinstance(server, dict):
            raise ConfigError(name, f"mcp_servers.{server_name} 必须是对象")
        url = server.get("url")
        if url is not None and (not isinstance(url, str) or not url.strip()):
            raise ConfigError(name, f"mcp_servers.{server_name}.url 必须是非空字符串")
        command = server.get("command")
        if command is not None and (not isinstance(command, str) or not command.strip()):
            raise ConfigError(name, f"mcp_servers.{server_name}.command 必须是非空字符串")
        if url is not None and command is not None:
            raise ConfigError(name, f"mcp_servers.{server_name} 不能同时配置 url 和 command")
        args = server.get("args")
        if args is not None and (not isinstance(args, list) or any(not isinstance(item, str) for item in args)):
            raise ConfigError(name, f"mcp_servers.{server_name}.args 必须是字符串数组")
        env = server.get("env")
        if env is not None and (
            not isinstance(env, dict)
            or any(not isinstance(key, str) or not isinstance(item, str) for key, item in env.items())
        ):
            raise ConfigError(name, f"mcp_servers.{server_name}.env 必须是字符串键值对象")
        headers = server.get("headers")
        if headers is not None:
            if not isinstance(headers, dict):
                raise ConfigError(name, f"mcp_servers.{server_name}.headers 必须是对象")
            if any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
                raise ConfigError(name, f"mcp_servers.{server_name}.headers 的键和值必须是字符串")
        if "direct_client" in server and not isinstance(server["direct_client"], bool):
            raise ConfigError(name, f"mcp_servers.{server_name}.direct_client 必须是布尔值")


def _check_range(spec: Spec, number: float) -> None:
    if spec.min is not None and number < spec.min:
        raise ConfigError(spec.name, f"不能小于 {_fmt(spec.min)}")
    if spec.max is not None and number > spec.max:
        raise ConfigError(spec.name, f"不能大于 {_fmt(spec.max)}")


def _fmt(number: float) -> str:
    return str(int(number)) if float(number).is_integer() else str(number)


# ==================================================================
# 写入
# ==================================================================

def set_many(patch: dict[str, str], *, client: str = "") -> list[str]:
    """批量写入。整批校验通过才写库，任何一项不合法就整批拒绝。

    先校验 → 再写库 → 最后刷内存。库写成功之前内存不动，
    避免"页面显示成功但重启丢失"。
    `client` 是调用方标识（IP），写进变更日志表，方便追是谁改的。
    """
    if not isinstance(patch, dict) or not patch:
        raise ConfigError("", "没有要保存的配置项")

    normalized: dict[str, str] = {}
    for name, value in patch.items():
        spec = _SPEC_BY_NAME.get(name)
        # 前端拿到的密钥是「已配置 / 未配置」这种打码值。整表提交时如果
        # 原样回传，会被当成新密钥写进库——必须挡掉。
        if spec is not None and spec.kind == "secret" and str(value).strip() in _SECRET_PLACEHOLDERS:
            continue
        normalized[name] = validate(name, value)

    if not normalized:
        raise ConfigError("", "没有实际改动的配置项")

    # 记下改动前的值，写完之后逐项打日志——出问题时能直接看出是哪一项从什么变成了什么
    before = {name: get(name) for name in normalized}

    # 全部写库成功后才继续；中途抛异常时前面已写的项留在库里，
    # 但 reload() 没跑，内存仍是旧值 —— 下一次 reload 会拿到真实状态。
    for name, value in normalized.items():
        store.upsert(name, value)

    reload()

    for name in normalized:
        old_text = _audit_value(name, before[name])
        new_text = _audit_value(name, normalized[name])
        logger.info("[runtime-config] 配置变更 %s: %s -> %s", name, old_text, new_text)
        _record_change(name, old_text, new_text, "set", client)
    logger.info(
        "[runtime-config] 本次共写入 %d 项: %s",
        len(normalized), ", ".join(normalized),
    )
    return list(normalized)


def clear(name: str, *, client: str = "") -> None:
    """删掉一项的覆盖值，回落到 .env / 代码默认。"""
    if name not in _SPEC_BY_NAME:
        raise ConfigError(name, "不是可配置项")
    before = get(name)
    store.remove(name)
    reload()
    old_text = _audit_value(name, before)
    logger.info(
        "[runtime-config] 清除覆盖 %s（原覆盖值 %s，回落 .env / 代码默认）",
        name, old_text,
    )
    _record_change(name, old_text, "∅（回落 .env）", "clear", client)


# ==================================================================
# 加载 / 热更新
# ==================================================================

def reload() -> None:
    """从库里重新读全部覆盖值，刷新内存，并回写 os.environ。

    启动时调用一次（必须早于任何读取配置的对象构造），
    每次保存后再调用一次。
    """
    try:
        rows = store.load_all()
    except Exception as exc:  # 库不可用不能拖垮启动
        logger.error("[runtime-config] 读取配置表失败，本次沿用环境变量: %s", exc)
        return

    _CACHE.clear()
    for name, value in rows.items():
        if name not in _SPEC_BY_NAME:
            # 旧版本残留 / 手工插错，不认也不往环境变量里写
            logger.warning("[runtime-config] 忽略未知配置项: %s", name)
            continue
        _CACHE[name] = value

    _apply_to_environ()

    global _REVISION
    _REVISION += 1

    if _CACHE:
        logger.info(
            "[runtime-config] 已加载 %d 项运行时覆盖: %s",
            len(_CACHE), ", ".join(sorted(_CACHE)),
        )


# 覆盖某个配置项之前，先把它在 os.environ 里的原值备份在这里。
# 取消覆盖时还原原值，而不是直接删——直接删会把 .env 注入的值也一起弄丢，
# 表现就是"点一下恢复默认，这一项彻底空了"。
_ENV_BACKUP: dict[str, str | None] = {}


def _apply_to_environ() -> None:
    """把覆盖值同步进 os.environ，让现存的 os.getenv 调用零改动生效。"""
    global _ENV_BACKUP
    for spec in SPECS:
        name = spec.name
        if name in _CACHE:
            if name not in _ENV_BACKUP:
                _ENV_BACKUP[name] = os.environ.get(name)
            os.environ[name] = _CACHE[name]
        elif name in _ENV_BACKUP:
            original = _ENV_BACKUP.pop(name)
            if original is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = original


# ==================================================================
# 对外快照（给接口用）
# ==================================================================

def _log_value(name: str, value: str) -> str:
    """日志里怎么显示一个值。

    密钥只说"已配置 / 未配置"，别把明文写进 app.log；空串写成 ∅，
    否则行尾看起来像被截断了。
    """
    spec = _SPEC_BY_NAME.get(name)
    if spec is not None and spec.kind == "secret":
        return "已配置" if value else "未配置"
    return "∅" if value == "" else value


# JSON 配置里这些名字的字段按密钥处理（例如 MCP_SERVERS_JSON 里外部 MCP 的 headers）
_SECRET_FIELD_HINTS = ("key", "token", "secret", "password", "authorization", "cookie")


def _redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: ("***" if any(hint in str(key).lower() for hint in _SECRET_FIELD_HINTS) else _redact_json(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    return value


def _audit_value(name: str, value: str, limit: int = 500) -> str:
    """写日志和变更表时用的值：密钥打码、JSON 内的敏感字段打码、过长截断。"""
    spec = _SPEC_BY_NAME.get(name)
    if spec is not None and spec.kind == "secret":
        return "已配置" if value else "未配置"
    if value == "":
        return "∅"
    if spec is not None and spec.kind == "json":
        try:
            value = json.dumps(_redact_json(json.loads(value)), ensure_ascii=False)
        except ValueError:
            pass  # 不合法 JSON 不该出现在库里，原样截断即可
    if len(value) <= limit:
        return value
    return value[:limit] + f"…（共 {len(value)} 字符）"


def _record_change(name: str, old_text: str, new_text: str, action: str, client: str) -> None:
    """写审计表。写失败只告警，不回滚已经生效的配置。"""
    try:
        store.append_log(name, old_text, new_text, action, client)
    except Exception as exc:  # 审计表异常不该让保存失败
        logger.warning("[runtime-config] 写变更记录失败（忽略）: %s", exc)


def recent_changes(limit: int = 100, name: str | None = None) -> list[dict[str, Any]]:
    """最近的配置变更记录，供后台接口查看。"""
    return store.load_logs(limit=limit, name=name)


def log_effective(tag: str = "启动") -> None:
    """把当前全部生效值打一行日志（密钥打码），确认设置真的被进程读到了。"""
    parts = [
        f"{spec.name}={_audit_value(spec.name, get(spec.name), limit=120)}"
        for spec in visible_specs()
    ]
    logger.info(
        "[runtime-config] 当前生效配置（%s，共 %d 项）: %s",
        tag, len(parts), "; ".join(parts),
    )


def _mask(value: str) -> str:
    """密钥只回"已配置 / 未配置"，绝不回原文。"""
    return "已配置" if value else "未配置"


def active_backend() -> str:
    """当前生效的 Agent 后端：`python` 或 `smart-bot`（读 AGENT_BACKEND，认不出按 python）。"""
    raw = (get("AGENT_BACKEND") or "").strip().lower()
    return BACKEND_SMART_BOT if raw == BACKEND_SMART_BOT else BACKEND_PYTHON


def visible_specs(backend: str | None = None) -> tuple[Spec, ...]:
    """当前后端下页面上展示的配置项。

    - `hidden=True` 的项不出现在接口返回里，但仍留在白名单里、照常生效；
    - `backend` 只属于另一套后端的项（例如 AGENT_BACKEND=python 时的 SMART_BOT_*、
      上下文窗口、压缩阈值）也不展示，避免在页面上配置用不到的项。

    隐藏只是展示层的事：白名单校验仍然接受这些键，值照常存库，切回对应后端就能看到/生效。
    """
    current = active_backend() if backend is None else backend
    return tuple(
        spec
        for spec in SPECS
        if not spec.hidden and (spec.backend == BACKEND_BOTH or spec.backend == current)
    )


def _shown_value(spec: Spec, current: str) -> str:
    """快照里给页面看的当前值。

    没配（或配成空）时回落到出厂默认，页面上不会出现空输入框：
    - `bool` / `enum`：页面上需要看到当前默认开关/选项
    - `int` / `float`：空着没人知道该填多少，先给一个数

    这只是展示值：`overridden` 仍然按真实覆盖状态给，用户不动就不会提交，
    也不会凭空写一条覆盖进库。

    `text` / `secret` 刻意不回落：密钥不能乱填；地址和模型名回落成 openai
    的默认反而会误导（部署可能配的是 ollama）。
    """
    if current:
        return current
    if spec.kind in ("bool", "enum", "int", "float") and spec.default:
        return spec.default
        return spec.default
    return ""


# 业务提示词在库里没有覆盖值时，页面显示 agentic-app 侧（文件 / 环境变量）的当前值，
# 而不是空输入框；文件和环境变量都没有时保持空。
_SYSTEM_PROMPT_FILE_FALLBACK = "SMART_BOT_SYSTEM_PROMPT"


def system_prompt_file_text() -> str:
    """读 agentic-app 侧提示词文件内容（SMART_BOT_SYSTEM_PROMPT_FILE 或默认文件）；不可读返回空串。"""
    raw = (os.getenv("SMART_BOT_SYSTEM_PROMPT_FILE") or "").strip()
    path = raw or "config/smart_bot_prompt.md"
    if not os.path.isabs(path):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _display_current(spec: Spec, current: str) -> str:
    """页面「当前值」的取值：库覆盖 > 环境变量；业务提示词额外回落到 agentic-app 文件内容。"""
    if current:
        return current
    if spec.name == _SYSTEM_PROMPT_FILE_FALLBACK:
        return system_prompt_file_text()
    return ""


def snapshot() -> list[dict[str, Any]]:
    """返回页面渲染所需的全部分组元数据 + 当前值。

    密钥类只回是否已配置；其余回当前生效值；SMART_BOT_SYSTEM_PROMPT 在库里没有覆盖时
    显示 agentic-app 侧的提示词文件内容（都没有则空）。
    """
    items: list[dict[str, Any]] = []
    for spec in visible_specs():
        current = get(spec.name)
        overridden = is_overridden(spec.name)
        shown_current = _display_current(spec, current)
        default_value = spec.default
        if spec.name == _SYSTEM_PROMPT_FILE_FALLBACK and not default_value:
            default_value = shown_current
        items.append({
            "key": spec.name,
            "label": spec.label,
            "group": spec.group,
            "type": spec.kind,
            "desc": spec.desc,
            "unit": spec.unit,
            "note": spec.note,
            "multiline": spec.multiline,
            "min": spec.min,
            "max": spec.max,
            "step": spec.step,
            "options": list(spec.options),
            "effect": spec.effect,
            "defaultValue": default_value,
            # 密钥给打码后的状态，前端据此显示「已配置 / 未配置」
            "value": _mask(current) if spec.kind == "secret" else _shown_value(spec, shown_current),
            "masked": spec.kind == "secret",
            # 是否被运行时覆盖（页面上标「已改」）
            "overridden": overridden,
            "readonly": False,
            "pinned": spec.pinned,
        })
    return items


def groups() -> list[dict[str, Any]]:
    """按组返回，顺序固定，前端直接渲染左侧导航（置顶项不进分组）。"""
    bucket: dict[str, list[dict[str, Any]]] = {g: [] for g in GROUP_ORDER}
    for item in snapshot():
        if item["pinned"]:
            continue
        bucket.setdefault(item["group"], []).append(item)
    return [
        {"name": name, "items": bucket[name]}
        for name in GROUP_ORDER
        if bucket.get(name)
    ]


def pinned_group() -> dict[str, Any] | None:
    """置顶显示的配置项（目前只有 AGENT_BACKEND 总开关），固定渲染在配置页最上方。

    返回 `{"name": 分组名, "items": [...]}`；当前后端下没有可见的置顶项时返回 None。
    """
    items = [item for item in snapshot() if item["pinned"]]
    if not items:
        return None
    return {"name": items[0]["group"], "items": items}


def reload_targets(names: Iterable[str]) -> set[str]:
    """哪些重建动作需要触发（目前只有 llm）。"""
    targets: set[str] = set()
    for name in names:
        spec = _SPEC_BY_NAME.get(name)
        if spec is not None and spec.reload != RELOAD_NONE:
            targets.add(spec.reload)
    return targets


# ==================================================================
# 重建钩子
# ==================================================================
# 有些配置值改了之后，已经构造好的对象还持有旧快照（LLM 单例等）。
# 重建动作属于 app 层，这里只留注册表，避免 runtime_config 反向依赖 app。

_RELOAD_HOOKS: dict[str, Any] = {}


def register_reload_hook(kind: str, hook: Any) -> None:
    """注册某个重建动作（`llm`）。app 启动时调用。"""
    _RELOAD_HOOKS[kind] = hook


def run_reload_hooks(kinds: Iterable[str]) -> list[str]:
    """执行指定的重建动作，返回真正跑成功的那些。

    一个钩子失败不能影响其它钩子——配置已经落库并生效了，
    重建失败只是旧对象继续用旧快照，要好过整个请求 500。
    """
    done: list[str] = []
    for kind in sorted(set(kinds)):
        hook = _RELOAD_HOOKS.get(kind)
        if hook is None:
            logger.warning("[runtime-config] 没有注册重建钩子: %s", kind)
            continue
        try:
            hook()
            done.append(kind)
        except Exception as exc:
            logger.error("[runtime-config] 重建 %s 失败: %s", kind, exc)
    return done


# ==================================================================
# 测试钩子
# ==================================================================

def reset_for_tests() -> None:
    """清掉内存缓存、环境变量备份和版本号，让状态回到"从没加载过"。"""
    global _ENV_BACKUP, _REVISION
    _CACHE.clear()
    _ENV_BACKUP = {}
    _REVISION = 0

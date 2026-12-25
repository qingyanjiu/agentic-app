# 智慧园区问答智能体（agentic-app）

面向智慧园区的**多域问答智能体后端**：自然语言提问 → 意图识别 → 调 MCP（Java sidecar）拿数据 →
模板或模型组织成人话，通过 WebSocket 流式返回；同时承载 UE 3D 场景控制的下发通道。

> **总体架构、流程与设计思路见 [`docs/架构文档.md`](docs/架构文档.md)；各核心功能细节拆到独立文档，完整索引见 [`docs/README.md`](docs/README.md)。**
>
> 当前分支 `feature/loop-only`：已经**彻底移除 LangChain / LangGraph**——
> 13 张业务图、报告生成（gen_doc）、语音链路、旧记忆持久化均已删除；
> 业务问答统一走 `agent/loop`（loop agent），场景控制是顺序调用的 `agent/scene_control.py`。

## 能力概览

- **13 个业务域**：人员态势、安防态势、食堂、车辆、信息发布、能源、会议、消防、周界、孪生巡检、
  设备查询（台账口径）、设备状态、综合概览；69 个子类型。
- **两级通道（仅 `AGENT_BACKEND=python`）**：L1 预路由命中 → 不调模型直接答（模板 + 结构化清单）；
  L2 loop agent → 模型自选工具、多轮调用，全程流式。切到 `smart-bot` 后端时没有 python 的
  L1/L2 直出链路，业务问答交给 SMART_BOT agent 服务；smart-bot 在调用前启用 L1 模块路由
  （正则 + BGE 多标签 + LLM 兜底），只收敛每轮 MCP 工具面、不直出答案，见
  [`docs/L1模块路由与工具面设计.md`](docs/L1模块路由与工具面设计.md)。
- **场景控制**：20 个场景动作（切楼层、看监控、改天气、防区布防…），设备名自动解析成点位 tag。
- **结构化清单**：设备列表由工具层产出 `list` 事件，不经模型改写。
- **运营统计**：四张埋点表（token 用量 / 每轮时长 / 每次工具调用 / 在线连接采样），
  大屏通过 `/admin/api/{token,overview,intent,connections}` 读取。

## 快速开始

```bash
pip install -r requirements.txt          # 只含直接依赖（无 langchain 家族）
uvicorn app:app --host 0.0.0.0 --port 8001
```

必需的环境变量（其余有默认值，见架构文档第 10/13 节）：

```bash
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-flash
LLM_API_KEY=sk-xxx
MCP_BASE_URL=http://<sidecar-host>:2223/mcp    # Java MCP sidecar
```

调试页：直接用浏览器打开 `web/index.html`（纯静态，后端不在 8001 时在 URL 上带 `?ws=ws://host:port`）。
业务端点只有 WS `/chat`；另有 `/admin/api/*` 四个只读统计接口给大屏用（上传/报告/语音这类 HTTP 接口没有）。

### 整体 Docker 部署（agentic-app + smart-bot + mcp-sidecar）

完整栈部署文件统一放在本仓库的 `deploy/` 目录：

- `deploy/docker-compose.yml`：`agentic-app` + `smart-bot` + `mcp-sidecar` + 可选 `redis`
- `deploy/env.docker.example`：三端完整部署 `.env` 模板（复制为 `deploy/.env`）
- `deploy/Dockerfile`：agentic-app 镜像构建；`deploy/docker-start.sh`：容器启动脚本
- 三端配置项、部署步骤与排障见 [`deploy/部署与配置说明.md`](deploy/部署与配置说明.md)
- 三端镜像构建文件：`deploy/Dockerfile`、`mcp-sidecar/Dockerfile`、smart-bot 源码仓库 `apps/smart-bot-agent/Dockerfile`

旧的 `docker-compose.dev.yml` 和 `mcp-sidecar/docker-compose.yml` 已删除；新部署以 `deploy/` 为准。

### Agent 后端切换（默认 python）

业务问答的 loop 槽位可以换成 SMART_BOT agent 服务：

```bash
AGENT_BACKEND=smart-bot                       # 默认 python（现有 agent/loop，行为不变）
SMART_BOT_AGENT_URL=ws://127.0.0.1:8100/agent  # SMART_BOT agent 服务地址（默认值同左）
```

**配置只有一份，就在本仓库**：模型 `LLM_*`（smart-bot 只支持 `LLM_TYPE=openai`）、业务 MCP
（`MCP_SERVERS_FILE` 指定文件，默认 `config/mcp_servers.yaml`；数据库 `MCP_SERVERS_JSON` 优先）+ `MCP_BASE_URL`/
`MCP_API_KEY`/`MCP_CALL_TIMEOUT`、业务提示词（`SMART_BOT_SYSTEM_PROMPT_FILE`，默认
`config/smart_bot_prompt.md`；运行时配置 `SMART_BOT_SYSTEM_PROMPT` 优先）由 `agent/smart_bot_config.py`
组装，经 `GET /internal/smart-bot/config` 提供给 agent 服务定期拉取（默认 30 秒一次，见 `docs/架构文档.md` 5.5）；
`SMART_BOT_MCP_SERVERS=local,devicequery` 可选限定暴露给 smart-bot 的 server（留空 = 全部非
`direct_client` server，scene/knowledge 自动跳过）。可选配置 `SMART_BOT_CONFIG_TOKEN` 作为拉取共享令牌
（不配时接口只允许本机回环访问）。smart-bot 源码仓库 `apps/smart-bot-agent` 的 `.env` 只保留进程级参数
（监听、目录、TTL、`SMART_BOT_AGENT_CONFIG_URL`、拉取间隔/令牌等），模型/MCP/提示词不用再配。
这些配置也可以在数据库运行时配置里改（后台配置页 `agent_back` 或 `/admin/api/config`；`MCP_SERVERS_JSON`
与 `SMART_BOT_SYSTEM_PROMPT` 已在页面展示，JSON 保存前会校验结构），见架构文档 5.5.7。
**配置文件位置**：本地直跑环境变量在 `.env`（模板 `.env.example`），Docker 部署使用 `deploy/env.docker.example` 复制到 `deploy/.env`；数据库运行时配置（`runtime_config.py` 的
`t_runtime_config`，后台配置页/`/admin/api/config`）优先于 `.env`；MCP 列表按数据库 `MCP_SERVERS_JSON` >
`.env` 的 `MCP_SERVERS_FILE` > `config/mcp_servers.yaml`，业务提示词按数据库 `SMART_BOT_SYSTEM_PROMPT` >
`SMART_BOT_SYSTEM_PROMPT_FILE` > `config/smart_bot_prompt.md`（见 `config/README.md`）。
`AGENT_BACKEND` / `SMART_BOT_AGENT_URL` 在后台运行时配置（`/admin/api/config`）里也能改，下一轮生效；
模型/MCP/提示词改动在 agent 下一次拉取（默认 ≤30 秒）后生效。只影响业务问答，`mode=kb`、场景控制、
历史落盘、埋点与运营后台不变。`smart-bot` 后端不使用 python 的 L1 直出 / 槽位抽取 / 13 域工具；
`agent/smart_bot_routing.py` 的 L1 模块路由（正则 + 现有 BGE 多标签 + LLM 兜底）只选择本轮候选
MCP 模块并收敛 smart-bot 的工具面，不直出答案，设计见
[`docs/L1模块路由与工具面设计.md`](docs/L1模块路由与工具面设计.md)。在 loop 槽位分流前统一执行
前置过滤（`agent/query_filter.py`，规则与固定回复写在代码里，python 与 smart-bot 共用；命中直接
返回固定话术、不调用 agent、不落历史），未命中的语义范围/超范围拒答由系统提示词约束（smart-bot
写在 `config/smart_bot_prompt.md`）；场景 `/mcp/scene` 与知识库直连仍在本仓库。当前能力对照、
配置说明和限制见 `docs/架构文档.md` 5.5（重点 5.5.2、5.5.6）。

## 目录速览

```
app.py                 FastAPI 入口：WS /chat、/admin/api 只读统计、分流编排
admin_api/             运营后台只读统计（token / overview / intent / connections）
agent/loop/            Loop Agent（router / pipeline / agent / domains / runtime / ws_bridge）
agent/backend.py       Agent 后端开关（AGENT_BACKEND=python|smart-bot）
agent/smart_bot_config.py  smart-bot 唯一配置源（LLM / MCP / 提示词）
agent/smart_bot_config_api.py  GET /internal/smart-bot/config：供 smart-bot 定期拉取配置
config/                本地配置模板（mcp_servers.yaml / smart_bot_prompt.md；见 config/README.md）
agent/smart_bot_bridge.py  SMART_BOT agent 服务 WS 桥接（AGENT_BACKEND=smart-bot 时启用）
agent/scene_control.py UE 场景控制编排（顺序调用，无图引擎）
agent/intent/          意图分类（BGE 向量）+ 槽位抽取（正则/词典）
mcp_client/            MCP 配置与直连客户端（scene / knowledge）
memory/                追问态、对话历史落盘、四张埋点表（token / event / intent / conn）
utils/                 WS 计时代理、在线连接计数
models/llm.py          唯一模型配置（openai 兼容 / ollama）
web/                   调试页（纯静态，直接用浏览器打开）　tests/  pytest　scripts/  打包与冒烟
```

## 测试

```bash
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 python3 -m pytest tests -q
# 期望：618 passed / 1 skipped / 7 xfailed
python tools/eval_intent.py                  # 意图识别评测门禁（分级退出码）
```

## 打包

```bash
./scripts/pack.sh                # 输出 agentic-app-src-<时间>.zip，含 BGE 模型，不含 .git / 缓存 / 部署产物
```

## 文档

| 文档 | 用途 |
|---|---|
| [`docs/README.md`](docs/README.md) | 文档索引：总体文档与各核心功能文档入口 |
| [`docs/架构文档.md`](docs/架构文档.md) | 总体架构、流程与设计思路（**先看这个**） |
| [`docs/L1模块路由与工具面设计.md`](docs/L1模块路由与工具面设计.md) | smart-bot L1 候选模块路由（正则 + BGE + LLM 兜底）、会话工具范围与协议（已实现） |
| [`deploy/部署与配置说明.md`](deploy/部署与配置说明.md) | 三端整体 Docker 部署、env.docker.example 与配置说明 |
| [`deploy/安全配置说明.md`](deploy/安全配置说明.md) | 令牌/密钥等安全配置清单、两边一致性、连接故障对照与上线检查 |
| [`docs/Skill与MCP添加说明.md`](docs/Skill与MCP添加说明.md) | Skill 添加方式，以及 MCP server 的插件类配置与生效方式 |
| [`docs/对话机器人集成说明.md`](docs/对话机器人集成说明.md) | 对话机器人原生组件与 iframe + `embed.js` 两种集成方式、鉴权与 `tf_park_ue` 示例 |
| [`docs/Java-MCP接口清单与模拟返回格式.md`](docs/Java-MCP接口清单与模拟返回格式.md) | MCP 工具与字段口径 |
| [`docs/UE场景控制接入说明.md`](docs/UE场景控制接入说明.md) | 场景工具清单与 UE 侧对接 |
| [`docs/前端对接-设备清单事件.md`](docs/前端对接-设备清单事件.md) | `list` 事件与前端渲染契约 |
| [`docs/智能体待办清单.md`](docs/智能体待办清单.md) | 在办清单与优先级 |
| [`docs/性能优化关注清单.md`](docs/性能优化关注清单.md) | 性能潜在瓶颈、观测指标、触发条件与候选优化 |
| [`docs/智能体技能化方案.md`](docs/智能体技能化方案.md) | skill 化方案（未实施） |
| [`docs/问题排查记录.md`](docs/问题排查记录.md) | 历史 bug 案例（代码注释按「案例 N」引用） |
| [`docs/语料评测记录.md`](docs/语料评测记录.md) | 意图分类基线与阈值依据 |
| [`docs/测试方案.md`](docs/测试方案.md) | 分层测试与门禁 |

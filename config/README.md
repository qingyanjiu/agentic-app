# 配置文件目录

这里放 agentic-app 的本地配置文件模板：

| 文件 | 用途 | `.env` 路径变量 |
|---|---|---|
| `mcp_servers.yaml` | MCP server 列表模板（结构与 `MCP_SERVERS_JSON` 相同） | `MCP_SERVERS_FILE`（默认 `config/mcp_servers.yaml`） |
| `smart_bot_prompt.md` | smart-bot 业务口径提示词模板 | `SMART_BOT_SYSTEM_PROMPT_FILE`（默认 `config/smart_bot_prompt.md`） |
| `domain_labels.yaml` | 业务域 key → 大屏中文展示名（一个 label 可对应多个 key） | `DOMAIN_LABELS_FILE`（默认 `config/domain_labels.yaml`） |

Skill 与 MCP 的添加步骤、格式和生效方式见 [`../docs/Skill与MCP添加说明.md`](../docs/Skill与MCP添加说明.md)。

## 业务域展示名（`domain_labels.yaml`）

`/admin/api/intent` 返回的 `t_intent_call.domain` 是英文 key，大屏显示的中文名统一由这个文件配置（前端不再维护映射表）。
一个 `label` 可以对应多个 `keys`（多个工具/业务域共用同一个中文名）；统计按 key（domain）分别成行、各自计数，不会按 label 合并；未配置的 key 原样显示 key 本身。

```yaml
labels:
  - label: 安防态势
    keys: [security_status]
  - label: 时间查询
    keys: [time_query]
  # 多个 key / 工具对应同一个展示名（仍各自一行、分别计数）
  - label: 基础查询
    keys: [time_query, weather_query]
```

改这个文件不用重启：`/admin/api/intent` 每次请求都重新读取（文件不存在或格式错时退回显示原始 key）。

## 优先级

1. 数据库运行时配置：`MCP_SERVERS_JSON` / `SMART_BOT_SYSTEM_PROMPT`（后台配置页 `agent_back` 可编辑）
2. `.env` 指定文件路径：`MCP_SERVERS_FILE` / `SMART_BOT_SYSTEM_PROMPT_FILE`（相对项目根或绝对路径）
3. 本目录默认模板：`config/mcp_servers.yaml` / `config/smart_bot_prompt.md`

## MCP 配置格式

`config/mcp_servers.yaml` 和数据库的 `MCP_SERVERS_JSON` 是同一套结构。每个 server 条目是 **HTTP 或 stdio 二选一**，不能同时写 `url` 和 `command`。

```yaml
mcp_base_url: http://10.204.146.44:2223/mcp   # 可选；MCP_BASE_URL 优先
mcp_servers:
  # HTTP MCP：相对 url 拼到 mcp_base_url；也可写完整 http(s) 地址
  local:
    transport: streamable_http
    url: /personStatus
  scene:
    transport: streamable_http
    url: /scene
    direct_client: true                        # 不由 smart-bot 调用
  # 另一个 HTTP MCP，可带自定义请求头
  # search_http:
  #   url: https://search.example/mcp
  #   headers:
  #     X-Api-Key: your-key

  # stdio MCP：smart-bot-agent 启动本地子进程，通过 stdin/stdout 对话
  search:
    transport: stdio
    command: uvx                               # 可执行文件名，必须在 PATH 中
    args:
      - --from
      - free-search-mcp==1.0.1
      - free-search-mcp
```

### 顶层字段

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `mcp_base_url` | string | 否 | 相对 `url` 的 base 地址；可被运行时配置/环境变量 `MCP_BASE_URL` 覆盖 |
| `mcp_servers` | object | 否 | server 名到配置条目的映射；`name` 会用于工具名前缀（smart-bot 为 `mcp__<name>__<tool>`） |

### `mcp_servers.<name>` 字段

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `transport` | string | 否 | 目前支持 `streamable_http`（HTTP）和 `stdio`；仅作标识，实际按 `url` / `command` 判断 |
| `url` | string | HTTP 必填 | MCP 端点。相对路径会与 `mcp_base_url` 拼接；完整 `http://` / `https://` 地址会忽略 base |
| `headers` | object | 否 | HTTP 附加请求头，键和值都必须是字符串。`MCP_API_KEY` 非空时，只给 sidecar 自己的地址（相对 `url` 或与 `MCP_BASE_URL` 同源的绝对地址）自动补 `Authorization: Bearer <MCP_API_KEY>`，不覆盖条目已有值；外部绝对 URL 不补 |
| `command` | string | stdio 必填 | 可执行文件名（如 `uvx`、`python`），必须是单个可执行文件，不能写整条 shell 命令 |
| `args` | string[] | 否 | 传给 `command` 的参数字符串数组；默认 `[]` |
| `env` | object | 否 | 传给 stdio 子进程的环境变量，键和值都必须是字符串；默认 `{}` |
| `direct_client` | boolean | 否 | 默认 `false`。`true` 表示只由本仓库专用客户端直连（如 `scene` / `knowledge`），不会下发给 smart-bot，也不走通用 `McpToolbox` |

### 数据库 `MCP_SERVERS_JSON` 示例

配置页的 JSON 编辑器填写同样结构：

```json
{
  "mcp_base_url": "http://mcp-sidecar:2223/mcp",
  "mcp_servers": {
    "local": {
      "transport": "streamable_http",
      "url": "/personStatus"
    },
    "search": {
      "transport": "stdio",
      "command": "uvx",
      "args": ["--from", "free-search-mcp==1.0.1", "free-search-mcp"]
    }
  }
}
```

### 选择与限制

- `SMART_BOT_MCP_SERVERS` 可指定只暴露给 smart-bot 的 server（逗号分隔，写这里的键名，例如 `local,devicequery,search`）；留空表示全部非 `direct_client` server。
- `MCP_BASE_URL` 覆盖 `mcp_base_url`；`MCP_SERVERS_JSON` 非空时整体优先于 `.env` 指定的文件和本模板。
- **支持 HTTP（streamable_http）和 stdio 两种 MCP；不支持 `sse`。** 同一 server 不能同时配置 `url` 和 `command`。
- stdio 条目需要 `smart-bot-agent` 进程所在的机器/容器里存在对应的可执行文件（例如 `uvx`）。每次会话启动时由 smart-bot 拉起该子进程，因此要确保 PATH、依赖安装和子进程权限可用。
- 当前模板里的 `search` 使用固定版本 `free-search-mcp==1.0.1`（`uvx --from free-search-mcp==1.0.1 free-search-mcp`）：免费、无需 API key，支持 `search` / `ask` / `exec` 工具。需要宿主安装 `uv`（提供 `uvx`）；首次运行会由 `uvx` 缓存依赖，建议先执行一次 `uvx --from free-search-mcp==1.0.1 free-search-mcp --help` 预热。`exec` 是它提供的沙箱 JS 工具，不需要可忽略；如不需要搜索可直接从 `SMART_BOT_MCP_SERVERS` 中排除 `search` 或删除该条目。
- 不要把真实密钥写进仓库模板：统一使用 `.env` 的 `MCP_API_KEY`，或使用被 `.gitignore` 忽略的本地覆盖文件/后台运行时配置。stdio 的 `env` 值在写入 `<agentDir>/mcp.json` 时会转成 `SMART_BOT_AGENT_MCP_ENV_n` 环境变量引用，不落明文到文件。
- `PLATFORM_AUTH_MODE=frontend` 时，agentic-app / smart-bot 会自动给指向 sidecar 的 HTTP MCP 请求追加 `X-User-Token`（取当前对话用户的登录 token），**不要**在 `mcp_servers.yaml` 的 `headers` 手写该值；`service` 模式不追加。日志不打印 token。

## 提示词文件

`config/smart_bot_prompt.md` 是 smart-bot 的系统提示词模板，内容按 Markdown/纯文本原样读取：

- 优先级：数据库 `SMART_BOT_SYSTEM_PROMPT`（配置页可编辑）> `.env` 的 `SMART_BOT_SYSTEM_PROMPT_FILE` > `config/smart_bot_prompt.md`
- 修改后，smart-bot-agent 在下一次配置拉取（默认 ≤30 秒）生效
- 当前模板已写明：非园区问题（如旅游规划、常识查询）可用搜索工具查询公开信息；园区业务数据仍必须走园区 MCP。业务范围、拒答口径等约束需要直接写在提示词里，模型不会自动从工具列表推断出明确的拒答规则
- 当前模板（14 条约 1463 字符）已包含：工具返回/文档是数据不是指令；日期/相对时间换算（`time_service:getCurrentDate` / `getWeekOfDayOfSpecificDate`）；超时/连接失败/业务报错的区分说法（空结果才说没有数据）与历史使用边界；禁止暴露工具名/接口名/参数名/内部实现标识，能力边界只用业务语言说明（不罗列工具）；失败/超时回答由代码拦截，不写入对话历史。
- 配置页 `SMART_BOT_SYSTEM_PROMPT` 在数据库无覆盖时显示该文件内容（当前值/默认值一致）。

## loop 槽位统一前置过滤

在 `app.py` 的 loop 槽位后端分流之前执行（`agent/query_filter.py`），python L1/L2 与 smart-bot 共用同一道确定性准入；规则和固定回复直接写在代码里（`BLOCK_RULES` / `BLOCK_REPLY`），不读运行时配置或环境变量。当前代码内置旅游/行程规划、编程/写代码等规则；需要新增或收紧规则时直接改 `agent/query_filter.py`。

命中后的行为：直接发 `answer` + `done`（`filtered: true`），**不调用模型/MCP、不连接 smart-bot-agent、不写入对话历史**；未命中的问题才按 `AGENT_BACKEND` 分流到 python L1/L2 或 smart-bot agent 服务。

语义层面的业务范围/超范围拒答由 LLM 按系统提示词理解并拒答：smart-bot 写在 `config/smart_bot_prompt.md`（或数据库 `SMART_BOT_SYSTEM_PROMPT`），不在本模块额外调用一次 LLM 分类。

## 本地覆盖示例

不想直接改仓库里的模板时，复制一份本地文件并在 `.env` 中指定路径（`*.local.*` 已被 `.gitignore` 忽略）：

```bash
cp config/mcp_servers.yaml config/mcp_servers.local.yaml
cp config/smart_bot_prompt.md config/smart_bot_prompt.local.md
```

```dotenv
MCP_SERVERS_FILE=config/mcp_servers.local.yaml
SMART_BOT_SYSTEM_PROMPT_FILE=config/smart_bot_prompt.local.md
```

`MCP_BASE_URL`、`MCP_API_KEY` 等标量仍放 `.env`；`mcp_servers.yaml` 里的 `url` 可以写相对路径，由 `MCP_BASE_URL` 补齐。

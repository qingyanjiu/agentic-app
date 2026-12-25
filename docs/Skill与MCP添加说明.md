# Skill 与 MCP 添加说明

> 更新日期：2026-12-17

本文单独说明两类扩展怎么做：

- **Skill（技能）**：放在 smart-bot-agent 所在机器/容器对应目录里的 `SKILL.md`，由 smart-bot 会话发现，属于**提示词/业务文档型扩展**。
- **MCP（插件类工具）**：在 agentic-app 里统一配置 server，再由 agentic-app 下发给 smart-bot-agent，属于**工具接入型扩展**。

两者不是一套配置：skill 不走 agentic-app 配置接口，MCP 不维护在 smart-bot 的 `mcp.json` 里（集成模式下该文件会被拉取配置重写）。

相关文档：

- MCP 配置文件字段与优先级：[`../config/README.md`](../config/README.md)
- 三端整体部署：[`../deploy/部署与配置说明.md`](../deploy/部署与配置说明.md)
- 令牌与密钥一致性：[`../deploy/安全配置说明.md`](../deploy/安全配置说明.md)
- smart-bot 服务说明：smart-bot 源码仓库 `apps/smart-bot-agent/README.md`

---

## 1. Skill 添加方式

### 1.1 先回答：是不是把文件放到 smart-bot 机器对应目录就行？

**是的。** 当前 smart-bot-agent 支持 smart-bot 的 skill 发现机制，但没有独立的 skill 管理 API，也没有通过 agentic-app 下发 skill。新增/修改 skill 就是在 smart-bot-agent 所在主机/容器对应的挂载目录里放目录和 `SKILL.md`。

每个 skill 一个目录，目录里必须有 `SKILL.md`：

```text
<skills-root>/
└── my-skill/
    ├── SKILL.md
    ├── references/
    │   └── field-dictionary.md
    └── assets/
        └── example.json
```

### 1.2 Skill 目录位置

smart-bot 启动时会从以下两个位置发现 skill：

| 级别 | 本地直跑默认路径（smart-bot 源码仓库内） | Compose 宿主机路径 | 容器内路径 | 挂载权限 |
|---|---|---|---|---|
| agent 级 | `apps/smart-bot-agent/data/agent/skills/<name>/SKILL.md` | `${SMART_BOT_DATA_DIR}/agent/skills/<name>/SKILL.md` | `/data/smart-bot/agent/skills/<name>/SKILL.md` | 可写挂载（运行配置也在这里，**默认目录**） |
| 项目级 | `apps/smart-bot-agent/data/default/.smart-bot/skills/<name>/SKILL.md` | `${SMART_BOT_DATA_DIR}/default/.smart-bot/skills/<name>/SKILL.md` | `/data/smart-bot/default/.smart-bot/skills/<name>/SKILL.md` | 只读挂载，适合共享业务文档型 skill |

说明：

- 实际路径由 `SMART_BOT_AGENT_DIR` 和 `SMART_BOT_AGENT_WORKSPACE` 决定；Compose 默认 `SMART_BOT_AGENT_HOME=/data/smart-bot`，所以落到 `/data/smart-bot/agent` 和 `/data/smart-bot/default`。
- 同一个 smart-bot 实例的所有会话共享这两个目录；`default` 目录下放业务口径、字段字典、示例和 skill，适合作为团队共享知识。
- 目录里包含 `SKILL.md` 的文件夹会被当作一个 skill 根；会递归扫描子目录。不要把 skill 目录命名成 `.xxx` 或放进 `skills/` 下的隐藏子目录（扫描会跳过隐藏目录）；`default/.smart-bot/skills` 是固定的项目级入口，按上面的固定路径放置即可。
- 修改 skill 文件不需要改 agentic-app 配置，也不会触发 smart-bot 配置拉取变更。

### 1.3 Compose 挂载说明（没有单独的 `skills` 挂载）

当前 [`../deploy/docker-compose.yml`](../deploy/docker-compose.yml) 中，smart-bot 容器只挂载两个父目录，没有单独的 `skills` 挂载：

```yaml
volumes:
  - ${SMART_BOT_DATA_DIR}/agent:/data/smart-bot/agent
  - ${SMART_BOT_DATA_DIR}/default:/data/smart-bot/default:ro
```

所以 skill 不需要再改 Compose：

- agent 级 skill 放在 `${SMART_BOT_DATA_DIR}/agent/skills/<name>/SKILL.md`，通过第一个挂载进入容器 `/data/smart-bot/agent/skills/<name>/SKILL.md`；
- 项目级 skill 放在 `${SMART_BOT_DATA_DIR}/default/.smart-bot/skills/<name>/SKILL.md`，通过第二个挂载进入容器 `/data/smart-bot/default/.smart-bot/skills/<name>/SKILL.md`。

`SMART_BOT_DATA_DIR` 的默认值是 `agentic-app/deploy/smart-bot-data`（见 [`../deploy/env.docker.example`](../deploy/env.docker.example)）；如果在 `deploy/.env` 中改过它，以实际值为准。

首次用 Compose 部署时先准备目录，避免 Docker 自动创建出属主不对的目录：

```bash
cd /Users/louisliu/dev/AI_projects/agentic-app/deploy
SMART_BOT_DATA_DIR="${SMART_BOT_DATA_DIR:-$PWD/smart-bot-data}"
mkdir -p "$SMART_BOT_DATA_DIR/agent/skills/<skill-name>" \
         "$SMART_BOT_DATA_DIR/default/.smart-bot/skills"
```

说明：

- `agent/` 是可写挂载，容器以默认 UID/GID `10001` 运行；运行配置和 skill 文件都需要该用户可读，`agent/` 目录本身需要可写。宿主机目录属主不一致时，按部署说明调整 `SMART_BOT_UID`/`SMART_BOT_GID` 或执行 `chown`。
- `default/` 是只读挂载，只放业务文档、口径和 skill 即可；容器不会往这个目录写文件。
- 如果 Compose 环境变量里覆盖了 `SMART_BOT_AGENT_DIR` 或 `SMART_BOT_AGENT_WORKSPACE`，skill 目录要按新的目录路径放置；默认不覆盖时就是上面两个挂载路径。
- 修改宿主机 `agent/` 或 `default/` 下的 skill 文件后，按 1.6 的方式让新会话加载（新增/修改 skill 本身不会触发配置拉取）。

### 1.4 `SKILL.md` 格式

建议使用标准的“目录 + `SKILL.md`”形式，开头写 frontmatter，后面写直接可执行的指令：

```markdown
---
name: device-query-guide
description: 查询园区设备清单、设备详情时的业务口径和字段解释。用户询问设备位置、状态、厂商或设备详情时使用。
---

# 设备查询指南

1. 查询设备前先阅读 `references/field-dictionary.md`。
2. 设备清单优先调用 `mcp__devicequery__...` 工具。
3. 返回中缺少字段时按字段字典解释，不要自行编造。
```

frontmatter 要点：

- `description`：**必填**，最多 1024 个字符。写清楚“这个 skill 做什么、什么时候应该使用”，模型靠它决定是否读取该 skill；没有 description 的 skill 不会被加载。
- `name`：建议填写，并和目录名一致；只允许小写字母、数字和连字符，长度不超过 64，不能以连字符开头/结尾，不能出现连续 `--`。
- 可选字段：`license`、`compatibility`、`metadata`、`disable-model-invocation`（隐藏自动选择）等；`allowed-tools` 只是规范字段，smart-bot 目前会解析但不会据此授予工具权限。
- frontmatter 写错、缺少 description、文件不可读时，该 skill 不会正常加载；可查看 smart-bot 启动日志中的资源告警。
- `SKILL.md` 正文中可以引用 skill 目录内的 `references/`、`assets/` 等相对路径；模型会用 `read` 工具读取 `SKILL.md` 和引用的文件。

### 1.5 smart-bot 下 skill 的能力边界

smart-bot-agent 只开放以下工具：

```text
read, ls, grep, find, mcp__*
```

因此：

- **支持**：指令型 skill、只读文档/字段字典/示例、引导模型调用已有 MCP 工具的 skill。
- **不支持**：需要执行 shell 脚本、`bash`、`edit`、`write` 或修改文件的 skill（即使 skill 目录里放了脚本，也无法在 smart-bot 里执行）。
- skill 文件仍会被模型通过只读工具读取；不要把密钥、口令或不该让模型看到的内容放进 skill 目录。

### 1.6 生效时机与验证

- skill 在**新建 smart-bot 会话时**被发现并注入可用 skill 列表；已有内存会话不会热重载。
- 添加或修改 `SKILL.md` 后，任选一种方式生效：
  1. 前端新建会话（产生新的 `session_id`）；
  2. 重启 smart-bot-agent；
  3. 等待模型/MCP/提示词配置更新释放旧会话，或等待空闲会话 TTL 释放后新建会话。
- smart-bot 没有 `/reload` 交互命令；不要依赖交互式热重载。
- 多个 smart-bot 实例/多台机器部署时，每个实例都需要各自有这份 skill 文件；当前没有统一分发机制。
- Compose 下容器以非 root 用户运行（默认 UID/GID `10001`），放文件后要确保该用户能读取；如果放到可写的 `agent/skills/`，注意宿主机目录属主或 `SMART_BOT_UID` / `SMART_BOT_GID` 对齐。

---

## 2. MCP 添加方式

### 2.1 配置归属：只在 agentic-app 配，不在 smart-bot 维护 `mcp.json`

`AGENT_BACKEND=smart-bot` 时，统一配置源是 **agentic-app**：

```text
agentic-app 读取 config/mcp_servers.yaml（或 MCP_SERVERS_JSON）
  → GET /internal/smart-bot/config 下发 mcp_servers
  → smart-bot-agent 写入 <agentDir>/mcp.json（exposure=direct，密钥用环境变量引用）
  → 新建 smart-bot 会话时连接 MCP server
```

因此：

- 不要在 smart-bot 的 `.env` 里再配模型、MCP 或提示词；
- 不要手工维护 smart-bot 的 `<agentDir>/mcp.json`，集成模式下它会被配置拉取覆盖；
- `scene` / `knowledge` 这类 `direct_client: true` 条目由 agentic-app 自己直连，不会下发给 smart-bot。

### 2.2 配置文件与优先级

MCP server 列表的优先级（从高到低）：

1. **数据库运行时配置 `MCP_SERVERS_JSON`**（后台配置页 `agent_back` 可编辑，JSON 结构）；
2. **`.env` 的 `MCP_SERVERS_FILE`** 指向的文件（默认 `config/mcp_servers.yaml`，相对项目根或绝对路径）；
3. 仓库模板 `config/mcp_servers.yaml`。

其他相关变量：

| 变量 | 作用 |
|---|---|
| `MCP_BASE_URL` | 覆盖配置顶层的 `mcp_base_url`；相对 `url` 会拼到它后面 |
| `MCP_API_KEY` | sidecar `/mcp/**` 的共享鉴权 key；非空时自动给 HTTP 条目补 `Authorization: Bearer <key>`（条目自己已有 `Authorization` 则保留原值） |
| `SMART_BOT_MCP_SERVERS` | 只把指定 key 暴露给 smart-bot，逗号分隔，如 `local,devicequery,search`；留空 = 所有非 `direct_client` server |
| `MCP_CALL_TIMEOUT` | 下发给 smart-bot 的 MCP 调用超时（秒） |

> 注意：`MCP_API_KEY` 是 agentic-app 与 sidecar 共用的应用层 key，不是第三方 MCP 服务的通用密钥。**自动补的 `Authorization` 只发给 sidecar 自己的地址**（相对 `url` 拼出来的地址，或与 `MCP_BASE_URL` 同源的绝对地址）；外部 HTTP MCP（完整 URL 且与 `MCP_BASE_URL` 不同源）**不会**收到内部 key，需要认证就在该条目自己的 `headers` 里写。

### 2.3 两种 MCP 配置方式

每个 server 条目只能二选一：**HTTP `url`** 或 **stdio `command`**，不能同时写两者；当前不支持 `sse`。

#### HTTP MCP

```yaml
mcp_servers:
  # 相对地址：由 MCP_BASE_URL 拼成完整地址（通常指向 sidecar）
  local:
    transport: streamable_http
    url: /personStatus

  # 外部完整 HTTP MCP（按实际服务地址填写；需要认证时加 headers）
  external_search:
    transport: streamable_http
    url: https://search.example.com/mcp
    headers:
      X-Api-Key: <按需填写，优先放本地覆盖文件或运行时配置>
```

字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `transport` | string | 可选，标识用 `streamable_http`；实际按 `url` / `command` 判断 |
| `url` | string | 必填；相对路径会拼 `mcp_base_url` / `MCP_BASE_URL`，完整 `http://` / `https://` 地址忽略 base |
| `headers` | object | 可选；键值都必须是字符串 |
| `direct_client` | boolean | 默认 `false`；只有 agentic-app 专用直连的 `scene` / `knowledge` 才设为 `true` |

#### stdio MCP

适合本地子进程型 MCP（如 `uvx`、`python` 启动的脚本）：

```yaml
mcp_servers:
  search:
    transport: stdio
    command: uvx
    args:
      - --from
      - free-search-mcp==1.0.1
      - free-search-mcp
    # env:
    #   SOME_TOKEN: "..."
```

字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `transport` | string | 可选，标识用 `stdio` |
| `command` | string | 必填；单个可执行文件名（如 `uvx` / `python`），不能写整条 shell 命令 |
| `args` | string[] | 可选；字符串数组，默认 `[]` |
| `env` | object | 可选；传给子进程的环境变量，键值都必须是字符串 |
| `direct_client` | boolean | 默认 `false` |

**stdio 必须有对应可执行文件**：`command` 要在 smart-bot-agent 进程所在的宿主机/容器 `PATH` 中。Compose 镜像已包含 `uv`/`uvx`；第三方包首次运行可能需要外网下载缓存。第三方包建议固定版本（如 `free-search-mcp==1.0.1`），升级时显式改版本号。

### 2.4 新增一个 MCP server 的步骤

1. **选择类型**：sidecar 已提供的 HTTP 端点用相对 `url`；外部 HTTP MCP 用完整 URL；本地程序用 stdio。
2. **写条目**：
   - 临时/本地调试：复制 `config/mcp_servers.yaml` 为 `config/mcp_servers.local.yaml`（已 gitignore），在 `.env` 设置 `MCP_SERVERS_FILE=config/mcp_servers.local.yaml`；或直接在配置页编辑 `MCP_SERVERS_JSON`。
   - 如果是新增到模板，改 `config/mcp_servers.yaml`；不要把真实密钥写进仓库模板。
3. **处理白名单**：如果当前已设置 `SMART_BOT_MCP_SERVERS`，把新 server 的 key 加入逗号列表，否则它不会下发给 smart-bot；留空则自动包含所有非 `direct_client` server。
4. **鉴权配置**：sidecar 的 `/mcp/**` 需要 `.env` 的 `MCP_API_KEY` 非空，并同时注入 agentic-app 与 mcp-sidecar（Compose 共用同一个变量）；外部 HTTP MCP 的额外 header/stdio 的 `env` 放本地被忽略的配置文件或配置中心，不要提交到仓库。
5. **等待生效**：
   - 改 `config/mcp_servers.yaml` 内容：agentic-app 每次被拉取时重新读取文件，smart-bot 在下一次拉取（默认 ≤30 秒）生效；
   - 改 `.env` 的 `MCP_SERVERS_FILE` 路径或 Compose 环境变量：需要重启/重建 agentic-app（Compose 用 `docker compose up -d`）；
   - 改配置页 `MCP_SERVERS_JSON`：保存后下一次拉取生效；
   - 改 `MCP_API_KEY`：只能改 `deploy/.env`（配置中心不含该项、不入库），改完重建 agentic-app、smart-bot 与 mcp-sidecar，保证两边同值（详见安全配置说明）。
6. **检查日志与调用**：
   - smart-bot 日志应出现 `config applied -- ... mcp=<数量> [server...]`，且 server 列表包含新 key；失败会有 `config pull failed`；
   - 工具名格式为 `mcp__<server>__<tool>`；用一句会触发该工具的问题验证；
   - 订阅/调用失败时，确认 `MCP_API_KEY` 一致、stdio 的 `command` 在容器内可执行、外部 HTTP 地址可达、超时未过短。

### 2.5 独立调试模式（不使用 agentic-app 时）

只有在没有配置 `SMART_BOT_AGENT_CONFIG_URL`、需要 standalone 调试时，才使用 smart-bot 侧的：

- `SMART_BOT_AGENT_MCP_FILE`：指向一个 `mcpServers` JSON 文件（如 `mcp.local.json`），启动时复制为 `<agentDir>/mcp.json`；
- 该 JSON 支持 `url` / `headers` 或 `command` / `args` / `env`、`exposure`、`timeout`、`enabled`、`toolExposure` 等 smart-bot 格式字段；
- `mcp.local.json` 已在 `.gitignore` 中，不要提交密钥。

**接入 agentic-app 后，以上 standalone 配置会被拉取到的上游配置覆盖**，正常部署不要走这条路径。

---

## 3. 常见问题速查

| 问题 | 原因与处理 |
|---|---|
| 放了 `SKILL.md` 但模型不知道 | 确认路径是 `<SMART_BOT_AGENT_DIR>/skills/<name>/SKILL.md` 或 `<workspace>/.smart-bot/skills/<name>/SKILL.md`；确认 frontmatter 有非空 `description`；新建会话或重启 smart-bot |
| skill 说执行脚本，但模型不执行 | smart-bot 没有 `bash` / `edit` / `write`，只开放只读文件和 MCP 工具；改为用 MCP 工具或纯指令文档 |
| 新增 MCP 后日志 `mcp` 数量没变 | 检查 `SMART_BOT_MCP_SERVERS` 白名单是否包含新 key；检查是否误设为 `direct_client: true`；确认配置拉取成功（无 `config pull failed`） |
| 加了 MCP 但工具调用 401 | 检查 agentic-app 与 mcp-sidecar 的 `MCP_API_KEY` 是否一致且非空；外部 HTTP MCP 检查自己的 header；改完需重建相关容器 |
| stdio MCP 报 command 不存在 | `command` 必须在 smart-bot 容器/宿主机的 PATH 中；确认镜像/环境已安装对应命令，且 `args` 是字符串数组 |
| 改了 `mcp_servers.yaml` 没生效 | 等待 smart-bot 下一次拉取（默认 30 秒）或重启；如果改的是 `MCP_SERVERS_FILE` 路径或 Compose env，需要重建 agentic-app；同时检查配置中心 `MCP_SERVERS_JSON` 是否覆盖了文件 |
| 改了 `MCP_API_KEY` 后 MCP 401 | 该 key 只在 `deploy/.env` 维护（配置中心不含此项、不入库）；确认 agentic-app 与 mcp-sidecar 用了同一个新值并都已重建，详见 [`../deploy/安全配置说明.md`](../deploy/安全配置说明.md) |

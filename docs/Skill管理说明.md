# Skill 管理说明

本文记录 smart-bot **agent 级 skill** 的管理方式：管理员在运营后台独立页面上传/删除 zip，agentic-app 校验并持久化，smart-bot 通过现有配置拉取通道同步到本地 `agentDir/skills/`，不依赖共享宿主机目录。

## 1. 作用域与存放位置

- 仅管理 **agent 级** skill：`<SMART_BOT_AGENT_DIR>/skills/<name>/SKILL.md`（容器内默认 `/data/smart-bot/agent/skills/`）。
- 不管理项目级 `<workspace>/.smart-bot/skills`；该目录在当前 Compose 中为只读挂载。
- 所有共享同一个 smart-bot 实例的会话共用这套 skill；按业务系统隔离不在本版范围。
- smart-bot 的资源加载器只扫描 `<agentDir>/skills`；宿主用户全局 `~/.agents/skills`、`~/.smart-bot/agent/skills` 和项目级 `.smart-bot/skills` / `.agents/skills` 默认屏蔽，避免开发机通用 skill 进入业务助手。

## 2. Skill zip 格式

- 一个 zip 只包含一个 skill，必须有一个 `SKILL.md`；可以位于 zip 根目录或一个顶层目录内。
- `SKILL.md` 的 YAML frontmatter 必填：
  - `name`：唯一标识，只能包含小写字母、数字和连字符，不能以连字符开头/结尾或连续出现，最长 64；
  - `description`：必填，最长 1024。
- `name` 同时作为 smart-bot 落盘目录名；同一名称再次上传视为覆盖更新，`version` 递增。
- 支持 skill 目录内附带其它说明/资源文件；文本按 UTF-8 存储，二进制文件转 base64。
- 安全限制：zip ≤ 2 MB、解压后总量 ≤ 2 MB、单文件 ≤ 1 MB、文件数 ≤ 100；拒绝加密 zip、软链接、绝对路径和 `../` 路径穿越。

示例：

```text
device-query-guide/
├── SKILL.md
└── references/
    └── fields.md
```

```markdown
---
name: device-query-guide
description: 查询设备台账时使用的口径和步骤
---

# 设备查询
...
```

## 3. 页面与接口

独立页面：运营后台 `/#/skills`（配置中心右上角有「Skill 管理」入口）。

| 接口 | 说明 |
|---|---|
| `GET /admin/api/skills` | 列出已上传 skill 元数据（名称、描述、文件列表、版本、原 zip、上传时间/来源） |
| `POST /admin/api/skills?filename=xxx.zip` | 上传 zip，请求体为原始 zip 字节；同名默认返回 409 |
| `POST /admin/api/skills?filename=xxx.zip&overwrite=1` | 确认覆盖同名 skill |
| `DELETE /admin/api/skills/{name}` | 删除 skill |

鉴权复用配置中心：`X-Admin-Token`（服务令牌，由反代注入）+ `X-Config-Token`（页面口令）；写接口要求 `CONFIG_TOKEN` 已配置。

上传失败返回 `422 {"detail":{"key":"skill_package","message":"..."}}`；同名冲突返回 `409 {"detail":{"key":"skill_conflict","message":"...","skill":{...}}}`。

## 4. 持久化

表 `t_smart_bot_skill`（`db/models.py::SmartBotSkill`）保存：

- `name`（主键）、`description`、`files_json`（规范化文件内容）、`revision`（内容 hash）；
- `version`（每次覆盖上传递增）、`original_filename`、`zip_sha256`、`zip_size`；
- `uploaded_by`、`created_at`、`updated_at`。

实现位于 `agent/skill_package.py`（zip 解析校验）、`memory/smart_bot_skill_store.py`（SQLite/MySQL 持久化）、`admin_api/skills.py`（管理接口）。

## 5. 下发与生效

1. `GET /internal/smart-bot/config` 的响应增加 `skills` 数组（`name`、`description`、`files`、`version`、`revision`）。
2. smart-bot 拉取配置后写入 `<agentDir>/skills/<name>/`，并在 `<agentDir>/.smart-bot-skills.json` 记录由 agentic-app 管理的目录及其已应用 `version` / `revision`。
3. 只重写 version/revision 变化或本地 `SKILL.md` 缺失的 skill；未变化时不重复写盘；删除没有下发的已管理目录；手工安装的 skill 目录不在 manifest 中，不会被清理。
4. 旧版配置没有 `skills` 字段时保持本地文件不变。
5. skill 变化会触发 smart-bot 释放旧会话；下一轮对话创建新会话并重新加载系统提示里的 skill 列表。日志会输出启动快照 `skills: count=N [...]`、配置应用 `config applied -- ... skills=N changed=M [name@vN]`，以及会话加载 `session created -- ... skills=N [...]`。
6. 不新增 smart-bot 入站管理端口或独立令牌，仍由 smart-bot 主动拉取配置接口。

## 6. 限制

- smart-bot 目前只开放 `read` / `ls` / `grep` / `find` 和 MCP 工具，没有 `bash` / `edit` / `write`；依赖 shell 执行或写文件的 skill 不能实际工作。
- 对话用户不能安装或管理 skill：`agent/query_filter.py` 会在进入模型前拦截“安装/上传/删除/修改 skill”等请求；系统提示也禁止模型假装操作。skill 只能由管理员在配置页 `/#/skills` 管理。
- 对话历史只用于上下文/指代，不作为 skill 清单或业务数据来源：系统提示要求以当前 `available_skills` 为准、业务数据每轮重新调 MCP 工具；skill 或提示词变化会释放旧会话。
- 第一版一个 zip 只能放一个 skill；多个 skill 需分别打包上传。
- 未上传原始 zip 归档；数据库保留规范化后的全部文件内容和原包 hash/文件名。

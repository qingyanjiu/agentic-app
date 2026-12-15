# Loop Agent 后续 TODO

> 状态：本文只记**未实施**的后续项（T18 已完成，见第 7 节）
> 前置条件：loop 主链路已上线（`feature/loop-only`：legacy / langchain 已整体移除，见 `docs/架构文档.md`）
> 更新日期：2026-12-15（探活样本改存进程内存、`t_topology_probe` 表已删、新增 `TOPOLOGY_PROBE_ENABLED`；见 `docs/架构文档.md` §9.4）

---

## 1. 总览

| 编号 | 事项 | 优先级 | 预估 | 前置条件 | 风险 |
|---|---|---|---|---|---|
| T1 | **分类埋点**（问题 + 分类结果 → SQLite） | **P0** | 半天 | 无 | 低 |
| T2 | 分类器语料补充 | P1 | 1 小时 | **业务确定提示词/问法** | 低 |
| T3 | 路由侧数据词否决 | P1 | 半小时 | 无 | 低 |
| T4 | 阈值校准（0.75 → 0.70） | P1 | 半天 | T2 完成 | 低 |
| T5 | 单中心改多中心分类 | P2 | 1–2 天 | T1 数据积累 | 中 |
| T6 | 会话存储改 Redis | P2 | 1 天 | 多副本部署 | 中 |
| T7 | L2 loop 流式输出 | P3 | 1 天 | 前端支持 | 低 |
| T8 | 压缩从占位改语义摘要 | 并入 T14 | — | 见 6.4 方案 E | 中 |
| T9 | `vehicle_status:getVehiclePassRecord` 未接入 | P3 | 半小时 | 业务确认口径 | 低 |
| T10 | gen_doc / knowledge / scene 纳入 loop | 暂不做 | — | — | 高 |
| T11 | **MCP 参数白名单校验**（参数漂移检测） | P1 | 半小时 | 无 | 低 |
| T12 | **上下文预算可配**（`LOOP_CONTEXT_BUDGET`）→ 暂缓，与 T14 一起做（见 6.4.0） | P1 | 半天 | 无 | 中 |
| T13 | ~~旧链路历史无上限（persistor 语义不一致）~~ | — | — | — | 已作废（legacy 与 persistor 已删除） |
| T14 | **上下文压缩优化**（4 个缺陷 + 缓存命中断裂）→ 时机结论见 6.4.0，**暂缓** | P2 | 2~3 天 | T12 + 全量切 loop + T21 表结构 | 高 |
| T15 | **全局 history 与会话记忆**（跨进程/跨副本） | P2 | 2 天 | 与 T6 合并实施 | 高 |
|  | └ 第 1 步「history 落盘」 | — | — | — | ✅ 已完成 2026-11-17（SQLite `memory/chat_store.py`）；剩 pending/追问态 + Redis |
| T16 | **会话池容量与过期回收**（含 `session_state` 真泄漏） | P3 | 半天 | 无 | 中 |
| T17 | **其余业务域接入结构化实体**（person/vehicle/告警 + 行内 `entity:` 链接） | P2 | 每域半天 | 前端 `list` 事件落地后 | 中 |
| T18 | **loop/graph 解耦（删 legacy）** | — | — | — | ✅ 已完成（graph/ 已整体删除，见第 7 节） |
| T19 | **楼层级监控画面能力**（场景侧 `scene` 只有单点位 tag） | P2 | 待评估 | 与场景/UE 侧确认 | 中 |
| T20 | **skill 化改造**（域内口径交给 skill，router 保留兜底，见 `docs/loop-agent-skill方案.md`） | P2 | P0 半天 / P1 1 天 | 无（与 T18 可并行） | 中 |
| T21 | **会话列表 + 会话标题**（按 `user_id` 列会话、给每个会话起名字，见第 11 节） | P2 | 剩会话列表接口 | ✅ 会话标题已做（`first_message` 档：`chat_sessions.title` + `chat_store.derive_title`，2026-12-14）；✅ `chat_sessions` 表已建；✅ 读消息接口（`chat_api.py`，已接 admin 鉴权 + sidecar 代理）；**缺**：`GET /chat/sessions?user_id=` 列表接口 | 中 |
| T22 | **追问态落盘（pending）**（刷新/重启后「第三个」还能对上候选，见第 12 节） | — | — | — | ✅ 已完成（`chat_sessions.pending`，2026-12-14，实施偏差见 12.5） |
| T23 | **会话列表接口**（`GET /chat/sessions?user_id=&limit=`，草案见 11.4；`title` 已落库，只缺接口） | P2 | 半天 | T21 的 title ✅ | 低 |
| T24 | **本轮改动回归验证**（清单见第 13 节）。✅ 已做（2026-12-15）：B 组 MySQL 5 项（mysql 8.0.46 容器）、C1 Java 编译、C2 白名单单测 7/7。**剩**：A 组（要起 agent）与 C3–C7（要起 sidecar + nginx） | **P0** | 剩半天 | 起服务 | 中 |
| T25 | **pending TTL 与 8KB 上限**（T22 收尾：现在恢复窗口等于行存活期 30 天，原方案 900s） | P3 | 半小时 | 无 | 低 |
| T26 | **场景追问态 / 场景指令要不要入库**（`IntentState` 不落库；`handoff` 轮次不写 `chat_messages`） | P3 | 待定 | 业务确认口径 | 中 |
| T27 | **意图模型路径三级回退**（`45c0e4e` 被回退；宿主机直跑会 `Application startup failed`） | P1 | 1 小时 | 无 | 低 |
| T28 | ~~演示话术 4 条修复~~（`你好` / `月度报修趋势` / `切换天气` / `张三现在在哪`） | — | — | — | ❌ 不做：实测这 4 条都落 **L2**，由 loop 模型兜底（2026-12-14 验过，见第 9 节） |
| T29 | **容器代理根因 / `no_proxy` 兜底**（现在靠关代理绕过；Docker 注入的 proxy 换个环境就复现） | P1 | 半小时 | 无 | 中 |
| T30 | **历史里的失败记录清理**（本机 `chat_history.db` 两条 `模型调用失败…`；新代码只防新的） | P3 | 5 分钟 | 无 | 低 |
| T31 | **统计/埋点表保留策略**（`t_conn_sample` 60 秒一行 ≈ 1440 行/天，`t_chat_event` / `t_intent_call` / `t_token_usage` 也**都不清理**，只有 `chat_messages`/`chat_sessions` 按 `CHAT_RETENTION_DAYS` 清；探活样本 2026-12-15 已改进程内存、不再入表）。用户 2026-12-15 决定**暂时先不搞** | P3 | 半小时（`cleanup(days=30)` 挂启动或每日一次） | 无 | 低（表小：`t_conn_sample` 一年约 52 万行） |

**顺序建议**：T1 → 等业务语料（T2）→ T3 → T4 → 用 T1 数据决定是否做 T5。

---

## 2. T1 分类埋点（P0，本次新增）

### 2.1 目标

把每一次问答的「问题原文 + 分类结果 + 路由决策 + 执行结果」落到 SQLite，
用于后期回答三个问题：

1. 哪些域经常被判错？（人工标注 `correct` 后统计）
2. 哪些域分数长期偏低？（说明语料需要补）
3. L1 / L2 的占比与延迟分别是多少？

**不做**：不做实时看板、不做自动纠错、不改任何现有逻辑。

### 2.2 表结构

```sql
CREATE TABLE IF NOT EXISTS loop_trace (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,          -- ISO8601 本地时间，如 2026-11-09T14:32:10
    user_id     TEXT,
    session_id  TEXT,
    query       TEXT    NOT NULL,          -- 用户原话
    intent      TEXT,                      -- 分类器判定的域（可能是错的）
    score       REAL,                      -- 余弦相似度
    route_level TEXT,                      -- L0 / L1 / L2
    domain      TEXT,                      -- 实际执行的域
    tool        TEXT,                      -- 实际调用的 loop 工具
    missing     TEXT,                      -- JSON 数组，追问时非空
    rollout     TEXT,                      -- 灰度原因：mode=loop / whitelist / bucket=7<10
    escalated   INTEGER DEFAULT 0,         -- L1 升级到 L2
    stop_reason TEXT,                      -- answered / asked / handoff / aborted / error / max_steps
    latency_ms  INTEGER,                   -- 从收到 query 到发出 done
    answer_len  INTEGER,                   -- 回答字符数，用于发现空回答
    correct     INTEGER DEFAULT NULL       -- 人工标注：1 对 / 0 错 / NULL 未标注
);

CREATE INDEX IF NOT EXISTS idx_loop_trace_ts     ON loop_trace(ts);
CREATE INDEX IF NOT EXISTS idx_loop_trace_intent ON loop_trace(intent, score);
CREATE INDEX IF NOT EXISTS idx_loop_trace_level  ON loop_trace(route_level);
```

**为什么把 `intent` 和 `domain` 分开**：`intent` 是分类器说的，`domain` 是实际执行的
（L2 时两者可能不同）。只有分开存，才能算出"分类器错判率"。

### 2.3 写入点

放在 `agent/loop/ws_bridge.py` 的 `handle_chat()` 末尾——那里信息最全：
`RolloutDecision`、`PipelineResult`、user/session 都有。

```python
# 伪代码
started = time.perf_counter()
result = await pipeline.handle(...)
await trace.record(
    user_id=user_id, session_id=session_id, query=query,
    intent=plan.intent if plan else None,     # 需要 PipelineResult 透出
    score=plan.confidence if plan else None,
    route_level=result.level, domain=..., tool=...,
    missing=..., rollout=decision.reason,
    escalated=result.escalated, stop_reason=result.stop_reason,
    latency_ms=int((time.perf_counter() - started) * 1000),
    answer_len=len(result.text),
)
```

**需要小改一处**：`PipelineResult` 目前不带 `intent` / `score`，要在 `ChatPipeline.handle`
里把 `plan.intent`（或 `plan.domain` + `plan.confidence`）塞进结果对象。改动约 5 行。

### 2.4 写入方式（关键：不能拖慢主流程）

三个约束：

1. **异步、不 await**：主流程发完 `done` 再落库，或直接丢后台队列；
2. **失败只记 warning**：埋点写失败绝不能影响回答；
3. **批量提交**：每 20 条或每 1 秒 `commit()` 一次，避免每条一次 fsync。

推荐实现（约 60 行）：

```python
# agent/loop/trace.py
import queue, sqlite3, threading, time

class TraceStore:
    def __init__(self, path="data/loop_trace.db"):
        self._q: queue.Queue = queue.Queue(maxsize=1000)
        self._thread = threading.Thread(target=self._worker, args=(path,), daemon=True)
        self._thread.start()

    def record(self, **row) -> None:
        try:
            self._q.put_nowait(row)          # 满了直接丢，不阻塞
        except queue.Full:
            pass

    def _worker(self, path):
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")   # 并发读不阻塞写
        while True:
            rows = [self._q.get()]
            # 攒一批
            while len(rows) < 20:
                try: rows.append(self._q.get_nowait())
                except queue.Empty: break
            try:
                conn.executemany("INSERT INTO loop_trace (...) VALUES (...)", rows)
                conn.commit()
            except Exception:
                logging.warning("[trace] 写入失败", exc_info=True)
```

**不要**用同步 `conn.execute()` 直接写在请求协程里——会让每条请求多 1–5ms，
高 QPS 下更明显。

### 2.5 目录与配置

```
data/loop_trace.db          # 默认路径（需加入 .gitignore）
LOOP_TRACE_ENABLED=1        # 开关，默认关闭
LOOP_TRACE_PATH=...         # 可选覆盖
```

### 2.6 常用查询

```sql
-- ① 各域 L1/L2 占比（决定要不要调阈值）
SELECT domain, route_level, COUNT(*) AS n
FROM loop_trace GROUP BY 1,2 ORDER BY n DESC;

-- ② 分数长期偏低的域（说明语料不够）
SELECT intent, ROUND(AVG(score),3) AS avg_score, COUNT(*) AS n
FROM loop_trace
WHERE ts > datetime('now','-7 days')
GROUP BY 1 HAVING AVG(score) < 0.75 ORDER BY avg_score;

-- ③ 人工标注后的错判率
SELECT intent,
       SUM(correct = 0) * 1.0 / COUNT(*) AS error_rate,
       COUNT(*) AS labeled
FROM loop_trace WHERE correct IS NOT NULL GROUP BY 1 ORDER BY error_rate DESC;

-- ④ 升级与失败
SELECT stop_reason, escalated, COUNT(*) FROM loop_trace GROUP BY 1,2;

-- ⑤ 延迟分位（需要按天）
SELECT date(ts) AS d,
       ROUND(AVG(latency_ms)) AS avg_ms,
       MAX(latency_ms) AS max_ms
FROM loop_trace GROUP BY 1 ORDER BY 1 DESC;

-- ⑥ 抽样人工标注
SELECT id, query, intent, score, route_level, stop_reason
FROM loop_trace WHERE correct IS NULL ORDER BY RANDOM() LIMIT 50;
```

### 2.7 容量与清理

- 单条约 500 字节，10 万条 ≈ 50MB
- 保留 30 天：`DELETE FROM loop_trace WHERE ts < datetime('now','-30 days')`
- 建议每周清理一次（启动时或定时任务）

### 2.8 验收

| 项 | 标准 |
|---|---|
| 对主流程延迟影响 | P50 增加 < 5ms |
| 写入失败不影响回答 | 拔掉 db 文件权限后，问答仍正常 |
| 数据完整 | 10 条问答后表里有 10 行，字段无空 |
| 能回答"哪些域判错" | 手工标注 20 条后，SQL ③ 能出结果 |

---

## 3. T2 分类器语料补充（等业务提示词）

### 3.1 现状

实测 13 条典型问法：

- 11 条判对，2 条判错：`security→fire`(0.745)、`device_status→overview`(0.764)
- 4 条分数偏低但判对：information 0.702、energy 0.723、meeting 0.732、security 0.745

项目文档里 `security↔fire`、`overview 吸铁石` 已经是 xfail，说明问题早被识别。

### 3.2 需要业务提供什么

**不要**让业务同学写"示例问法清单"，那容易写成书面语。更有效的方式：

1. 从真实日志/客服记录里抽 20–30 条**原始问法**（口语、省略、带错别字都行）
2. 每条标一个"应该由哪个域回答"
3. 直接追加到 `agent/intent/classifier.py` 对应的 `*_EXAMPLES`

### 3.3 补充优先级

| 域 | 建议补充条数 | 重点锚定词 |
|---|---|---|
| security_status | 5 | 安防、巡查、安防告警、安防指数 |
| emergency_fire | 5 | 消防、火警、灭火、消防资产 |
| device_status | 5 | 健康度、在线率、维保、维修 |
| compositive_overview | 3 | 园区概况、楼栋数、园区面积 |
| information_status | 3 | 信息发布、广播、节目 |
| energy_status | 3 | 能耗、用电、用水 |
| meeting_status | 3 | 会议、会议室、预约 |

### 3.4 验证

补完跑一遍固定测试集（13 条 + 业务新增的 20–30 条），看：

- 判对率（目标 ≥ 95%）
- 最低分（目标 ≥ 0.72）
- 阈值降到 0.70 后 L1 覆盖率（目标 11/13+）

---

## 4. T3 路由侧数据词否决

语料没覆盖到时的兜底，放在 `agent/loop/router.py` 的 `route()` 里，分类之后：

```python
# 命中"数据词"但分类到易混域 → 不信任，转 L2
VETO = (
    (("安防", "巡查"), "emergency_fire"),
    (("健康度", "在线率", "维保"), "compositive_overview"),
)
for words, bad_domain in VETO:
    if domain == bad_domain and any(w in query for w in words):
        return None
```

**注意**：这里选择"转 L2"而不是"强行改成正确域"——硬改的误伤代价比多一次 LLM 大。

---

## 5. T5 单中心改多中心（可选）

当前每个域一个均值中心，`security_status` 的 11 个子类型平均后会被稀释，
导致和 `fire` 更近。

改进：保留每个**子类型**一个中心（约 69 个），分类时取 top-1 子类型，再映射回域。

- 成本：embedding 一次，余弦从 13 次变 69 次（可忽略）
- 收益：子类型边界清晰，且顺带解决 security 的 `classify_security_sub_type`
- 风险：分数分布会整体上移，阈值需要重新校准

**前置条件**：先用 T1 的埋点数据确认"错判确实集中在多子类型的域"。

---

## 6. 其他待办

| 编号 | 内容 | 说明 |
|---|---|---|
| T6 | 会话改 Redis | 现在 `ws_bridge._sessions` 是进程内存，多副本/重启会丢 pending |
| T7 | ~~L2 流式~~ | ✅ 已完成（`a52aab3`）：LoopAgent 全程 `stream=True`，过程稿单独气泡 |
| T8 | 压缩升级 | **已并入 T14**（见 6.4 方案 E）：现在是"占位式"（保留开头 300 字），不是语义摘要 |
| T9 | vehicle 通行记录 | 后端有 `getVehiclePassRecord`，Python 侧没映射 |
| T11 | MCP 参数白名单 | `McpToolbox.call` 原样透传，参数名漂移不会早失败（见 6.1） |
| T12 | 上下文预算可配 | `context_budget` 写死 60000 **字符**，且 `ws_bridge` 没传，线上无法调；接本地模型会超窗（见 6.2） |
| T13 | 旧链路历史无上限 | JSON persistor 覆盖写（只记 1 轮），MySQL/SQLite 追加写且 load **无 LIMIT**（无限增长），见 6.3 |
| T14 | 上下文压缩优化 | spill 死提示 + 不清理 + Composer 无预算三个 bug，外加 token 计量 / 结构感知截断等方案；**压缩就地改写最早的消息会打断 prompt cache**（见 6.4 ④）；**等全量切 loop 再做** |
| T15 | 全局 history 与会话记忆 | 三套记忆互不相通，`session_state` 和 `ws_bridge._sessions` 都是进程内存；抽 `SessionStore` + 落 Redis（与 T6 合并），见 6.5 |
| T16 | 会话池容量与回收 | `session_state.states` 只在访问时清自己，过期后不访问就**永不释放**；两处都无容量上限，`_sessions` 每次 get 全量扫，见 6.6。启动日志已有 `[session] states=N loop_sessions=N`（60s 一次），可先用它判断是否真增长 |
| T31 | 埋点表保留/清理 | `t_conn_sample`（`utils/connection_manager.py` 后台任务 60 秒一行）、`t_chat_event`、`t_intent_call`、`t_token_usage` 都只增不删，没有任何 prune；`memory/connection_store.py` 也**没有** `cleanup()`。参考做法：给每张表加 `cleanup(days=30)`，在 `app.py` 启动时或每日跑一次（`t_topology_probe` 已删，不涉及）。**2026-12-15 用户决定暂缓** |


### 6.1 T11 细节：MCP 参数白名单校验

**问题**：`McpToolbox.call()` 把参数原样 `session.call_tool(tool_name, payload)` 下发，
不做任何校验。本地写的参数名一旦和 Java 侧 `@McpToolParam` 漂移，**启动期不报错、
调用时也可能不报错**：Java 会忽略不认识的参数、退回默认口径，返回一个看起来合理
但范围错了的结果。用户和日志都发现不了。

两个来源的参数都有这个风险：

- 13 个显式域：`args_builder` 里写的键名（如 `syncSource`、`spaceId`）
- 21 个 discover 工具：模型自己填的参数名（MCP `inputSchema` 原样暴露，模型可能写错）

**旧链路有这层保护**：`graph/device_query_langgraph.py:199` 的 `_build_tool_args`
会读 langchain 从 `inputSchema` 转出的 `tool.args`，把 Java 不认识的参数丢掉并打
INFO 日志。新链路没继承——这是重构时漏掉的一层。

**做法**（约 30 行，改 `agent/loop/runtime.py`）：

1. 首次调用某 `(server, tool)` 时 `list_tools()` 拉一次 `inputSchema.properties`，缓存
2. `call()` 里按缓存过滤参数，dropped 的记 WARNING
3. 缓存失败（MCP 不可达）时放行，不要因为这个把正常调用拦掉

**分两步上线，别一步到位**：

1. **先只打日志、不拦截**，观察一周。要确认没有误杀——Java 侧如果用了
   `@JsonProperty` 别名，`properties` 里的名字可能和实际接收的参数名不同，
   直接拦截会打掉本该传的字段
2. 确认日志长期为空（即从没漂移过）之后，再改成真拦截，并顺手把旧链路的
   `_build_tool_args` 简化掉，两条链路共用这一层

**验收**：正常运行时日志里**不应出现** `[mcp] xxx 不接受参数 [...]`。
一旦出现就是真的漂移了，去对 Java 侧的参数名。

**为什么排 P1 而不是 P0**：它不阻塞功能，但会掩盖问题——参数错了照样返回 200 和一堆数字。
等 T1 埋点上线、能看到"用户说答得不对"的反馈后，这条的价值会更明显。
### 6.2 T12 细节：上下文预算可配 + 按 token 计

**现状**——`agent/loop/` 已经有三层防护，不要重复造：

1. **单条工具结果封顶**：`govern.py` 2000 行 / 50KB，超出截断并落盘（`_spill`），
   提示里带路径。所有域工具都过这一层（`_generic.py:108`、`device_query.py:311/350/365`）
2. **跨步总量压缩**：`agent.py:236` 每轮调模型前跑 `compress_tool_messages`，
   tool 消息总字符超预算时，从最早的长结果（>2000 字符）开始换成"前 300 字符 + 占位"
3. **跨轮历史裁剪**：`pipeline.py` 的 `Session.max_history=12`（24 条消息），
   且 `add_turn` 只存 user/assistant 纯文本——**工具结果不进 history**，
   所以上一轮查到的清单不会带到下一轮

**问题**：`LoopAgent(context_budget=60_000)` 是**字符数**，而且
`ws_bridge.build_pipeline` 构造时**没传这个参数**，线上没有任何入口能调。
60k 中文字符约 3~4 万 token，本地 8k / 32k 窗口的模型在压缩阈值触发**之前**
就已经超窗，表现为"回答开始丢前文"或直接报 context length 超限。

**和 T8 的区别**：T8 管"压缩方式"（占位 → 语义摘要），本项管"预算多大"和
"用什么单位计量"。两件事独立，可以先做 T12。

**做法**：

1. `LoopAgent.__init__` 的 `context_budget` 改读 `LOOP_CONTEXT_BUDGET` 环境变量，
   缺省仍 60_000——默认行为不变，不影响线上
2. `ws_bridge.build_pipeline` 显式把该值传进 `LoopAgent`
3. （第二步再做）按 token 而不是字符计量。字符数在中文/代码场景偏差太大，
   同一份内容不同 tokenizer 能差一倍

**接本地模型时必须一起确认**：Ollama 默认 `num_ctx=2048`，代码侧压得再准也没用，
模型侧会直接截断。要在 Modelfile 里设 `PARAMETER num_ctx 8192`，或请求时显式传。

### 6.3 T13 细节：旧链路历史无限累加（两套 persistor 语义相反）

**问题**：`memory/store.py:101` 的 `graph_get_history_messages` 把持久化里的**所有**
消息无条件转成 `HumanMessage` / `AIMessage`，没有任何切片；`reactive_pipeline.py:541`
又把它整体拼进 `init_state['messages']`。会话越长越容易超窗，而且是**单调增长**——
同一个 session 聊 50 轮，第 51 轮就要把前 50 轮全部塞进上下文。

**两套 persistor 语义完全相反**：

| 实现 | 写入方式 | 读取方式 | 实际能记住 |
|---|---|---|---|
| `memory_persistor_json.py:24` | `all_data[user_id][session_id] = {...}` **覆盖** | 只有上次写的那份 | **仅上一轮** |
| `memory_persistor_mysql.py:115` / sqlite | `INSERT INTO aiagent_chat_content` **追加** | `SQL_QUERY_CHAT_SESSION_CONTENT`，**无 LIMIT** | **无限增长** |

同一份代码换个存储后端，记忆长度完全相反，这个差异目前没有任何文档记录。

**对照 loop**：新链路 `Session.max_history=12` 有明确上限，且工具结果不进 history。

**做法**（排 P1 而不是 P0：旧链路迟早下线，但它现在仍承载流量）：

1. `graph_get_history_messages` 加 `limit` 参数，默认只取最近 N 条（对齐 loop 的 12 轮）
2. 两套 persistor 统一语义：都按"追加 + 读取时截断"，JSON 那套改成 list 追加
3. `SQL_QUERY_CHAT_SESSION_CONTENT` 直接加 `ORDER BY ... DESC LIMIT`，
   别把整张表读进内存再切片

### 6.4 T14 细节：上下文压缩优化

> **结论先行（2026-11-17 定，暂缓实施）**：时机 = **每轮组装 messages 前**，写入时不做。
> 现在既没到窗口上限，也没人抱怨"忘了前面"，先只记录决策，等 T21（会话列表）定下表结构再一起做。

#### 0. 什么时候压（结论）

| 时机 | 做法 | 为什么 |
|---|---|---|
| **写入时**（`Session.add_turn` / `persist_messages`） | **只存原文，不压** | 库里是事实：要回看、审计、重放，还要当标题/摘要的原料。压了用户回看会看到占位符 |
| **组装时**（每轮发模型前，L1 Composer / L2 LoopAgent 共用的唯一入口） | **按需分级压缩**（下面四档） | 唯一能同时控制"模型看到多少"和"不改动事实"的位置 |
| **后台**（会话很长时） | 可选：rollup 摘要存库，重启后用它代替原文 | 不能放请求路径上，否则首字延迟必崩 |

四档分级（超预算才往下走，惰性、纯本地计算）：

1. **按条数截断**（已有：`Session.max_history`，现跟随 `CHAT_HISTORY_MESSAGES`）；
2. **长工具结果裁剪**（已有 `validate.compress_tool_messages`，但要**从 L2 移到统一入口**，
   L1 Composer 现在是裸的，见下面缺陷 ③）；
3. **中间轮折叠**：保留最近 K 轮（建议 K=4）+ 当前任务相关的那一轮（`Session.pending` 的候选
   来源），更早的折成一行 `[历史摘要] 用户问过"5楼监控"；答过"14 台"`；
4. **还超就丢最旧的折叠块**。

三条硬约束：

- **只压"发给模型的副本"**，`Session.history` 和库里的数据保持完整；
- **本轮绝不压**：本轮问题 + 本轮工具结果 + 候选清单要完整，否则 `govern` 和追问会翻车；
- **最近 K 轮不压**：「第三个」「刚才那台」这类指代全靠最近轮次。

触发信号（出现再做，不要提前）：

| 能力 | 什么时候才值得做 |
|---|---|
| 字符 → token 精算 | 换 8k 窗口模型、或预算必须精确卡住时（现在 60k 字符≈20k token 够用） |
| 后台 rollup 摘要 | 真实会话普遍超过 ~15 轮，或用户开始反馈"忘了前面说的" |
| 摘要入库表 | 与 **T21 的 `chat_sessions`** 合并设计，避免同一张表改两次 |

> **前置条件**：等全部流量切到 loop（`AGENT_MODE=loop`）之后再动。
> 现在两条链路并行，压缩策略一改，对比和回滚都会变复杂。

#### 先修四个现存缺陷（是 bug，不是优化）

**① "已落盘"是死信息**

`govern.py:79` 会告诉模型"完整内容已落盘：/tmp/xxx.txt"，但 loop 的 35 个工具
全是 MCP 业务接口，**没有任何读文件的能力**（全仓 grep 无 `read_file`）。
这句话模型用不上，白占 token，还可能诱发它编造"我看过完整文件"。
→ 改成不承诺可读，或直接去掉路径。

**② spill 文件从不清理**

`govern._spill()` 写完就没人管。设备台账那条 1.3MB 的查询每跑一次落一份，
长期运行 `/tmp/agentic-loop-spill` 只涨不降。
→ 启动时清一次 + 按数量或 TTL 轮转（保留最近 N 个）。

**③ Composer 完全没有预算**

`composer.py:68` 把 `tool_text` 原样拼进 prompt，没有任何长度校验。
L1 直连链路里 `tool_text` 只过 `govern`（≤50KB），再加最多 24 条 history，
整个 prompt 没有上限。`LoopAgent` 至少还有 `context_budget`，Composer 是裸的。
→ 给 Composer 也接预算，超了先截 `tool_text`。

**④ 压缩方向本身是反的（缓存命中断裂）**

`compress_tool_messages` 是**就地改写**历史消息，而且**从最早的一条开始压**。
模型侧的 prompt cache 是前缀匹配：改动点越靠前，失效的后缀越长 —— 这是最坏的方向。
它还在 `while` 里**每步都跑**（`agent.py:236`），所以断点不是断一次，
而是每步往前挪一次。

好的一面：`messages[0]` 恒为 system、history 只追加、工具 schema 和 system prompt
在进程内只构造一次（`agent.py:79`）——这个前缀本来是稳定可缓存的，压缩是唯一的破坏源。

**先加观测再优化**：DeepSeek 在 `usage.prompt_cache_hit_tokens`、OpenAI 在
`usage.prompt_tokens_details.cached_tokens` 报命中量，现在两个都没读。
没有这个数字，"优化有没有用"只能靠猜。

**和记忆（T15）的关系**：history 怎么追加/截断，和压缩怎么改写，动的是**同一段前缀**。
`pipeline.py:42` 超限时从头部砍一条就立刻发请求，等于每次把前缀平移一格，
应改成按整块对齐砍（比如一次砍 6 条）。这两件事要一起设计，不要分两次改。

#### 再按性价比做优化

| # | 方案 | 成本 | 收益 | 备注 |
|---|---|---|---|---|
| A | 计量从**字符**改 **token** | 半天 | 接本地模型后从"必然超窗"变可控 | 预算 = 模型窗口 × 0.6；tiktoken 近似或 Ollama `/api/tokenize` |
| B | 截断从**固定 300 字符**改**结构感知** | 0.5~1 天 | 同等预算下信息保留度明显提升 | 收益最大：保留 total + 骨架，而不是前 300 字 |
| C | 淘汰策略：同名工具覆盖 + 最近 N 条不压 | 2 小时 | 边际优化 | 现在单条 ≤2000 字符会被 `continue` 跳过，需要兜底 |
| D | 工具返回层瘦身：默认聚合、细节二次调 | 每域半天 | 治本 | `device_query` 已部分这么做，其余 12 个域仍原样转发 MCP 响应 |
| E | 语义摘要（即 T8） | 半天 | 比 B 更省 | 多一次 LLM 调用；本地模型上建议只对 >20KB 的结果用 |
| F | 跨轮摘要代替直接丢弃 | 半天 | 长会话不丢早期上下文 | 现在 `max_history=12` 超了直接丢，第 1 轮说的"我在 5 楼"永久丢失 |
| G | **压缩单调化 + 缓存命中观测** | 半天 | 直接决定长会话的成本和首字延迟 | 一旦压过就保持压过的形态，别每步重判；见上 ④。优先级应排在 A/B 之前 |

**B 的具体想法**——按返回形态分支，而不是一刀切取前 300 字符：

```python
# JSON 数组   → "[共 268 条，以下为前 8 条与后 2 条]" + 首尾样本
# 表格文本    → device_query._format_rows 的表头 + 前 5 行 + "...省略 N 行..." + 后 2 行
# 统计类      → {count, name} 这种本来就不大，原样保留，不压
```

**推荐顺序**：先修 ①②③（2 小时，纯 bug）→ ④ 缓存观测 + G 单调化（半天，先能看见再谈优化）
→ A+B（1~2 天，核心收益）→ C → D → E/F。

**和 T8 的关系**：T8 就是这里的 E 方案。重新排序后它的定位变了——语义摘要不是
第一选择，结构感知截断（B）性价比更高，只有结果特别长时才轮到摘要。

### 6.5 T15 细节：全局 history 与记忆

**问题**：现在有三套"记忆"，互不相通，而且两套是进程内存。

| 记忆 | 位置 | key | 默认存活 | 持久化 |
|---|---|---|---|---|
| 场景/业务追问态 | `memory/session_state.py` | `user_id:session_id` | 1800s | ❌ 进程内存 |
| loop 会话 | `agent/loop/ws_bridge.py` | `user_id:session_id` | 1800s | ❌ 进程内存 |
| 旧链路历史 | `memory/memory_persistor_*` | `user_id:session_id` | 长期 | ✅ 只有这套落盘 |

后果：

1. **重启即失忆**：服务重启后"第三个""这个"全部失效；
2. **多副本不共享**：请求打到不同实例，追问态就断；
3. **两条链路各记各的**：loop 的 `Session.history` 只存 user/assistant 纯文本，
   工具结果（候选清单）从不入 history，模型看不到上一轮列了什么；
4. **无法跨天**：用户上午问过的设备，下午还得重新说。

**做法**（按依赖顺序）：

1. **抽会话存储接口**：现在 `ws_bridge._sessions` 和 `session_state.states`
   各写一套 dict + TTL + 过期清理，先统一成一个 `SessionStore` 抽象
   （get / set / touch / expire），进程内实现作为默认
2. **落 Redis**：key 形如 `chat:{user_id}:{session_id}`，TTL 用 `SESSION_TTL_SECONDS`。
   这一步和 **T6 是同一件事**，做完 T6 就等于完成 T15 的 80%
3. **两条链路共享同一份会话**：loop 的 `Session`（history + pending）和
   场景的 `IntentState`（追问态 + 候选）都挂在同一个 key 下，
   按 `module` 分区，切换链路时不会互相覆盖
4. （可选）**工具结果入 history 摘要**：把「上一轮列了哪些候选」压成一两行进 history，
   让模型也有上下文，而不只依赖我们自己的 slots
5. （长期）**接 memory_persistor**：让"上次说到哪台设备"跨天可用，
   这时才需要考虑隐私与清理策略

**验收**：

- 重启服务后，用户 10 分钟内说「第三个」仍然能取到候选；
- 两个 Python 实例轮询接收请求，追问态不断；
- `SESSION_TTL_SECONDS=60` 时，61 秒后状态自动失效（已验证读取生效，
  需补一个真实过期的用例）。

**优先级**：P2。现在单实例 + 演示环境能跑，但一旦上多副本就必须做。
和 T6 合并实施最省事。

### 6.6 T16 细节：会话池容量与过期回收

**问题**：两处会话存储都没有容量上限，过期回收还各有一个缺陷。

| 存储 | 过期回收 | 容量上限 |
|---|---|---|
| `ws_bridge._sessions` | `get_session()` 每次**全量扫** `_touched`，能清掉 | ❌ |
| `session_state.states` | **只在访问某个 key 时判断该 key**，没人再访问就**永不回收** | ❌ |

第二条是**真泄漏**，不是理论风险：

```python
# memory/session_state.py  get()
state = self.states.get(key)
if state and (time.time() - state.last_update_time) > self.timeout:
    self.clear(user_id, session_id)   # 只清"这次请求的那个 key"
    return None
```

`clear()` 的调用点（`app.py` 4 处、`person_status_pipeline.py` 1 处）都是
业务流程主动清（任务完成/放弃/跑题）。**过期之后没人再访问的 `IntentState`
会一直留在字典里**，TTL 对它形同虚设。

**为什么现在才显出来**：`SESSION_TTL_SECONDS` 从 300s 上调到 1800s，
同一时刻驻留的会话数是原来的约 6 倍。

**做法**：

1. `session_state` 补一个全局 `sweep()`：遍历 `states`，删掉 `last_update_time` 超时的；
   在 startup 里起一个 asyncio 后台任务每 60s 跑一次
2. 两处都加容量上限 + LRU：`OrderedDict`，超过 N（比如 2000）淘汰最旧的；
   N 走环境变量
3. `get_session()` 的全量扫描改成"每 N 次调用扫一次"，避免高并发下每次请求
   都遍历整个会话池（会话越多越慢，是 O(n)）
4. 上 Redis 后（T15）由 `maxmemory-policy allkeys-lru` 兜底，这条自动缓解

**验收**：

- 造 5000 个 session，进程 RSS 不再单调上涨；
- `SESSION_TTL_SECONDS=5` 时，10 秒后 `len(session_state.states)` 回落到接近 0
  （当前版本不访问就不会掉）。

**现状**：启动时挂了一个 60 秒的后台任务打 `[session] states=%d loop_sessions=%d`
（`app.py` 的 `_watch_session_pool`）。第 1 条修完前后的曲线可以直接用它对比，
不用先造压测。

**优先级**：P3。单实例演示规模影响很小，但第 1 条是**真 bug**，
可以顺手先修；2、3 建议和 T15 的 `SessionStore` 抽象一起做，不要分三次改。

### 6.7 T17 细节：其余业务域接入结构化实体

`list` 事件（见改造文档第 21 节）已经在 `device_query__list` 上跑通：工具产
`ToolOutcome.entities`，`ws_bridge` 翻成前端事件，全程不走模型。剩下的活是复制这个模式：

1. **人员列表**：`person_status` 查到人之后填 `kind="person"`；
2. **车辆列表**：`vehicle_status` 填 `kind="vehicle"`；
3. **告警/工单**：`security_status` / `emergency_*` 这类返回多条记录的同样可以给实体；
4. **动态发现的 21 个工具**：返回 MCP 原始 JSON，没有实体语义，**不填**——
   要接得先给每个工具配字段映射，收益不明确，先不做。

顺手要做的两件事：

- 前端 `kind → 组件` 映射表落地后，逐步停用 `AiChatDialog` 里那套文本推断；
- **行内 `entity:` 链接**（`Entity.to_link()` 已实现）：模型自由回答里提到单台设备/单个人时用
  `[张三](entity:person/zhangsan)`。这要改 system prompt 并验证模型不会编 id，
  建议等 `list` 事件在线上稳定后再开。


---

## 7. T18 loop / graph 解耦（删 legacy 的前置）—— ✅ 已完成

**结论：`feature/loop-only` 分支上 legacy 已经整体删除，"解耦"这个任务结束了。**

实际做法与当初方案不同，记录一下：

1. 没有引入 `agent/channels/` 通道注册表——legacy 的 13 张图、Handler、`InfoDoubleCheckPipeline`、
   报告生成、语音端点直接整块删掉，`app.py` 的 `/chat` 从 3067 行降到约 920 行；
2. 场景通道（`graph/scene_control_langgraph.py`）迁到 `agent/scene_control.py`，同时去掉了 LangGraph
   （链是线性的，顺序调用 + 手写状态归并就够）；
3. `agent/loop` 与 `app.py` 都不再 import `graph` / `langchain*` / `langgraph`，这条由
   `tests/test_module_boundaries.py` 守着（`app.py` 的旧框架 import 基线已经是空集）；
4. 顺手删掉随之失效的东西：`tools/`、`dynamic_tools/`、`skills/`、`db/`、`utils/`、
   `memory/store.py` 与 4 个 persistor、`mcp_client/mcp_loader.py`（改用 `mcp_config.load_servers`）。

### 7.1 仍然适用的历史结论

| 文档 | 作用 |
|---|---|
| `docs/问题排查记录.md` 案例 14 | 只发 `answer` 不发 `done` 会让前端永久转圈 —— 每个通道都必须负责补 `done` |
| `docs/架构文档.md` 第 2 / 4 节 | 现状分流顺序（kb → loop → 场景 → 一句话兜底）与各通道的收尾约定 |

**硬约束**：`agent/loop/**` 不许 import `graph` / `langchain*` / `langgraph`，
`graph/**` 不许 import `agent.loop` —— 由 P0 的测试守着，新增即失败。

---
## 8. T20 skill 化改造（域内口径交给 skill，router 保留兜底）

### 8.1 要解决的问题

有三个反复出现的缺口，本质是同一个：**有明确业务口径，但没有确定性入口**。

| 现象 | 实测证据 |
|---|---|
| 同一问法结果飘 | 「每个楼层有多少设备呢」置信度 **0.735** → L2；「各楼层设备数量」**0.757** → L1 `device_query__list`，差 0.003 就换链路 |
| 楼层数据不可信 | `countByFloor` 每层 1~5 台（合计 14），台账同楼层 122/60/47…；`countBySpace` 只回 spaceId 无楼层名 |
| L2 选错工具 | `devicequery` 21 个动态工具 + 13 域工具全暴露给模型，模型只能靠描述猜 |
| 图表 JSON 被贴给用户 | `getEquipClass` 的 `[{itemStyle,name,value}]` 原样出现在回答里 |

### 8.2 核心判断

**不是用 skill 取代 router。** 和 skill 真正重叠的只有 router 里「选具体子类型工具」那一段；
「判 L1/L2」「追问态合并」「场景/跨域分流」这三件事 skill 替代不了。

一句话：**skill 管"怎么查"，router 管"能不能查、要不要问人"**。

### 8.3 必读文档

| 文档 | 作用 |
|---|---|
| `docs/loop-agent-skill方案.md` | **主文档**：三种 skill 形态、`skill.yaml` 声明格式、四个接入点、优先级规则、输出契约、P0–P3 分步、待拍板问题 |
| `docs/架构文档.md` 第 5 节 | skill 直出时必须复用的输出契约来源（`_summary` 前缀、`empty_hint`、`domains` 钩子、`entities` 清单） |

### 8.4 进度

| 步骤 | 内容 | 状态 |
|---|---|---|
| P0 | `skills.py` + `SkillRegistry` + `router.route()` 加 `match_skill`（默认关闭 `LOOP_SKILLS_ENABLED=false`） | 未开始 |
| P1 | 第一个 skill：楼层分布（台账口径本地聚合，直出） | 未开始 |
| P2 | `ToolRegistry.filter()`，constrained skill 收紧 L2 工具面 | 未开始 |
| P3 | `_generic.QueryDomain` 声明式字段合并进 skill 声明（可选） | 未开始 |

**验收硬指标**：P1 完成后，「每个楼层有多少设备呢」「各楼层设备数量」「查询楼层设备类型」
三句必须走到**同一个工具、同一份输出**，日志里能看到同一条 `[skill] 命中 floor_distribution`。

**P0 开关关闭时，全量测试必须与基线完全一致（10 failed / 811 passed）。**

---


## 9. 明确不做的

| 事项 | 原因 |
|---|---|
| 把 gen_doc 纳入 loop | 强顺序、固定模板、非交互，顺序调用更合适（当前分支已整体移除，以后再加） |
| 把 scene 纳入 loop | 破坏性动作，需要显式确认，走专用通道（`agent/scene_control.py`） |
| 把 knowledge（RAG）纳入 loop | 自带检索-生成流程，先只留检索口（`KnowledgeMcpClient`），问答编排以后再加 |
| 换更大的 embedding 模型 | 当前瓶颈是语料覆盖，不是模型容量 |
| 保留旧图 | ✅ 已在 `feature/loop-only` 分支整体删除，见 T18 |
| 为演示话术补意图语料（`你好` / `月度报修趋势` / `切换天气` / `张三现在在哪`） | 这 4 条都命中不到 L1（other 0.518~0.617、scene 0.594，都在阈值下），会落到 L2 loop 由模型回答；给它们硬编码分支或堆语料，不如让模型兜底稳。2026-12-14 用 `Router().route()` 复验：4 条全部 `plan is None`（→ L2），对照 `园区有多少人` 仍走 L1（`person_status__query`，conf 0.778）。原先记的 T28 据此作废 |

---

## 10. 文档约定

- 现状架构写在 `docs/架构文档.md`（唯一入口，进度与结论都往这里落）
- 本文档只记录**未实施**的后续项；每完成一项，在这里标 ✅ 并同步到架构文档
- 与 loop 无关的项目级事项（打包/交付）不写在这里

---

## 11. T21 会话列表与会话标题（标题 ✅ / 列表接口未做，见 T23）

### 11.1 为什么需要

现在对话历史按 `(user_id, session_id)` 落盘（`memory/chat_store.py`），但**只能"续上当前会话"**：
前端不提供别的 session_id 就回不到历史会话。要做常规对话产品，必须有两个能力：

1. **会话列表**：某个用户在某段时间内有哪些会话（按最近活动排序）；
2. **会话标题**：每个会话有个能读的名字（"查 5 楼监控设备"），否则列表里全是 uuid。

### 11.2 数据层要动的地方

**已完成（2026-11-17）**：消息读取 —— `memory/chat_store.load_messages()` / `count_messages()`
和 `chat_api.py` 的 `GET /chat/sessions/{user}/{session}/messages`（默认不挂载，
`CHAT_READ_API=1` 才注册；带 `before_id` 游标翻页、`has_more`、正序返回）。
所以"点进历史会话把气泡画出来"这块后端已经齐了，缺的是会话列表与标题。

现在有两张表：`chat_messages` + `chat_sessions`。`chat_sessions` 是 2026-12-14 做 T22
（追问态落盘）时建的，已有主键 `(user_id, session_id)` 与 `pending` / `title` /
`created_at` / `updated_at`（见 `db/models.py:ChatSession`、架构文档 §9.1.1）。
`title` 已于 2026-12-14 加上并生效（`first_message` 档，见 11.3），
`updated_at` 也已改成"最后一条消息时间"（`append_messages()` 刷新，`save_pending()` 不动它）。

缺的是**会话列表接口**用的列与索引：

```sql
-- 已有：user_id / session_id / pending / created_at / updated_at（主键 user_id+session_id）
-- 已有：user_id / session_id / pending / title / created_at / updated_at（主键 user_id+session_id）
ALTER TABLE chat_sessions ADD COLUMN title_source TEXT    NOT NULL DEFAULT '';   -- first_message / llm / manual（可选）
ALTER TABLE chat_sessions ADD COLUMN msg_count    INTEGER NOT NULL DEFAULT 0;    -- 列表显示"12 轮"用；几十个会话也可以实时 count
CREATE INDEX IF NOT EXISTS idx_sessions_user
    ON chat_sessions (user_id, updated_at DESC);
```

（落到 `db/models.py` 时用 SQLAlchemy 声明，别手写 DDL；MySQL 侧 `title` / `title_source`
用 `String(n)`，`TEXT` 不能带默认值。老库补列见 `db/database.py:_ensure_chat_columns`。）

写入点：`append_messages()` 里同事务建/更新会话行（`_touch_session`：标题只在为空时补、
`updated_at` 刷新）；`save_pending()` 只改 `pending` 列。

### 11.3 标题怎么来（三档，先做第 1 档）

| 策略 | 做法 | 成本 | 取舍 |
|---|---|---|---|
| ① 首条消息截断 ✅ **已实施（2026-12-14）** | 取该会话第一条 user 消息，去掉口语前缀后截 20 字 | 0 | 够用、可预期、可测；问句截断也看得懂。实现：`chat_store.derive_title()`，写进 `chat_sessions.title`（`append_messages()` 首次写入时算，之后不再改写） |
| ② 模型总结 | 首轮结束后异步调一次小模型："用 8 个字概括这次对话" | 1 次调用/会话 | 更自然，但要防失败、防拖慢首轮，且要有回退 |
| ③ 混合（推荐最终形态） | 先落 ①，后台升级成 ②，`title_source` 标 `llm`；失败保留 ① | 同上 | 首字延迟不变，体验最好。① 已上线，② 未做 |

硬约束：标题生成必须在后台任务里做，不能挡住首轮回答（首字延迟是这套系统的核心竞争力）。

### 11.4 接口草案（HTTP，挂在 agent 服务上）

```
GET    /chat/sessions?user_id=<id>&limit=20&before=<updated_at>
       → [{"session_id","title","updated_at","msg_count"}]
GET    /chat/sessions/{user_id}/{session_id}/messages?limit=50
       → 恢复历史用（前端点进某会话时加载，不走 WS）
PATCH  /chat/sessions/{user_id}/{session_id}   {"title": "..."}   # 用户改名
DELETE /chat/sessions/{user_id}/{session_id}                     # 删除（连 message 一起删）
```

注意：

- **鉴权**：`user_id` 不能由前端随便传，必须和 sidecar 的 `validateToken(token, userId)` 对齐
  （现在的 WS 就靠 sidecar 代理鉴权，HTTP 接口要走同一套）；
- 分页用 `updated_at` 游标而不是 offset，避免列表刷新时跳行；
- 删除会话要同时删 `chat_messages`（`delete_session()` 已有）和 `chat_sessions` 行。

### 11.5 前端要动的地方

- `tf_park_ue`：左侧会话列表（今天 / 最近 7 天 / 更早分组）、点进去切换 `sessionId` 并拉历史、
  重命名、删除，当前会话高亮；
- 新会话的 `sessionId` 仍由前端生成，发第一条消息时后端才建行；
- 列表为空时给"还没有对话"的引导态。

### 11.6 验收

- 同一用户开三个会话，列表按最近活动倒序、标题可读；
- 点旧会话能恢复历史（`CHAT_HISTORY_MESSAGES` 上限照样生效）；
- 重命名后刷新页面名字还在；删除后列表和历史都没了；
- 标题生成失败/超时**不影响**首轮回答，列表回退成首条消息截断。

---

## 12. T22 追问态落盘（pending）—— ✅ 已实施（2026-12-14，见 12.5）

### 12.1 现在丢了什么

`Session.pending`（`agent/loop/router.py` 的 `Pending`）只在进程内存里：

```python
Pending(tool, args, missing, domain, original_query)
```

刷新页面 / 服务重启 / 内存 TTL（`SESSION_TTL_SECONDS`）到期后它就没了 ——
表现是用户答「第三个」，助手重新问一遍「您指的是哪一台」。
历史文本能恢复（第 9 节），但这一步接不上。

### 12.2 结论：要存，但只存最小恢复集 + 短时效

| 场景 | 要不要恢复 | 理由 |
|---|---|---|
| 设备候选「第三个」 | ✅ 要 | 最高频、最痛；丢了这个能力等于白聊 |
| 缺参数追问（哪个楼层） | ✅ 要 | 刷新后能接着答，体验差别大 |
| 时间澄清（近三天可以吗） | ✅ 要 | 同上，纯读操作无风险 |
| 场景控制追问（布防哪个防区） | ❌ 不要 | 破坏性动作；恢复旧候选后自动下发风险大于收益，宁可重问 |
| 跨天恢复 pending | ❌ 不要 | 用户早忘了上下文，模型照旧候选执行是坑 |

### 12.3 落地方案（与 T21 的 `chat_sessions` 表一起做）

```sql
ALTER TABLE chat_sessions ADD COLUMN pending_json TEXT NOT NULL DEFAULT '';
ALTER TABLE chat_sessions ADD COLUMN pending_at   REAL NOT NULL DEFAULT 0;
```

- **写**：`session.pending` 变化时写（追问时落、`clear_pending()` 时置空）；
  `pending_json` 超过 8KB 直接不存（候选几十条也到不了这个量）
- **读**：`ws_bridge.restore_history()` 里和历史一起读，要求
  `now - pending_at <= PENDING_TTL`（建议 900s，比 `SESSION_TTL_SECONDS=1800` 短一半）
- **白名单**：只恢复 `router.Pending`；场景通道的 `IntentState` 一律不恢复
- **可观测**：恢复时打一行 `[loop] 已恢复追问态 tool=… candidates=N（x 秒前）`，
  回答里再带一句「接着刚才那批设备」，避免用户困惑

### 12.4 验收

- 刷新后答「第三个」→ 直接命中刷新前那批候选，不再追问；
- 超过 `PENDING_TTL` 再答「第三个」→ 当作没有 pending，重新问一遍（不是报错）；
- 场景控制追问在刷新后不会被自动恢复（宁可重问）；
- 回答完立刻清空 → 库里 `pending_json` 也跟着清空。

### 12.5 实际实现（2026-12-14）与上面方案的偏差

落在 `db/models.py:ChatSession` + `memory/chat_store.py`（`save_pending` / `load_pending`）
  `agent/loop/ws_bridge.py`（`restore_pending` / `persist_pending`），完整描述见架构文档 §9.1.1。

| 原方案（12.3） | 实际做的 | 原因 |
|---|---|---|
| 列 `pending_json` + `pending_at` | 一列 `pending`（JSON）+ `updated_at` | 两个时间列够用，`updated_at` 本来就要给清理用 |
| `PENDING_TTL` 900s 时间窗 | **未做**：恢复窗口 = 行存活期（`CHAT_RETENTION_DAYS` 默认 30 天） | 简化；要收紧就按 `updated_at` 判 |
| `pending_json` 8KB 上限 | **未做** | `Pending` 只有 5 个短字段（候选设备清单不在这份结构里） |
| 恢复日志打 `candidates=N（x 秒前）` | 只打 `tool=` | 少一段拼接 |
| 只恢复 `router.Pending`，不恢复场景 `IntentState` | ✅ 一致 | — |

实现时顺带产生的差异：

- **每会话每进程只读一次库**（`Session.pending_loaded` 标记），不是"和历史一起读" ——
  追问态为空是常态，跟着历史走会让没有追问态的轮次反复查库；
- `delete_session()` 与 `prune()` 会把会话行一起清（按 `updated_at`）；
- 场景追问态（`IntentState`）仍未落库，与 12.2「不要恢复」一致。

---

## 13. T24 本轮改动回归清单（2026-12-14，**全部未测**）

> 下面这些**不是已知失败**，是**没跑过**：单测只在 SQLite + 假件上覆盖了逻辑，
> 真服务、真 MySQL、真 sidecar 都还没验证。按 A → B → C 做，A 组能一次排掉最大的两个风险。

### 13.1 A 组：把 agent 跑起来（端到端）

> **可一条命令跑**：`python3 scripts/it_history.py all` 跑 A1 + A3/A4/A6/A7a/A8/A9
> （自动收发 WS、按 `MEMORY_DB_BACKEND` 查库、调鉴权接口，最后打 PASS/FAIL 汇总）；
> 然后**重启服务**再 `python3 scripts/it_history.py resume` 跑 A7b。
> 查库走 `db.database` 的 engine —— `.env` 是 `MEMORY_DB_BACKEND=mysql` 就查 MySQL（`--db` 只在
> sqlite 后端生效），脚本会先打一行 `后端: mysql / sqlite` 让你确认。
> A2 / A5 / A10 要改 `.env` 或看启动日志，仍需手工。

| # | 测什么 | 命令 / 做法 | 预期 |
|---|---|---|---|
| A1 | 新代码启动 + 自动建 `chat_sessions`（含 `title`） | dev 容器里 `cd /root/agentic-app && python app.py` | 启动无异常；`sqlite3 chat_history.db "PRAGMA table_info(chat_sessions);"` 里出现 `title` |
| A2 | 老库自动补列 | 拿现有 `chat_history.db`（`chat_sessions` 是老表或不存在）启动一次 | 日志 `[db] chat_sessions 已补列 title（老库升级）`，或直接建表；老消息不丢 |
| A3 | 一轮对话落库 | `python3 scripts/ws_loop_smoke.py --port 8001 --user t1 -q "园区有多少人"` | `select count(*) from chat_messages where user_id='t1'` ≥ 2 |
| A4 | **历史满 24 条后仍落库**（`2b3daa1` 修的 bug） | `QS=$(for i in $(seq 15); do printf -- '-q 园区有多少人 '; done)`<br>`python3 scripts/ws_loop_smoke.py --port 8001 --user t4 --session s_a4 $QS`（同一 session 连问 15 轮 = 30 条 > 24） | 第 13 轮之后条数**继续增长**（`select count(*) from chat_messages where session_id='s_a4'` = 30） |
| A5 | 失败轮不落库（`1eba878`） | 停模型 / 断网后问一句 | 该轮库里 0 条；`chat_sessions` 里也不出现这轮标题 |
| A6 | 标题生成 | 新会话先问 `帮我查一下 5 楼有哪些监控设备` | `select title from chat_sessions` = `5 楼有哪些监控设备`，再问一轮不变 |
| A7 | 追问态跨重启 | ① `python3 scripts/ws_loop_smoke.py --port 8001 --user t7 --session s_a7 -q "查一下这台设备的详情"`（实测命中 L1 `device_query__detail`，`missing=['device_keyword']`）→ 应收到 ask 追问；② 查库 `select pending from chat_sessions where session_id='s_a7'`；③ **重启服务**；④ `python3 scripts/ws_loop_smoke.py --port 8001 --user t7 --session s_a7 -q "CY-HIK-JK-001"` | ① 是追问不是回答；② 有 JSON；④ 接上（走 `pending_merge`），不是重新问一遍 |
| A8 | 只读历史接口鉴权 | `curl -i http://127.0.0.1:8001/chat/sessions/t1/<sid>/messages` | 不带 token **401**；带 `-H "X-Screen-Token: <SCREEN_TOKEN>"` → 200 |
| A9 | `CHAT_READ_API=1` 生效 | 同 A8 | 返回 200/401 而不是 **404**（404 = 路由没挂上） |
| A10 | `.env` 里缩进行真被读到 | 启动日志里找 `AGENT_MODE` 那行 | 不是 `AGENT_MODE=auto … percent=0%` |

### 13.2 B 组：MySQL —— ✅ 已于 2026-12-15 跑过（mysql:8.0.46 / 3307 容器）

| # | 测什么 | 做法 | 预期 |
|---|---|---|---|
| B1 | 7 张表自动建 | 起 `mysql:8.0`；`.env` 设 `MEMORY_DB_BACKEND=mysql`、`MEMORY_STORE_URL_MYSQL=mysql+pymysql://root:pw@127.0.0.1:3307/agentic?charset=utf8mb4`；启动 | 日志 `[db] 后端 MySQL: …`（掩码）；库里有 `chat_messages`、`chat_sessions`、5 张 `t_*`（`t_topology_probe` 已于 2026-12-15 删除，探活样本改进程内存） |
| B2 | 列类型 | `SHOW CREATE TABLE chat_sessions;` | `title varchar(64) NOT NULL DEFAULT ''`；`created_at`/`updated_at` 是 **double**（`float` 会把 1.7e9 的秒级时间戳压成小时精度） |
| B3 | 老库补列（MySQL） | 手建一张无 `title` 的 `chat_sessions` 再启动 | `ALTER TABLE` 成功、日志打"已补列"、老数据保留 |
| B4 | 中文不丢 | 写一条中文消息 + 中文标题，再读回 | 不乱码（依赖 `charset=utf8mb4`） |
| B5 | 三条链路对齐 | 在 MySQL 后端重跑 A3 / A6 / A7 | 结果与 SQLite 一致 |

### 13.3 C 组：sidecar / Java —— ✅ C1/C2 已于 2026-12-15 跑过（C3–C7 仍待起服务）

| # | 测什么 | 命令 | 预期 |
|---|---|---|---|
| C1 | 编译 —— ✅ 通过 | `~/.m2` 里的 maven 3.9.9（wrapper 缓存）`-o -q -DskipTests compile` | 无错误 |
| C2 | 端口白名单单测 —— ✅ 7/7 通过 | `mvn -o -Dtest=EndpointPortGuardFilterTest test` | 全绿，含新增的 `publicPort_allowsAdminApiAndChatHistory` |
| C3 | 代理转发 | `curl -i -H "X-Screen-Token: <SCREEN_TOKEN>" http://127.0.0.1:2222/chat/sessions/t1/<sid>/messages` | 200 + JSON；不带 token → 401 |
| C4 | 非 GET 被拒 | `curl -X POST …/chat/sessions/t1/<sid>/messages` | 405 |
| C5 | 路径穿越被拒 | `curl --path-as-is 'http://127.0.0.1:2222/chat/sessions/../admin/api/overview'` | 404 |
| C6 | 服务令牌覆盖 | 请求自带 `X-Admin-Token: fake` | 不被信任（sidecar 用自己配的值覆盖） |
| C7 | nginx 一路 | 生产形态：nginx `location ^~ /chat/sessions/` 生效后从外部访问 | 200/401；8001 仍不可外部直连 |

**已知旧账（不是本轮引入）**：sidecar 全量 `mvn -o test` 是 80 个里 8 failures + 2 errors，
全在 `MockDataCoverageTest` / `MockDataAspectWiringTest` / `MockDataAspectTest`（`@MockData` 实际 0）。
已在**不含本轮改动**的提交 `51f9cae` 上复现同样结果 —— 与 `/chat/sessions` 代理无关，别当成本轮回归。

### 13.4 建议顺序

1. **A1 → A3 → A4**（起服务、建表、落库、满 24 条仍落库）—— 一次排掉本轮最大的两个 bug 风险
2. **A6 + A8**（标题、鉴权）
3. ~~C1 + C2~~（已做，见上）→ 直接进 C3–C7（要先重建镜像/起 sidecar）
4. ~~B1 + B2~~（已做，见 13.2）→ 直接进 B3–B5
5. 其余（A2/A5/A7/A9/A10、B3–B5、C3–C7）按需

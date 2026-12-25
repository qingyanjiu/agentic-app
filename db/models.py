"""全部 ORM 模型：SQLite 与 MySQL **共用一份**。

## 两个刻意的选择

1. **列宽取「够用且能建索引」**：MySQL 的 VARCHAR 必须给长度，utf8mb4 下
   复合索引还有 3072 字节上限，所以 user_id / session_id / request_id 这类
   键列统一 64，模型名 96，正文字段才用 TEXT。
2. **`ts` 用定长字符串 `YYYY-MM-DD HH:MM:SS`，不用 DATETIME**：写入端本来
   存的就是本地时间字符串，两方言下按字典序比较等价于按时间比较。
   查询的时间边界（今天 0 点、N 分钟前）由 Python 侧算好当参数传入，
   不依赖 `date('now','localtime')` / `NOW()` 这类方言函数。
   好处是同一句 SQL 两边都能跑，坏处是时区跟随进程本地时间——与改造前一致。

`chat_messages` 是唯一不在 `memory_store.db` 里的表（历史原因：对话历史
先行落盘），SQLite 下仍然独立成 `chat_history.db`；MySQL 下与其它表同库。
"""
from __future__ import annotations

from sqlalchemy import (
    Column,
    Float,
    Index,
    Integer,
    String,
    Text,
)

from db.base import Base
from db.database import now_str

# ============================================================
# 对话历史（chat_history.db / MySQL 同库）
# ============================================================


class ChatMessage(Base):
    """喂给模型的对话历史，一行一条消息。

    `created_at` 是 unix 秒（REAL/DOUBLE）：保留原语义，便于按天清理。
    同一轮的两条不一样：`user` 行 = 本轮开始时刻（提问），`assistant` 行 = 落库时刻
    （早先整批共用一个 `time.time()`，导致提问和回答时间戳完全相同）。
    注意 MySQL 的 `FLOAT` 只有 24 位尾数，装不下 1.7e9 的秒级时间戳，
    会退化成小时精度——所以显式 `Float(precision=53)` 让它生成 DOUBLE。
    """

    __tablename__ = "chat_messages"
    __table_args__ = (
        Index("idx_chat_session", "user_id", "session_id", "id"),
        Index("idx_chat_created", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(64), nullable=False)
    session_id = Column(String(64), nullable=False)
    role = Column(String(16), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(Float(precision=53), nullable=False)


class ChatSession(Base):
    """会话级状态：一行一个 `(user_id, session_id)`，目前只存追问态。

    ## 为什么单独一张表，而不是塞进 `chat_messages`

    消息是 append-only 的流水（一行一条、一直长、留 30 天），追问态是每轮
    覆盖的单份快照（一行一个会话、用完即清、TTL 半小时）。混在一张表里：

    - `load()` / `load_messages()` / `count_messages()` / 大屏统计的每个查询
      都得加 `role != 'state'` 过滤，漏一处就把非对话内容喂给模型；
    - 伪消息会占掉 `max_history` 的条数配额（"12 轮"变成 11 轮半）；
    - `prune()` 按 30 天删，而追问态半小时就该没，清理策略打架。

    这张表本来也该存在：此前库里只有消息流水，没有任何"会话"实体。

    `pending` 存 JSON 文本（`agent.loop.router.Pending` 的字段），
    NULL = 当前没有追问态。`updated_at` 用于展示"最后活跃"与按天清理。
    """

    __tablename__ = "chat_sessions"

    user_id = Column(String(64), primary_key=True)
    session_id = Column(String(64), primary_key=True)
    pending = Column(Text, nullable=True)
    # 会话标题：由首条 user 消息派生（去口语前缀 + 截 20 字），见 chat_store.derive_title。
    # 空串 = 还没有标题（这轮没有 user 消息，或老库还没回填）。
    title = Column(String(64), nullable=False, default="", server_default="")
    created_at = Column(Float(precision=53), nullable=False)
    updated_at = Column(Float(precision=53), nullable=False)

# ============================================================
# 埋点与统计（全都落 memory_store.db / 同一个 MySQL 库）
# ============================================================


class ChatEvent(Base):
    """一轮对话的耗时事件（首字时长 / 总时长 / 档位）。"""

    __tablename__ = "t_chat_event"
    __table_args__ = (
        Index("idx_chat_event_ts", "ts"),
        Index("idx_chat_event_request", "request_id"),
        Index("idx_chat_event_session", "session_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    request_id = Column(String(64))
    session_id = Column(String(64))
    user_id = Column(String(64))
    level = Column(String(16))          # L0 / L1 / L2；旧链路为空
    domain = Column(String(32))         # 专题
    query_type = Column(String(32))     # 小模块
    first_token_ms = Column(Integer)
    total_ms = Column(Integer)
    status = Column(String(16))         # ok / error
    ts = Column(String(19), nullable=False, default=now_str)


class IntentCall(Base):
    """每次工具/意图调用的明细。"""

    __tablename__ = "t_intent_call"
    __table_args__ = (
        Index("idx_intent_ts", "ts"),
        Index("idx_intent_domain", "domain"),
        Index("idx_intent_request", "request_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    request_id = Column(String(64))
    session_id = Column(String(64))
    user_id = Column(String(64))
    level = Column(String(16))
    domain = Column(String(32))
    query_type = Column(String(32))
    tool = Column(String(64))
    total_ms = Column(Integer)
    status = Column(String(16))         # ok / error / timeout / handoff
    ts = Column(String(19), nullable=False, default=now_str)


class TokenUsage(Base):
    """每次模型调用的 token 用量。"""

    __tablename__ = "t_token_usage"
    __table_args__ = (
        Index("idx_token_ts", "ts"),
        Index("idx_token_session", "session_id"),
        Index("idx_token_request", "request_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    request_id = Column(String(64))
    session_id = Column(String(64))
    user_id = Column(String(64))
    model = Column(String(96))
    prompt_tokens = Column(Integer)
    completion_tokens = Column(Integer)
    total_tokens = Column(Integer)
    source = Column(String(32))         # loop / graph / kb / gen_doc / ollama
    estimated = Column(Integer, default=0)   # 1 = 本地估算，不是服务端返回
    ts = Column(String(19), nullable=False, default=now_str)


class ConnSample(Base):
    """在线连接数的定时采样。"""

    __tablename__ = "t_conn_sample"
    __table_args__ = (Index("idx_conn_sample_ts", "ts"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    connections = Column(Integer, nullable=False, default=0)
    users = Column(Integer, nullable=False, default=0)
    opened_total = Column(Integer, nullable=False, default=0)
    ts = Column(String(19), nullable=False, default=now_str)


# ============================================================
# 运行时配置
# ============================================================


class RuntimeConfig(Base):
    """配置项覆盖值：一行一项。

    主键是 `name` 而不是自增 id：本分支先前已用 sqlite3 建过
    `t_runtime_config(name PRIMARY KEY, value, updated_at)`，保持同名同结构，
    老库不用迁移；MySQL 下 VARCHAR(64) 作主键同样成立。

    `value` 用 TEXT：KB_DATASET_IDS 这类逗号串长度不可控。
    `updated_at` 用字符串，由 Python 侧写，避免 `ON UPDATE CURRENT_TIMESTAMP`
    这种 MySQL 方言特性。
    """

    __tablename__ = "t_runtime_config"

    name = Column(String(64), primary_key=True)
    value = Column(Text, nullable=False, default="")
    updated_at = Column(String(19), nullable=False, default=now_str)


class RuntimeConfigLog(Base):
    """运行时配置的变更审计：每保存/清除一项写一行。

    值在写入前就打好码（密钥只记「已配置 / 未配置」、JSON 里的 key/token 字段打码），
    所以这张表可以长期留着查「什么时候谁把哪项从什么改成了什么」。
    `name` 不设外键：配置项可能从 SPECS 里移除，历史记录要留下来。
    """

    __tablename__ = "t_runtime_config_log"
    __table_args__ = (Index("ix_t_runtime_config_log_changed_at", "changed_at"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False, index=True)
    old_value = Column(Text, nullable=False, default="")
    new_value = Column(Text, nullable=False, default="")
    # set = 保存覆盖值；clear = 清除覆盖回落 .env
    action = Column(String(16), nullable=False, default="set")
    client = Column(String(128), nullable=False, default="")
    changed_at = Column(String(19), nullable=False, default=now_str)

# ============================================================
# smart-bot agent 级 skills
# ============================================================


class SmartBotSkill(Base):
    """smart-bot agent 级 skill 的上传元数据与文件内容。

    文件存放在 agentic-app 的数据库里（`files_json`），由 smart-bot 拉取配置时
    写入自己的 `<agentDir>/skills/<name>/`。不依赖共享宿主机目录，agentic-app
    与 smart-bot 可以部署在不同主机。

    - `name` 是 `SKILL.md` frontmatter 的唯一标识，同时作为 smart-bot 落盘目录名；
    - `version` 每次覆盖上传递增；`zip_sha256` 记录原始上传包 hash；
    - `files_json` 保存规范化后的相对路径和内容（文本 utf8 / 其它 base64）。
    """

    __tablename__ = "t_smart_bot_skill"

    name = Column(String(64), primary_key=True)
    description = Column(Text, nullable=False, default="")
    files_json = Column(Text, nullable=False, default="[]")
    revision = Column(String(64), nullable=False, default="")
    original_filename = Column(String(255), nullable=False, default="")
    zip_sha256 = Column(String(64), nullable=False, default="")
    zip_size = Column(Integer, nullable=False, default=0)
    version = Column(Integer, nullable=False, default=1)
    uploaded_by = Column(String(64), nullable=False, default="")
    created_at = Column(String(19), nullable=False, default=now_str)
    updated_at = Column(String(19), nullable=False, default=now_str)

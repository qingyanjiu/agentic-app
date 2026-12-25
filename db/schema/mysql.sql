-- SMART_BOT agentic-app 数据库建表语句（MySQL 8 / MariaDB）
-- 表结构以 db/models.py 为唯一来源；本文件按 MySQL 方言整理，与运行时 create_all() 一致，
-- 供查看或手工初始化使用。
--
-- MySQL 下 9 张表都在同一个库（表名不冲突）；连接串建议带 ?charset=utf8mb4。
-- `role` 是 MySQL 保留字，因此加了反引号；created_at/updated_at 在模型中是 Float(precision=53)，
-- SQLAlchemy 编译为 FLOAT(53)（MySQL 内部等价 DOUBLE），这里直接写成 DOUBLE 便于阅读。
-- 模型里的 default= 是 Python 侧默认值，create_all 不会生成数据库 DEFAULT
-- （chat_sessions.title 的 DEFAULT '' 除外）。

-- ---------- 对话历史与会话状态 ----------

CREATE TABLE chat_messages (
    id INTEGER NOT NULL AUTO_INCREMENT,
    user_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(64) NOT NULL,
    `role` VARCHAR(16) NOT NULL,
    content TEXT NOT NULL,
    created_at DOUBLE NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE INDEX idx_chat_session ON chat_messages (user_id, session_id, id);
CREATE INDEX idx_chat_created ON chat_messages (created_at);

CREATE TABLE chat_sessions (
    user_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(64) NOT NULL,
    pending TEXT,
    title VARCHAR(64) NOT NULL DEFAULT '',
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    PRIMARY KEY (user_id, session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------- 埋点、采样、运行时配置、skill ----------

CREATE TABLE t_chat_event (
    id INTEGER NOT NULL AUTO_INCREMENT,
    request_id VARCHAR(64),
    session_id VARCHAR(64),
    user_id VARCHAR(64),
    level VARCHAR(16),
    domain VARCHAR(32),
    query_type VARCHAR(32),
    first_token_ms INTEGER,
    total_ms INTEGER,
    status VARCHAR(16),
    ts VARCHAR(19) NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE INDEX idx_chat_event_ts ON t_chat_event (ts);
CREATE INDEX idx_chat_event_request ON t_chat_event (request_id);
CREATE INDEX idx_chat_event_session ON t_chat_event (session_id);

CREATE TABLE t_intent_call (
    id INTEGER NOT NULL AUTO_INCREMENT,
    request_id VARCHAR(64),
    session_id VARCHAR(64),
    user_id VARCHAR(64),
    level VARCHAR(16),
    domain VARCHAR(32),
    query_type VARCHAR(32),
    tool VARCHAR(64),
    total_ms INTEGER,
    status VARCHAR(16),
    ts VARCHAR(19) NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE INDEX idx_intent_ts ON t_intent_call (ts);
CREATE INDEX idx_intent_domain ON t_intent_call (domain);
CREATE INDEX idx_intent_request ON t_intent_call (request_id);

CREATE TABLE t_token_usage (
    id INTEGER NOT NULL AUTO_INCREMENT,
    request_id VARCHAR(64),
    session_id VARCHAR(64),
    user_id VARCHAR(64),
    model VARCHAR(96),
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    source VARCHAR(32),
    estimated INTEGER,
    ts VARCHAR(19) NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE INDEX idx_token_ts ON t_token_usage (ts);
CREATE INDEX idx_token_session ON t_token_usage (session_id);
CREATE INDEX idx_token_request ON t_token_usage (request_id);

CREATE TABLE t_conn_sample (
    id INTEGER NOT NULL AUTO_INCREMENT,
    connections INTEGER NOT NULL,
    users INTEGER NOT NULL,
    opened_total INTEGER NOT NULL,
    ts VARCHAR(19) NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE INDEX idx_conn_sample_ts ON t_conn_sample (ts);

CREATE TABLE t_runtime_config (
    name VARCHAR(64) NOT NULL,
    value TEXT NOT NULL,
    updated_at VARCHAR(19) NOT NULL,
    PRIMARY KEY (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE t_runtime_config_log (
    id INTEGER NOT NULL AUTO_INCREMENT,
    name VARCHAR(64) NOT NULL,
    old_value TEXT NOT NULL,
    new_value TEXT NOT NULL,
    action VARCHAR(16) NOT NULL,
    client VARCHAR(128) NOT NULL,
    changed_at VARCHAR(19) NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE INDEX ix_t_runtime_config_log_name ON t_runtime_config_log (name);
CREATE INDEX ix_t_runtime_config_log_changed_at ON t_runtime_config_log (changed_at);

CREATE TABLE t_smart_bot_skill (
    name VARCHAR(64) NOT NULL,
    description TEXT NOT NULL,
    files_json TEXT NOT NULL,
    revision VARCHAR(64) NOT NULL,
    original_filename VARCHAR(255) NOT NULL,
    zip_sha256 VARCHAR(64) NOT NULL,
    zip_size INTEGER NOT NULL,
    version INTEGER NOT NULL,
    uploaded_by VARCHAR(64) NOT NULL,
    created_at VARCHAR(19) NOT NULL,
    updated_at VARCHAR(19) NOT NULL,
    PRIMARY KEY (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

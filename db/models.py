"""SQLAlchemy ORM 模型定义。

目前只有运行时配置表。SQLite 与 MySQL **共用同一份模型**：自增写法、
DATETIME 默认值这些方言差异由 SQLAlchemy 生成，两边的 `create_all`
都能建出等价结构，不需要维护两套 DDL。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String, Text, UniqueConstraint

from db.base import Base

# 表名用 `t_` 前缀：与本项目 sqlite 侧已有的 t_chat_session / t_chat_content 一致。
# 不用 `aiagent_` 前缀（那是 mysql 侧历史表的命名），避免同一套库出现两种风格。
RUNTIME_CONFIG_TABLE = "t_runtime_config"


class RuntimeConfig(Base):
    """运行时配置项：一行一项。

    `value` 统一存字符串，类型转换（int / float / bool）交给读取端：
    配置项会持续新增（知识库权重、各种超时、灰度比例……），
    宽字符串列下新增一项只改代码里的白名单，不用改表结构。

    `updated_at` 的 default / onupdate 都放在 Python 侧，不依赖
    `ON UPDATE CURRENT_TIMESTAMP`——那是 MySQL 方言特性，SQLite 不支持，
    两套后端行为要一致。
    """

    __tablename__ = RUNTIME_CONFIG_TABLE
    __table_args__ = (
        UniqueConstraint("name", name="uk_runtime_config_name"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False)
    # 用 Text 不用 String：KB_DATASET_IDS 这类值是逗号串，长度不可控
    value = Column(Text, nullable=False, default="")
    updated_at = Column(
        DateTime,
        nullable=False,
        default=datetime.now,
        onupdate=datetime.now,
    )

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"<RuntimeConfig {self.name}={self.value!r}>"

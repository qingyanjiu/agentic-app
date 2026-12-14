"""ORM 声明式基类。

所有表共用一份模型：SQLite 与 MySQL 的方言差异（自增写法、DATETIME
默认值、索引语法）交给 SQLAlchemy 生成，不需要维护两套 DDL。
"""
from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """本项目全部 ORM 模型的基类。"""

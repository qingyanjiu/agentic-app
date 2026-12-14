"""运营后台接口共用的时间范围条件。

`range` 是枚举，映射到固定的「比较列 + 参数」，不拼接用户输入。

改造前这里是直接拼 SQL 片段的：`date(ts) = date('now','localtime')`、
`ts >= datetime('now','localtime','-6 days','start of day')`——全是 SQLite
方言函数，换成 MySQL 一句都跑不了。

现在边界由 `db.database` 在 Python 侧算好当参数传，`ts` 是
`YYYY-MM-DD HH:MM:SS` 定长字符串，字典序比较等价于时间比较。
语义与改造前一致（都按进程本地时间）：today 从今天 0 点起、
7d 从前 6 天 0 点起、30d 从前 29 天 0 点起、all 不限。
"""
from __future__ import annotations

from db import database

RANGES = ("today", "7d", "30d", "all")

# 距今多少天的 0 点（0 = 今天）
_DAYS_BACK = {"today": 0, "7d": 6, "30d": 29}


def where(range_name: str, column: str = "ts") -> tuple[str, dict[str, str]]:
    """返回 `(SQL 条件片段, 绑定参数)`。

    `column` 是被比较的时间列：行级用 `ts`，会话首次出现时间用 `first_seen`。
    """
    days_back = _DAYS_BACK.get(range_name)
    if days_back is None:
        return "1=1", {}
    return f"{column} >= :range_start", {"range_start": database.day_start_str(days_back)}

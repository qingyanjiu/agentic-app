"""运营后台接口共用的时间范围 SQL。

`range` 是枚举，映射到固定 SQL 片段，不拼接用户输入。
时间口径与写入端一致：`datetime('now','localtime')`。
"""
from __future__ import annotations

# 作用于行的 ts 字段
RANGE_SQL = {
    "today": "date(ts) = date('now','localtime')",
    "7d": "ts >= datetime('now','localtime','-6 days','start of day')",
    "30d": "ts >= datetime('now','localtime','-29 days','start of day')",
    "all": "1=1",
}

# 作用于子查询里的 first_seen（会话首次出现时间）
FIRST_SEEN_SQL = {
    "today": "date(first_seen) = date('now','localtime')",
    "7d": "first_seen >= datetime('now','localtime','-6 days','start of day')",
    "30d": "first_seen >= datetime('now','localtime','-29 days','start of day')",
    "all": "1=1",
}

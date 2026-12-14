"""数据库访问层（SQLite / MySQL 双后端）。

这个包必须保留 `__init__.py`：没有它时 `db` 只是一个命名空间包，
一旦环境里安装了任何自带 `db/` 目录的第三方包（开发机就遇到过
editable 安装的同名包），标准优先规则会让对方**常规包**胜出，
`from db.database import get_engine` 会静默导入别人的模块。
"""

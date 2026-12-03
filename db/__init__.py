"""数据库访问层。

这个包必须保留 `__init__.py`：没有它时 `db` 只是一个命名空间包，
一旦环境里安装了任何自带 `db/` 目录的第三方包（本项目开发机就遇到过
insurance_agent 的 editable 安装），标准优先规则会让对方**常规包**胜出，
`from db.database import db` 会静默导入别人的模块，直到切 MySQL 才炸。
"""

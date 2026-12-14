
# 对话历史持久化文件路径-json
MEMORY_STORE_PATH_JSON = 'memory_store.json'
# 对话历史持久化文件路径-sqlite
MEMORY_STORE_PATH_SQLITE = 'memory_store.db'
# 对话历史持久化mysql连接串：已移到环境变量 MEMORY_STORE_URL_MYSQL。
# 原来这里硬编码了生产库账号密码，且随仓库提交；现在由 db/database.py 读环境变量，
# 代码里不再出现连接串。
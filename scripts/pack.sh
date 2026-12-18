#!/usr/bin/env bash
# 打包项目源码：包含 BGE 意图模型，不含 .git、缓存和运行时产物。
#
# 用法：
#   ./scripts/pack.sh                 # 输出到项目根 agentic-app-src-<时间>.zip
#   ./scripts/pack.sh /tmp/app.zip    # 指定输出路径
#
# 说明：
#   agent/intent/models/BAAI_bge-small-zh-v1.5/ 会随源码包一起分发（约 92M），
#   目标机挂载解压后的目录即可直接加载，不需要再单独拷模型或联网下载。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STAMP="$(date +%Y%m%d-%H%M)"
OUT="${1:-$ROOT/agentic-app-src-$STAMP.zip}"

# 相对路径转绝对路径（避免 cd 之后写错位置）
case "$OUT" in
    /*) ;;
    *) OUT="$(pwd)/$OUT" ;;
esac

cd "$ROOT"

command -v zip >/dev/null 2>&1 || {
    echo "缺少 zip 命令。macOS 自带；Debian/Ubuntu 用 apt install zip" >&2
    exit 1
}

# 排除清单。注意 models/、memory/ 里现在是 Python 代码（models/llm.py、memory/session_state.py），
# 要保留；agent/intent/models/ 下的 BGE 权重也要保留并打进包里。
EXCLUDES=(
    ".git/*"                     # 版本库（含 68M 历史）
    "*/__pycache__/*"
    "__pycache__/*"
    "*.pyc"
    "*.pyo"
    ".pytest_cache/*"
    ".DS_Store"
    ".claude/*"
    ".tmp_stubs/*"
    ".vscode/*"
    "exports/*"                  # 运行产物（导出的 docx 等）
    "uploads/*"                  # 图片上传已移除；留规则防止日后又生成运行时目录
    "reports/*"                  # 报告下载已移除，同上
    # memory/ 里只有 session_state.py 和 chat_store.py 是代码；
    # 对话历史落在项目根的 chat_history.db（SQLite），属于运行时数据。
    # 改成按后缀整体排除：以后新加库不用再改脚本，也避免把某台机器上的
    # 坏库（database disk image is malformed）打进包里。
    "*.db"
    "*.db-*"                     # -wal / -shm / -journal 协调文件
    "memory_store.json"          # 旧的 json 版存储
    "app.log"
    ".env"                       # 根目录密钥
    ".env.*"
    "deploy/.env"                # Compose 部署密钥（位于 deploy/，不在根目录）
    "deploy/*.jar"               # sidecar jar
    "deploy/*.tar"               # 镜像/发行包归档
    "deploy/*.tar.*"
    "deploy/*.tgz"
    "deploy/smart-bot-data/*"    # smart-bot 运行时数据
    "deploy/releases/*"
    "deploy/agentic-app/*"
    "deploy/agent-app/*"
    "deploy/agent_back/*"
    "deploy/nginx-ssl/*"
    "deploy/smart-bot/*"
    "deploy/smartbot/*"
    "deploy/pi/*"
    "deploy/*-src-*/*"
    "global_config.json"
    "*.zip"
)

ARGS=()
for pattern in "${EXCLUDES[@]}"; do
    ARGS+=(-x "$pattern")
done

rm -f "$OUT"
zip -r -q "$OUT" . "${ARGS[@]}"

echo "已生成：$OUT"
echo "大小：  $(du -h "$OUT" | cut -f1)"
echo "文件数：$(unzip -Z1 "$OUT" | grep -vc '/$')"

# 自检：确认敏感文件和大目录没有混进去
echo
echo "自检："
failed=0
for probe in ".git/" ".env" "deploy/.env" "global_config.json" \
    "memory_store.db" "chat_history.db" "exports/"; do
    if unzip -Z1 "$OUT" | grep -q "^$probe"; then
        echo "  [x] 仍包含 $probe"
        failed=1
    else
        echo "  [ok] 已排除 $probe"
    fi
done

# 兜底自检：任何 .db / -wal / -shm / -journal 都不该出现在包里。
# 只列白名单式的探测会漏（新加一个库就漏一个），这里按后缀整体卡。
if unzip -Z1 "$OUT" | grep -qE '\.db(-wal|-shm|-journal)?$'; then
    echo "  [x] 仍包含 .db 数据库文件："
    unzip -Z1 "$OUT" | grep -E '\.db(-wal|-shm|-journal)?$' | head -5 | sed 's/^/      /'
    failed=1
else
    echo "  [ok] 已排除所有 .db 数据库文件"
fi

# 反向自检：必需的代码包必须在包里（部署后启动即 import，缺一个就崩）。
# 踩过的坑："memory/*" 曾被当成运行时数据整目录排除，线上直接
# ModuleNotFoundError: No module named 'memory'。
LISTING="$(unzip -Z1 "$OUT" || true)"
for need in "memory/session_state.py" "memory/chat_store.py" \
    "memory/topology_store.py" "memory/runtime_config_store.py" \
    "db/__init__.py" "db/base.py" "db/database.py" "db/models.py" \
    "agent/loop/agent.py" "agent/loop/ws_bridge.py" \
    "mcp_client/knowledge_http_client.py" "mcp_client/knowledge_mcp_client.py" \
    "utils/topology_probe.py" "runtime_config.py" \
    "admin_api/config.py" "admin_api/topology.py" "admin_api/ranges.py" \
    "models/llm.py" "app.py" \
    "agent/intent/models/BAAI_bge-small-zh-v1.5/config.json" \
    "agent/intent/models/BAAI_bge-small-zh-v1.5/model.safetensors"; do
    if printf '%s\n' "$LISTING" | grep -qx "$need"; then
        echo "  [ok] 包含 $need"
    else
        echo "  [x] 缺少 $need（检查 EXCLUDES 是否误排了代码目录）"
        failed=1
    fi
done

# BGE 模型必须随源码包一起分发
echo
if printf '%s\n' "$LISTING" | grep -q "^agent/intent/models/BAAI_bge-small-zh-v1.5/model.safetensors$"; then
    echo "  [ok] 包含 BGE 模型"
else
    echo "  [x] 缺少 BGE 模型（检查 agent/intent/models/BAAI_bge-small-zh-v1.5）" >&2
    failed=1
fi

exit "$failed"

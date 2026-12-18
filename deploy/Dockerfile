# syntax=docker/dockerfile:1
#
# agentic-app 镜像（Python agent 后端）
#
# 构建（上下文必须是 agentic-app 仓库根目录）：
#   docker build -f deploy/Dockerfile -t qingyanjiu/langchain:slim .
#
# 说明：
#   - 镜像包含运行依赖和一份代码快照；docker-compose.yml 默认仍把宿主机代码挂载到
#     /root/agentic-app，改代码后 restart 即可，不需要重建镜像。
#   - 模型 / MCP / 提示词配置不写进镜像，运行时由 deploy/.env 或后台配置中心注入。
#   - 使用 deploy/Dockerfile.dockerignore 排除本地 .env、数据库、日志等无关文件。

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    HF_ENDPOINT=https://hf-mirror.com

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      bash ca-certificates curl libgomp1 tzdata && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /root/agentic-app

COPY requirements.txt ./
# 当前部署只用 CPU 跑 BGE 意图模型；先装 CPU-only torch，避免 requirements 拉入 nvidia/triton
RUN python3 -m pip install --no-cache-dir --timeout 120 --retries 10 \
      --index-url https://download.pytorch.org/whl/cpu \
      "torch==2.15.0+cpu"

# 可通过 --build-arg PIP_INDEX_URL=... 指定内部/国内 PyPI 镜像
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN python3 -m pip install --no-cache-dir --timeout 120 --retries 10 \
      --index-url "$PIP_INDEX_URL" -r requirements.txt

COPY . .
RUN chmod +x deploy/docker-start.sh

EXPOSE 8001

ENTRYPOINT ["/bin/bash", "/root/agentic-app/deploy/docker-start.sh"]

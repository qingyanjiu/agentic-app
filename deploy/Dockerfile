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
RUN python3 -m pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x deploy/docker-start.sh

EXPOSE 8001

ENTRYPOINT ["/bin/bash", "/root/agentic-app/deploy/docker-start.sh"]

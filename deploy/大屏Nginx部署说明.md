# 大屏 Nginx 容器部署说明

本文说明 `frontend_projects/agent_back` 大屏如何由 `docker-compose.yml` 中的 `nginx` 容器托管，并反向代理到 `mcp-sidecar`。Nginx 配置见 [`nginx-agent-back.conf`](nginx-agent-back.conf)。

## 1. 架构

```text
浏览器 HTTPS（宿主机 80/443）
  └─ 容器 agent-back-nginx（挂载 deploy/nginx-agent-back.conf）
       ├─ /agent_manager/             → /usr/share/nginx/html/agent_back/（挂载 deploy/agent_back）
       ├─ /admin/api/**               → mcp-sidecar:2222 → agentic-app
       ├─ /chat/sessions/**           → mcp-sidecar:2222 → agentic-app
       ├─ /llm/**                     → mcp-sidecar:2222 → agentic-app
       └─ /ws/scene                   → mcp-sidecar:2222
```

- Nginx 容器和 `mcp-sidecar` 同在 `ai-agenic-network`，按服务名 `mcp-sidecar:2222` 转发。
- `agentic-app` 的 8001 不发布到宿主机。
- `ADMIN_API_TOKEN` 由 sidecar 在服务端注入 `X-Admin-Token`，**不要写进前端，也不要写进 Nginx 配置**。
- 浏览器端页面口令：大屏/历史接口使用 `X-Screen-Token`，配置页写入使用 `X-Config-Token`。
- HTTPS 由 Nginx 容器终结，证书目录 `deploy/nginx-ssl` 只读挂载到容器 `/etc/nginx/ssl`。

## 2. 打包大屏并挂到 Nginx 容器

```bash
cd /Users/louisliu/dev/frontend_projects/agent_back

npm ci
npm run build
```

把 `dist/` 的内容复制到 `deploy/agent_back/`：

```bash
OUT=/Users/louisliu/dev/AI_projects/agentic-app/deploy/agent_back
rm -rf "$OUT"
mkdir -p "$OUT"
cp -R dist/. "$OUT"/
```

最终挂载关系：

```text
deploy/nginx-agent-back.conf → /etc/nginx/nginx.conf:ro
deploy/agent_back/           → /usr/share/nginx/html/agent_back:ro
deploy/nginx-ssl/            → /etc/nginx/ssl:ro
```

`agent_back` 的 Vite `base` 是 `/agent_manager/`，因此 Nginx 静态 location 使用 `/agent_manager/` 并提供 `/agent_manager/index.html` 兜底；产物使用 hash 路由，不需要额外的 history fallback。

## 3. 准备 HTTPS 证书和域名

```bash
cd /Users/louisliu/dev/AI_projects/agentic-app/deploy
mkdir -p nginx-ssl
# 把证书放进去：
# nginx-ssl/fullchain.pem
# nginx-ssl/privkey.pem
chmod 600 nginx-ssl/privkey.pem
```

替换 `nginx-agent-back.conf` 中的域名占位：

```text
your-domain.example.com
```

如果宿主机 80/443 已被其他 Nginx 占用，先停掉宿主机 Nginx，或通过 `.env` 修改 `NGINX_HTTP_PORT` / `NGINX_HTTPS_PORT`（同时调整证书域名和访问端口）。

## 4. 启动

```bash
cd /Users/louisliu/dev/AI_projects/agentic-app/deploy

mkdir -p agent_back
docker compose --env-file .env -f docker-compose.yml config -q
docker compose --env-file .env -f docker-compose.yml up -d
docker compose ps
```

只启动/重启大屏 Nginx：

```bash
docker compose --env-file .env -f docker-compose.yml up -d nginx
```

大屏接口全部经过 sidecar，因此 Nginx 启动前应先确保 `mcp-sidecar`、`agentic-app` 已启动；`nginx` 服务通过 `depends_on` 等待 sidecar 开始运行。

## 5. 验证

```bash
# HTTP 80 应 301 到 HTTPS
curl -I http://<域名>/agent_manager/

# 大屏页面
curl -I https://<域名>/agent_manager/
# 应返回 200，并加载 /agent_manager/assets/...

# sidecar 代理链路（从宿主机回环直连 sidecar，仅用于排查）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:2222/admin/api/overview
```

浏览器打开 `https://<域名>/agent_manager/`：

1. 页面能加载静态资源，大屏显示实时数据（不带页面口令时应看到鉴权提示或 401，带正确 `SCREEN_TOKEN` 后正常）；
2. 配置页请求 `/admin/api/config` 经 sidecar 转发成功，浏览器 Network 里**看不到** `X-Admin-Token`；
3. 若接入聊天控件，`wss://<域名>/llm/...` 能完成握手与流式消息。

## 6. 更新与常见问题

- 更新大屏：重新 `npm run build`，把 `dist/` 内容覆盖到 `deploy/agent_back/`；静态文件挂载即时生效，通常无需重启 Nginx。
- 修改 Nginx 配置或证书后：`docker compose restart nginx`，并检查 `docker compose logs --tail=100 nginx`。

| 现象 | 排查 |
|---|---|
| 大屏页面 404/资源 404 | 检查 `deploy/agent_back/index.html` 是否存在、是否以 `base: '/agent_manager/'` 构建、容器内 `/usr/share/nginx/html/agent_back/` 挂载是否正确 |
| `/admin/api/**` 返回 502 | 确认 `mcp-sidecar` 已启动，且 Nginx 容器在 `ai-agenic-network` 能访问 `mcp-sidecar:2222`；查看 `docker compose logs nginx` |
| `/admin/api/**` 返回 401 | 检查 `X-Screen-Token` 是否正确；`ADMIN_API_TOKEN` 在 agentic-app 与 sidecar 两侧是否一致 |
| WebSocket 握手 403/401 | 检查 Nginx `/llm/` 的 `Upgrade`/`Connection` 头；跨主机页面直连 sidecar 时才需要同步 `WS_ALLOWED_ORIGINS`；同源 HTTPS 反代通常不需要配 |
| HTTPS 无法启动 / 端口占用 | 检查 `deploy/nginx-ssl/` 下证书路径和私钥权限；释放宿主机 80/443 或修改 `NGINX_HTTP_PORT` / `NGINX_HTTPS_PORT` |

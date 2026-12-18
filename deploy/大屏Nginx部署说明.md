# 大屏 Nginx HTTPS 部署说明

本文说明 `frontend_projects/agent_back` 大屏如何通过宿主机 Nginx 提供 HTTPS，并反向代理到 `mcp-sidecar` 的 `127.0.0.1:2222`。Nginx 配置见 [`nginx-agent-back.conf`](nginx-agent-back.conf)。

## 1. 架构

```text
浏览器 HTTPS
  └─ https://<域名>/agent_manager/    → Nginx 静态托管 agent_back/dist
  └─ https://<域名>/admin/api/**      → Nginx → 127.0.0.1:2222（sidecar）→ agentic-app
  └─ https://<域名>/chat/sessions/**  → Nginx → 127.0.0.1:2222（sidecar）→ agentic-app
  └─ wss://<域名>/llm/**              → Nginx → 127.0.0.1:2222（sidecar）→ agentic-app
  └─ wss://<域名>/ws/scene            → Nginx → 127.0.0.1:2222（sidecar）
```

- `agentic-app` 的 8001 不发布到宿主机；Nginx 只代理到 sidecar 的 `127.0.0.1:2222`。
- `ADMIN_API_TOKEN` 由 sidecar 在服务端注入 `X-Admin-Token`，**不要写进前端，也不要写进 Nginx 配置**。
- 浏览器端页面口令：大屏/历史接口使用 `X-Screen-Token`，配置页写入使用 `X-Config-Token`，由浏览器请求携带。
- Nginx 终结 HTTPS；转发给 sidecar 的 HTTP 走宿主机回环，不需要 sidecar 自己配证书。

## 2. 构建大屏并放到宿主机

```bash
cd /Users/louisliu/dev/frontend_projects/agent_back

npm ci
npm run build
```

产物在 `dist/`。把 `dist/` 同步到 Nginx 机器，例如：

```bash
sudo mkdir -p /var/www/agent_back
sudo rsync -a --delete dist/ /var/www/agent_back/dist/
sudo chown -R www-data:www-data /var/www/agent_back/dist
```

`agent_back` 的 Vite `base` 是 `/agent_manager/`，因此 Nginx 静态 location 必须使用 `/agent_manager/`；产物使用 hash 路由，不需要为前端路由配置 history fallback（配置里的 `try_files` 只是兜底）。

## 3. 配置 HTTPS 证书和 Nginx

1. 准备证书文件，例如：
   - `/etc/nginx/ssl/fullchain.pem`
   - `/etc/nginx/ssl/privkey.pem`

2. 复制配置到 Nginx：

```bash
cd /Users/louisliu/dev/AI_projects/agentic-app/deploy
sudo cp nginx-agent-back.conf /etc/nginx/nginx.conf
```

如果宿主机已有自己的 `nginx.conf`，**不要直接覆盖**：只把配置中 `http {}` 内的两个 `map` 和 `server` 块合并到现有配置，避免出现重复的 `worker_processes` / `events` / `http`。

3. 按实际环境替换配置里的占位：

```text
your-domain.example.com                   实际域名
/etc/nginx/ssl/fullchain.pem              证书文件
/etc/nginx/ssl/privkey.pem                证书私钥
/var/www/agent_back/dist                  大屏 dist 目录
```

4. 校验并加载：

```bash
sudo nginx -t
sudo nginx -s reload
```

如果防火墙/安全组开放了 80/443，确认域名解析到 Nginx 主机。HTTP 80 会自动 301 到 HTTPS；使用了 ACME 自动续期时保留 `/.well-known/acme-challenge/`。

## 4. 部署前确认 sidecar

大屏接口全部经过 sidecar，所以先确保 `agentic-app/deploy` 下的 Compose 已启动：

```bash
cd /Users/louisliu/dev/AI_projects/agentic-app/deploy
docker compose ps
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:2222/admin/api/overview
```

- `2222` 只监听 `127.0.0.1`，Nginx 必须和 Compose 在同一台宿主机。
- 确认 `deploy/.env` 中 `ADMIN_API_TOKEN` 在 agentic-app 和 sidecar 两侧一致（Compose 会统一注入）；`SCREEN_TOKEN` / `CONFIG_TOKEN` 按需配置。
- 大屏页面在浏览器中使用的接口路径是同源相对路径 `/admin/api/**`，不需要再配置 `AGENT_API_TARGET`。

## 5. 验证

```bash
# 大屏页面
curl -I https://<域名>/agent_manager/
# 应返回 200，并加载 /agent_manager/assets/...

# 两个 WebSocket 入口的协议校验（没有 token 时应返回未授权，而不是连接被拒）
curl -i -N \
  -H "Connection: Upgrade" -H "Upgrade: websocket" \
  "https://<域名>/llm/chat?userId=test&sessionId=1"
```

浏览器打开 `https://<域名>/agent_manager/`：

1. 页面能加载静态资源，大屏显示实时数据（不带页面口令时应看到鉴权提示或 401，带正确 `SCREEN_TOKEN` 后正常）；
2. 配置页请求 `/admin/api/config` 经 sidecar 转发成功，浏览器 Network 里**看不到** `X-Admin-Token`；
3. 若接入聊天控件，`wss://<域名>/llm/...` 能完成握手与流式消息。

## 6. 常见问题

| 现象 | 排查 |
|---|---|
| 大屏页面 404/资源 404 | 检查 `agent_back` 是否确实以 `base: '/agent_manager/'` 构建，`alias` 是否指向包含 `index.html` 的 `dist` 目录，路径结尾是否有 `/` |
| `/admin/api/**` 返回 502 | sidecar 是否启动、`127.0.0.1:2222` 是否监听；Nginx 与 Compose 是否同机 |
| `/admin/api/**` 返回 401 | `X-Screen-Token` 是否正确；`ADMIN_API_TOKEN` 两侧是否一致 |
| WebSocket 握手 403/401 | 检查 Nginx `/llm/` 的 `Upgrade`/`Connection` 头；跨主机页面直连时同步 `WS_ALLOWED_ORIGINS`；同源 HTTPS 反代通常不需要配 |
| HTTPS 无法启动 | 检查证书路径、私钥权限、`nginx -t` 输出 |

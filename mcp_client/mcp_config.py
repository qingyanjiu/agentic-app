"""MCP 配置里地址的归一化。

单独一个小模块的原因：`agent/loop/runtime.py` 明确不想依赖
`mcp_client/mcp_loader.py`（后者顶部 import 了 langchain_mcp_adapters），
但两边都要做同一件"相对路径补全成完整地址"的事，所以抽到这里。

只依赖标准库。
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

_ABSOLUTE = re.compile(r"^https?://", re.IGNORECASE)

# 部署环境切换用：覆盖 yaml 里的 mcp_base_url
ENV_BASE_URL = "MCP_BASE_URL"

# /mcp/** 应用层鉴权（sidecar SEC-08）：缺失时 sidecar 会拒绝所有 MCP 请求
ENV_API_KEY = "MCP_API_KEY"

# MCP server 配置文件路径（相对项目根或绝对路径）；留空用 DEFAULT_SERVERS_FILE
ENV_SERVERS_FILE = "MCP_SERVERS_FILE"
DEFAULT_SERVERS_FILE = "config/mcp_servers.yaml"
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_url(base: str | None, url: str | None) -> str:
    """把一个 server 的 url 补成完整地址。

    三种写法都支持，老配置不用改：

        base = "http://10.204.146.44:2222/mcp"
          url: /personStatus        → http://10.204.146.44:2222/mcp/personStatus
          url: personStatus         → http://10.204.146.44:2222/mcp/personStatus
          url: http://10.0.0.9/x    → 原样返回（已经是绝对地址，忽略 base）

    base 为空时相对路径原样返回，交给调用方判断（比如报"缺少地址"）。
    """
    if not url:
        return url or ""
    if _ABSOLUTE.match(url):
        return url
    if not base:
        return url
    return f"{base.rstrip('/')}/{url.lstrip('/')}"


def apply_base_url(servers: dict, base: str | None) -> dict:
    """就地补全 mcp_servers 下所有条目的 url，返回同一个 dict。

    没有 base 或条目没有 url 时不动它——这样 `direct_client` 之类
    不靠 url 的条目也不受影响。
    """
    if not base or not isinstance(servers, dict):
        return servers
    for conf in servers.values():
        if isinstance(conf, dict) and conf.get("url"):
            conf["url"] = resolve_url(base, conf["url"])
    return servers


def is_sidecar_url(url: str, yaml_path: str | None = None) -> bool:
    """判断 URL 是否指向 sidecar（相对路径，或与 `MCP_BASE_URL`/yaml base 同源）。

    与 `apply_api_key` 用同一套判定：内部密钥和 `X-User-Token` 都只能发给 sidecar，
    不能发给外部 HTTP MCP。
    """
    conf = _load_config(yaml_path if yaml_path is not None else servers_file_path())
    base = resolve_base_url(conf.get("mcp_base_url"))
    return _points_to_sidecar(url, _origin(base))


def apply_api_key(servers: dict, base: str | None = None) -> dict:
    """给指向 sidecar 的 server 注入内部 API Key 请求头（SEC-08）。

    优先级：环境变量 `MCP_API_KEY`。空串按"未设置"处理，此时不注入，
    由 sidecar 侧返回 401（sidecar 未配置 key 时默认拒绝所有 MCP 请求）。

    只补 `Authorization`，不覆盖条目里已有的其它 header；如果条目自己写了
    `Authorization`，保留原值（便于单条 URL 走不同凭据）。

    **只注入 sidecar 自己的地址**：相对路径，或绝对地址与 `base`（`MCP_BASE_URL`）
    同源；外部 HTTP MCP（例如 `https://search.example/mcp`）不注入，要认证就在该条
    的 `headers` 里写清楚——内部共享 key 不能发给第三方主机。`base` 缺省时只认相对路径。

    注意：这段在去 langchain 时被误删过，后果是所有 MCP 请求都不带 key，
    sidecar 直接 401（日志：missing or invalid MCP API key）。
    """
    key = (os.getenv(ENV_API_KEY) or "").strip()
    if not key or not isinstance(servers, dict):
        return servers
    base_origin = _origin(base)
    for conf in servers.values():
        if not isinstance(conf, dict) or not conf.get("url"):
            continue
        if not _points_to_sidecar(conf["url"], base_origin):
            continue
        headers = dict(conf.get("headers") or {})
        headers.setdefault("Authorization", f"Bearer {key}")
        conf["headers"] = headers
    return servers


def _origin(url: str | None) -> str:
    """取 `scheme://host:port`（小写）；不是 http(s) 地址返回空串。"""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _points_to_sidecar(url: str, base_origin: str) -> bool:
    """相对路径由 `MCP_BASE_URL` 拼成 sidecar 地址；绝对地址要与 base 同源。"""
    if not _ABSOLUTE.match(url.strip()):
        return True
    return bool(base_origin) and _origin(url) == base_origin


def resolve_base_url(yaml_base: str | None) -> str | None:
    """决定最终的 base 地址：环境变量 `MCP_BASE_URL` 优先于 yaml 里的 `mcp_base_url`。

    各部署环境的 sidecar 地址不同，改环境变量就够了，不用动仓库里的 yaml。
    空串按"未设置"处理——compose 的 `${VAR:-}` 会传空串，不能让它把 yaml 冲掉。
    """
    env = (os.getenv(ENV_BASE_URL) or "").strip()
    if env:
        return env.rstrip("/")
    return (yaml_base or "").strip().rstrip("/") or None


def servers_file_path() -> str:
    """MCP server 配置文件路径：`MCP_SERVERS_FILE` 指定，否则 `config/mcp_servers.yaml`（相对项目根）。"""
    raw = (os.getenv(ENV_SERVERS_FILE) or "").strip()
    path = raw or DEFAULT_SERVERS_FILE
    if os.path.isabs(path):
        return path
    return os.path.join(_PROJECT_ROOT, path)


def load_servers(yaml_path: str | None = None) -> dict:
    """读 MCP 配置并返回补全过 url 的 mcp_servers 段。

    配置来源优先级：运行时配置/环境变量 `MCP_SERVERS_JSON`（数据库配置会回写到环境变量）
    > `MCP_SERVERS_FILE` 指定的 yaml（默认 `config/mcp_servers.yaml`）。JSON 形状与 yaml 一致：
    `{"mcp_base_url": "...", "mcp_servers": {...}}`。
    base 地址来源：`MCP_BASE_URL`（运行时配置/环境变量）> 配置顶层 `mcp_base_url`。
    url 已经是完整 http(s) 地址的条目不参与补全，老配置不受影响；其中只有与 base 同源的
    条目会注入内部 `MCP_API_KEY`（见 `apply_api_key`）。
    """
    conf = _load_config(yaml_path if yaml_path is not None else servers_file_path())
    servers = conf.get("mcp_servers", {}) or {}
    base = resolve_base_url(conf.get("mcp_base_url"))
    return apply_api_key(apply_base_url(servers, base), base)


def _load_config(yaml_path: str) -> dict:
    """优先读 `MCP_SERVERS_JSON`（数据库配置），为空再读 yaml 文件。"""
    raw_json = (os.getenv("MCP_SERVERS_JSON") or "").strip()
    if raw_json:
        import json

        try:
            conf = json.loads(raw_json)
        except ValueError as exc:
            raise ValueError(f"MCP_SERVERS_JSON 不是合法 JSON: {exc}") from exc
        if not isinstance(conf, dict):
            raise ValueError("MCP_SERVERS_JSON 必须是 JSON 对象")
        servers = conf.get("mcp_servers")
        if servers is not None and not isinstance(servers, dict):
            raise ValueError("MCP_SERVERS_JSON 的 mcp_servers 必须是对象")
        return conf

    import yaml

    with open(yaml_path, encoding="utf-8") as handle:
        conf = yaml.safe_load(handle) or {}
    if not isinstance(conf, dict):
        raise ValueError(f"{yaml_path} 内容必须是对象")
    return conf

"""MCP 接入层（官方 SDK）的离线测试。

不连真实 sidecar：用假 session 注入缓存，验证文本提取、错误语义和重连一次。
"""
import asyncio
from types import SimpleNamespace as NS

import pytest

from agent.loop.runtime import McpToolbox, extract_text


class _FakeSession:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments))
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def list_tools(self):
        return NS(tools=[NS(name="t1", description="demo")])


def test_extract_text_handles_sdk_result():
    result = NS(content=[NS(text="第一段"), NS(text="第二段")])
    assert extract_text(result) == "第一段\n第二段"


def test_extract_text_handles_dict_and_list_and_str():
    assert extract_text({"content": [{"type": "text", "text": "hi"}]}) == "hi"
    assert extract_text([{"type": "text", "text": "hi"}]) == "hi"
    assert extract_text("plain") == "plain"


def test_call_returns_text():
    box = McpToolbox()
    box._sessions[("s", "")] = _FakeSession([NS(content=[NS(text="ok")])])

    assert asyncio.run(box.call("s", "t1", {"a": 1})) == "ok"


def test_call_raises_on_is_error():
    box = McpToolbox()
    box._sessions[("s", "")] = _FakeSession([NS(content=[NS(text="boom")], isError=True)])

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(box.call("s", "t1", {}))


def test_call_reconnects_once_on_transport_failure():
    box = McpToolbox()
    broken = _FakeSession([RuntimeError("connection lost")])
    healthy = _FakeSession([NS(content=[NS(text="recovered")])])
    box._sessions[("s", "")] = broken

    async def fake_connect(server: str, token: str):
        box._sessions[(server, token)] = healthy
        return healthy

    box._connect = fake_connect  # type: ignore[method-assign]

    assert asyncio.run(box.call("s", "t1", {})) == "recovered"
    assert len(broken.calls) == 1
    assert len(healthy.calls) == 1


def test_tools_for_returns_name_description_map():
    box = McpToolbox()
    box._sessions[("s", "")] = _FakeSession([])

    mapping = asyncio.run(box.tools_for("s"))

    assert mapping == {"t1": "demo"}


def test_sessions_are_cached_per_user_token():
    from utils.user_token import reset_user_token, set_user_token

    box = McpToolbox()
    created = []

    async def fake_connect(server: str, token: str):
        session = _FakeSession([])
        created.append((server, token))
        box._sessions[(server, token)] = session
        return session

    box._connect = fake_connect  # type: ignore[method-assign]

    async def scenario():
        first = set_user_token("token-a")
        try:
            session_a = await box._session_for("s")
        finally:
            reset_user_token(first)
        second = set_user_token("token-b")
        try:
            session_b = await box._session_for("s")
        finally:
            reset_user_token(second)
        third = set_user_token("token-a")
        try:
            again_a = await box._session_for("s")
        finally:
            reset_user_token(third)
        return session_a, session_b, again_a

    session_a, session_b, again_a = asyncio.run(scenario())
    assert session_a is again_a
    assert session_a is not session_b
    assert created == [("s", "token-a"), ("s", "token-b")]


def test_connect_passes_user_token_header(monkeypatch):
    import agent.loop.runtime as runtime

    captured = []

    class _StreamCtx:
        async def __aenter__(self):
            return (None, None, None)

        async def __aexit__(self, *args):
            return False

    class _SessionWithInit:
        async def initialize(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    def fake_streamable(url, headers=None, timeout=None):
        captured.append({"url": url, "headers": headers, "timeout": timeout})
        return _StreamCtx()

    monkeypatch.setattr(runtime, "streamablehttp_client", fake_streamable)
    monkeypatch.setattr(runtime, "ClientSession", lambda read, write: _SessionWithInit())
    monkeypatch.setattr(runtime, "is_sidecar_url", lambda url, yaml_path=None: "sidecar" in url)
    box = McpToolbox()

    def fake_server_config(server: str):
        host = "sidecar" if server == "s" else "external"
        return {
            "url": f"http://{host}:2223/mcp/{server}",
            "headers": {"Authorization": "Bearer mcp-key"},
        }

    box._server_config = fake_server_config  # type: ignore[method-assign]

    asyncio.run(box._connect("s", "user-token-1"))
    asyncio.run(box._connect("s", ""))
    asyncio.run(box._connect("ext", "user-token-1"))

    assert captured[0]["headers"] == {
        "Authorization": "Bearer mcp-key",
        "X-User-Token": "user-token-1",
    }
    assert captured[1]["headers"] == {"Authorization": "Bearer mcp-key"}
    # 外部 HTTP MCP 不能收到用户令牌
    assert captured[2]["headers"] == {"Authorization": "Bearer mcp-key"}

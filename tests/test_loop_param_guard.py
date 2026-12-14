"""T11：MCP 参数白名单与漂移检测。

三层保护，各测各的：

1. 显式域：`tool_schema()` 声明 `additionalProperties=False`，未知参数由
   `validate_args` 拦下，作为错误回给模型让它自己改；
2. discover 动态工具：参数表沿用 MCP 的 `inputSchema`，原来没声明闭包，
   模型多传的键会被 Java 静默忽略 —— 现在也闭掉；
3. runtime：下发前比对 Java 的 `inputSchema.properties`，本地拼错的参数名
   只打 WARNING，**不改 payload**（Java 可能用 `@JsonProperty` 别名，直接拦截会误杀）。
"""
import asyncio

from agent.loop.discover import build_spec, discover_domains
from agent.loop.runtime import McpToolbox
from agent.loop.types import tool_schema
from agent.loop.validate import validate_args


class _FakeTool:
    def __init__(self, name, schema):
        self.name = name
        self.description = "d"
        self.inputSchema = schema


# ---------------- 1. 显式域：schema 闭包 + validate_args ----------------

def test_tool_schema_rejects_unknown_param():
    schema = tool_schema({"query": {"type": "string"}}, ["query"])
    assert schema["additionalProperties"] is False
    assert validate_args(schema, {"query": "5楼有哪些设备"}) == []

    errors = validate_args(schema, {"query": "x", "sync_source": "3"})
    assert errors, "多传的参数必须报错，否则会被 Java 静默忽略"
    assert "不认识的参数 sync_source" in errors[0]


# ---------------- 2. discover 动态工具 ----------------

def test_discover_spec_closes_extra_props():
    spec = build_spec(
        "dev",
        _FakeTool("dev:listDevice", {"type": "object", "properties": {"a": {"type": "string"}}}),
        None,
    )
    assert spec.parameters["additionalProperties"] is False
    assert validate_args(spec.parameters, {"a": "x"}) == []
    assert "不认识的参数 b" in validate_args(spec.parameters, {"a": "x", "b": 1})[0]


def test_discover_spec_keeps_mcp_declared_close():
    """MCP 自己已经声明的不覆盖：它说允许额外参数就保持允许。"""
    spec = build_spec(
        "dev",
        _FakeTool("dev:t", {"properties": {}, "additionalProperties": True}),
        None,
    )
    assert spec.parameters["additionalProperties"] is True


# ---------------- 3. runtime：漂移只告警 ----------------

def _box_with_schema(monkeypatch, schema):
    box = McpToolbox()

    async def fake_tool_schemas(server):
        return [_FakeTool("dev:op", schema)]

    monkeypatch.setattr(box, "tool_schemas", fake_tool_schemas)
    return box


def test_java_param_names_not_cached_on_failure(monkeypatch):
    """探测失败不能缓存：缓存了会永久跳过校验。"""
    box = McpToolbox()
    calls = []

    async def boom(server):
        calls.append(server)
        raise RuntimeError("mcp down")

    monkeypatch.setattr(box, "tool_schemas", boom)
    assert asyncio.run(box.java_param_names("dev", "x")) is None
    assert asyncio.run(box.java_param_names("dev", "x")) is None
    assert len(calls) == 2


def test_java_param_names_cached_on_success(monkeypatch):
    box = _box_with_schema(monkeypatch, {"properties": {"syncSource": {"type": "string"}}})
    assert asyncio.run(box.java_param_names("dev", "dev:op")) == {"syncSource"}
    # 第二次直接命中缓存（换掉 tool_schemas 也不会再问）
    monkeypatch.setattr(box, "tool_schemas", None)
    assert asyncio.run(box.java_param_names("dev", "dev:op")) == {"syncSource"}


def test_warn_unknown_params_logs_but_keeps_payload(monkeypatch, caplog):
    box = _box_with_schema(monkeypatch, {"properties": {"syncSource": {"type": "string"}}})
    payload = {"syncSource": "3", "sync_source": "3"}

    with caplog.at_level("WARNING"):
        asyncio.run(box._warn_unknown_params("dev", "dev:op", payload))

    assert payload == {"syncSource": "3", "sync_source": "3"}, "payload 不能被改"
    assert "不接受参数 ['sync_source']" in caplog.text
    assert "syncSource" in caplog.text, "告警要带上 Java 声明的参数名"


def test_warn_unknown_params_silent_when_clean(monkeypatch, caplog):
    box = _box_with_schema(monkeypatch, {"properties": {"syncSource": {"type": "string"}}})
    with caplog.at_level("WARNING"):
        asyncio.run(box._warn_unknown_params("dev", "dev:op", {"syncSource": "3"}))
    assert "不接受参数" not in caplog.text


def test_warn_unknown_params_skips_empty_payload(monkeypatch, caplog):
    """无参调用是常态（如 listDeviceOnly），不该为此去探测 schema。"""
    box = McpToolbox()
    called = []

    async def fake_tool_schemas(server):
        called.append(server)
        return []

    monkeypatch.setattr(box, "tool_schemas", fake_tool_schemas)
    with caplog.at_level("WARNING"):
        asyncio.run(box._warn_unknown_params("dev", "dev:op", {}))
    assert called == []


# ---------------- 4. 启动自检：显式域声明的工具是否真实存在 ----------------

def _discover_box(monkeypatch, tool_names):
    box = McpToolbox()

    async def fake_tool_schemas(server):
        return [_FakeTool(name, {"properties": {}}) for name in tool_names]

    monkeypatch.setattr(box, "tool_schemas", fake_tool_schemas)
    return box


def test_selfcheck_reports_missing_declared_tool(monkeypatch, caplog):
    """本地声明的工具名在 MCP 侧不存在 → 启动就报 ERROR，不用等调用失败。"""
    box = _discover_box(monkeypatch, ["device_query:listDeviceOnly"])
    known = {
        ("devicequery", "device_query:listDeviceOnly"),
        ("devicequery", "device_query:renamed"),
    }

    with caplog.at_level("ERROR"):
        asyncio.run(discover_domains(box, known, servers=("devicequery",)))

    assert "缺少显式域声明的工具 ['device_query:renamed']" in caplog.text


def test_selfcheck_passes_when_all_declared_exist(monkeypatch, caplog):
    box = _discover_box(monkeypatch, ["device_query:listDeviceOnly"])
    known = {("devicequery", "device_query:listDeviceOnly")}

    with caplog.at_level("INFO"):
        asyncio.run(discover_domains(box, known, servers=("devicequery",)))

    assert "工具全部存在" in caplog.text
    assert "缺少显式域声明的工具" not in caplog.text

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A 组集成自检：对话历史落库 / 会话标题 / 追问态落盘 / 鉴权。

起点：`chat_history.db` 已清空（或已删），agent 在 8001 上跑着。

用法（仓库根目录）：

    python3 scripts/it_history.py db        # 不连服务：A1 表结构（chat_sessions + title）
    python3 scripts/it_history.py chat      # 需要服务：A3/A4/A6/A7a/A8/A9
    # ---- 重启服务 ----
    python3 scripts/it_history.py resume    # A7b：重启后接上追问
    python3 scripts/it_history.py all       # db + chat（不含 resume）

A2/A5/A10 要改 .env 或看启动日志，脚本不碰，单独手工做（输出里有提示）。
退出码：0 = 全部 PASS/SKIP，1 = 有 FAIL。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / ".it_history_state.json"

sys.path.insert(0, str(ROOT))  # 让 `from db import database` 可导入

from db import database  # noqa: E402
from sqlalchemy import inspect, text  # noqa: E402

# A7 用的问法：实测命中 L1 device_query__detail 且 missing=[device_keyword] → 追问
ASK_QUERY = "查一下这台设备的详情"
ASK_REPLY = "CY-HIK-JK-001"

_results: list[tuple[str, str, str, str]] = []  # (id, name, status, detail)


def rec(tid: str, name: str, status: str, detail: str = "") -> None:
    _results.append((tid, name, status, detail))
    print(f"[{status:<4}] {tid} {name}" + (f"  —  {detail}" if detail else ""))


def pass_(tid: str, name: str, detail: str = "") -> None:
    rec(tid, name, "PASS", detail)


def fail(tid: str, name: str, detail: str = "") -> None:
    rec(tid, name, "FAIL", detail)


def skip(tid: str, name: str, detail: str = "") -> None:
    rec(tid, name, "SKIP", detail)


# --------------------------------------------------------------------------
# DB
# --------------------------------------------------------------------------
def _chat_path(db_path: Path) -> str:
    """SQLite 下的库文件路径；MySQL 后端忽略它（只当 engine 缓存键）。"""
    return str(db_path)


def _engine(db_path: Path):
    """按 `MEMORY_DB_BACKEND` 取引擎 —— 脚本所有查询都走这里，不直接碰 sqlite3。"""
    return database.get_engine(database.KIND_CHAT, _chat_path(db_path))


def _q(db_path: Path, sql: str, params: dict | None = None) -> list[tuple]:
    """执行一条 SQL（SQLAlchemy text，`:name` 占位符），后端由配置决定。"""
    with database.session_scope(database.KIND_CHAT, _chat_path(db_path)) as sess:
        rows = sess.execute(text(sql), params or {}).fetchall()
    return [tuple(r) for r in rows]


def _tables(db_path: Path) -> list[str]:
    return list(inspect(_engine(db_path)).get_table_names())


def _columns(db_path: Path, table: str) -> list[str]:
    return [c["name"] for c in inspect(_engine(db_path)).get_columns(table)]


# --------------------------------------------------------------------------
# WS / HTTP
# --------------------------------------------------------------------------
async def _drain(ws, timeout: float):
    events = []
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout)
        payload = json.loads(raw)
        if payload.get("status") == "done":
            return events, payload
        events.append(payload)


def _summarize(events) -> tuple[str, str]:
    parts, ask_q, err = [], "", ""
    for ev in events:
        if ev.get("event") != "custom":
            continue
        data = ev.get("data") or {}
        kind = data.get("type")
        if kind == "answer":
            parts.append(data.get("content") or "")
        elif kind == "ask":
            ask_q = data.get("question") or ""
        elif kind == "error":
            err = data.get("content") or ""
    if err:
        return "error", err
    if parts:
        return "answer", "".join(parts)
    if ask_q:
        return "ask", ask_q
    return "none", ""


async def _ask(ws, query: str, timeout: float) -> tuple[str, str]:
    await ws.send(json.dumps({"query": query, "mode": "loop"}, ensure_ascii=False))
    events, _done = await _drain(ws, timeout)
    return _summarize(events)


def _http(url: str, headers: dict | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read(300).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(300).decode("utf-8", "replace")
    except Exception as exc:  # 连不上
        return 0, f"{type(exc).__name__}: {exc}"


def _screen_token() -> str:
    """从环境变量或 .env 拿 SCREEN_TOKEN（读不到返回空）。"""
    token = (os.getenv("SCREEN_TOKEN") or "").strip()
    if token:
        return token
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*SCREEN_TOKEN\s*=\s*(.+?)\s*$", line)
            if m:
                return m.group(1).strip().strip("'\"")
    return ""


# --------------------------------------------------------------------------
# 阶段
# --------------------------------------------------------------------------
def stage_db(db: Path) -> None:
    backend = database.backend()
    if backend == "sqlite" and not db.exists():
        fail("A1", "chat_sessions 表（含 title）", f"{db.name} 不存在 —— 先起服务，它会自动建库")
        return
    try:
        tables = _tables(db)
    except Exception as exc:  # MySQL URL 没配 / 连不上
        fail("A1", "chat_sessions 表（含 title）", f"后端={backend} 连不上: {type(exc).__name__}: {exc}")
        return
    if "chat_sessions" not in tables:
        fail("A1", "chat_sessions 表（含 title）", f"后端={backend} 表不存在，现有: {tables}")
        return
    cols = _columns(db, "chat_sessions")
    if "title" in cols:
        pass_("A1", "chat_sessions 表（含 title）", f"后端={backend} 列: {cols}")
    else:
        fail("A1", "chat_sessions 表（含 title）", f"后端={backend} 没有 title 列，现有: {cols}")


async def stage_chat(db: Path, host: str, port: int, user: str, timeout: float) -> None:
    base = f"ws://{host}:{port}/chat/{user}/"
    http_base = f"http://{host}:{port}"

    # ---- A3：一轮对话落库 ----
    sid = "it3_" + uuid.uuid4().hex[:6]
    try:
        async with websockets.connect(base + sid, max_size=None, ping_interval=None) as ws:
            kind, text = await _ask(ws, "园区有多少人", timeout)
    except Exception as exc:
        fail("A3", "一轮对话落库", f"WS 失败: {type(exc).__name__}: {exc}")
        return
    n = _q(db, "select count(*) from chat_messages where session_id = :sid", {"sid": sid})[0][0]
    if kind == "answer" and n >= 2:
        pass_("A3", "一轮对话落库", f"{n} 条")
    else:
        fail("A3", "一轮对话落库", f"kind={kind} 库内={n} 条  reply={text[:60]!r}")

    # ---- A4：历史满 24 条之后仍落库（2b3daa1 修的） ----
    sid4 = "it4_" + uuid.uuid4().hex[:6]
    rounds = 15
    kinds: list[str] = []
    try:
        async with websockets.connect(base + sid4, max_size=None, ping_interval=None) as ws:
            for _ in range(rounds):
                kind, _text = await _ask(ws, "园区有多少人", timeout)
                kinds.append(kind)
    except Exception as exc:
        fail("A4", "历史满 24 条后仍落库", f"WS 失败: {type(exc).__name__}: {exc}")
    else:
        n4 = _q(db, "select count(*) from chat_messages where session_id = :sid", {"sid": sid4})[0][0]
        expected = rounds * 2
        if n4 >= expected - 2 and n4 >= 26:
            pass_("A4", "历史满 24 条后仍落库", f"{rounds} 轮 → {n4} 条（期望 {expected}）")
        else:
            fail("A4", "历史满 24 条后仍落库",
                 f"{rounds} 轮 → 只有 {n4} 条（期望 {expected}）；kind 统计: {kinds[:5]}…{kinds[-3:]}")

    # ---- A6：标题 ----
    sid6 = "it6_" + uuid.uuid4().hex[:6]
    try:
        async with websockets.connect(base + sid6, max_size=None, ping_interval=None) as ws:
            await _ask(ws, "帮我查一下 5 楼有哪些监控设备", timeout)
            await _ask(ws, "那 6 楼呢", timeout)
    except Exception as exc:
        fail("A6", "标题生成", f"WS 失败: {type(exc).__name__}: {exc}")
    else:
        rows = _q(db, "select title from chat_sessions where session_id = :sid", {"sid": sid6})
        title = rows[0][0] if rows else None
        if title == "5 楼有哪些监控设备":
            pass_("A6", "标题生成", f"title={title!r}（第二轮后未变）")
        else:
            fail("A6", "标题生成", f"title={title!r}，期望 '5 楼有哪些监控设备'")

    # ---- A7a：触发追问并落 pending ----
    sid7 = "it7_" + uuid.uuid4().hex[:6]
    try:
        async with websockets.connect(base + sid7, max_size=None, ping_interval=None) as ws:
            kind, text = await _ask(ws, ASK_QUERY, timeout)
    except Exception as exc:
        fail("A7a", "追问态写入 pending", f"WS 失败: {type(exc).__name__}: {exc}")
    else:
        rows = _q(db, "select pending from chat_sessions where session_id = :sid", {"sid": sid7})
        pending = rows[0][0] if rows else None
        if kind == "ask" and pending:
            STATE_FILE.write_text(
                json.dumps({"user": user, "session": sid7}), encoding="utf-8"
            )
            pass_("A7a", "追问态写入 pending", f"ask={text[:40]!r} pending={pending[:60]}…")
        else:
            fail("A7a", "追问态写入 pending", f"kind={kind} pending={pending!r} reply={text[:60]!r}")

    # ---- A8 / A9：只读历史接口的鉴权 ----
    url = f"{http_base}/chat/sessions/{user}/{sid}/messages?limit=5"
    code, _body = _http(url)
    if code == 401:
        pass_("A8", "无口令 → 401")
    elif code == 404:
        fail("A8", "无口令 → 401", "404 = 路由没挂上（CHAT_READ_API 没生效）")
    else:
        fail("A8", "无口令 → 401", f"实际 {code}（若 SCREEN_TOKEN 未配则本来就是 200）")

    token = _screen_token()
    if not token:
        skip("A9", "带口令 → 200", "环境变量/.env 里没有 SCREEN_TOKEN")
    else:
        code2, body = _http(url, {"X-Screen-Token": token})
        if code2 == 200 and '"messages"' in body:
            pass_("A9", "带口令 → 200", body[:60].replace("\n", " "))
        else:
            fail("A9", "带口令 → 200", f"实际 {code2} body={body[:80]!r}")


async def stage_resume(db: Path, host: str, port: int, timeout: float) -> None:
    if not STATE_FILE.exists():
        fail("A7b", "重启后接上追问", "找不到 .it_history_state.json —— 先跑 chat 阶段")
        return
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    user, sid = state["user"], state["session"]
    url = f"ws://{host}:{port}/chat/{user}/{sid}"
    try:
        async with websockets.connect(url, max_size=None, ping_interval=None) as ws:
            kind, text = await _ask(ws, ASK_REPLY, timeout)
    except Exception as exc:
        fail("A7b", "重启后接上追问", f"WS 失败: {type(exc).__name__}: {exc}")
        return
    rows = _q(db, "select pending from chat_sessions where session_id = :sid", {"sid": sid})
    pending = rows[0][0] if rows else "?"
    if kind == "answer":
        pass_("A7b", "重启后接上追问", f"answer={text[:60]!r} pending_after={pending!r}")
    else:
        fail("A7b", "重启后接上追问",
             f"kind={kind}（期望 answer）pending={pending!r} reply={text[:60]!r}")


# --------------------------------------------------------------------------
def summarize() -> int:
    failed = [r for r in _results if r[2] == "FAIL"]
    print("\n" + "=" * 60)
    print(f"通过 {len([r for r in _results if r[2] == 'PASS'])} / 失败 {len(failed)}"
          f" / 跳过 {len([r for r in _results if r[2] == 'SKIP'])}")
    if failed:
        print("失败项：")
        for tid, name, _status, detail in failed:
            print(f"  - {tid} {name}: {detail}")
    print("提示：A2（老库补列）/ A5（失败轮不落库）/ A10（AGENT_MODE 日志）"
          "需要改 .env 或看启动日志，脚本不碰，手工做。")
    return 1 if failed else 0


def _load_env_defaults() -> None:
    """把 .env 里的后端配置补进 os.environ（不覆盖已有环境变量）。"""
    env = ROOT / ".env"
    if not env.exists():
        return
    want = ("MEMORY_DB_BACKEND", "MEMORY_STORE_URL_MYSQL", "CHAT_DB_PATH")
    for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^\s*([A-Z_]+)\s*=\s*(.*?)\s*$", line)
        if not m or m.group(1) not in want:
            continue
        value = m.group(2).strip().strip("'\"")
        if value:
            os.environ.setdefault(m.group(1), value)


def main() -> int:
    ap = argparse.ArgumentParser(description="A 组集成自检（历史落库/标题/追问态/鉴权）")
    ap.add_argument("stage", nargs="?", default="all",
                    choices=["db", "chat", "resume", "all"])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--user", default="it")
    ap.add_argument("--db", default=str(ROOT / "chat_history.db"),
                    help="SQLite 库文件（MySQL 后端下忽略）")
    ap.add_argument("--timeout", type=float, default=90.0)
    args = ap.parse_args()
    db = Path(args.db)

    _load_env_defaults()
    backend = database.backend()
    if backend == "sqlite":
        os.environ["CHAT_DB_PATH"] = str(db)
        print(f"后端: sqlite  库: {db}")
    else:
        print(f"后端: {backend}（--db 忽略）")

    if args.stage in ("db", "all"):
        stage_db(db)
        if args.stage == "all" and any(r[0] == "A1" and r[2] == "FAIL" for r in _results):
            print("A1 失败 → 跳过 chat 阶段（先把库/连接弄好）")
            return summarize()
    if args.stage in ("chat", "all"):
        asyncio.run(stage_chat(db, args.host, args.port, args.user, args.timeout))
    if args.stage == "resume":
        asyncio.run(stage_resume(db, args.host, args.port, args.timeout))
    return summarize()


if __name__ == "__main__":
    sys.exit(main())

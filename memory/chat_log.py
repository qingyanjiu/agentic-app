# memory/chat_log.py
"""
聊天记录落 JSONL：一行一轮，按天分文件。

与 memory_store.json 的区别：
- memory_store.json 是给 LLM 装上下文的，每轮覆盖，只保留窗口内的消息；
- 这里是 append-only 的业务档案，用于保留记录、后续做用户画像/统计分析。

写入策略：
- 只在一轮的边界写（下一条 query 到达时，或连接断开时），不在流式 token 里写；
- 一行一个完整 turn，JSON 本身会把换行转义，所以物理上严格一行一条。
"""
import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

_LOG_DIR = Path("logs/chat")
_LOCK = threading.Lock()


def _log_path() -> Path:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    return _LOG_DIR / f"{datetime.now():%Y-%m-%d}.jsonl"


def append_turn(record: dict) -> None:
    """追加一轮记录。写入失败只吞掉异常，不能影响正常问答。"""
    line = json.dumps(record, ensure_ascii=False)
    try:
        with _LOCK:  # 单进程内串行写，避免多协程交错
            with open(_log_path(), "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        import logging
        logging.getLogger(__name__).warning("聊天记录写入 JSONL 失败", exc_info=True)


class ChatTurnRecorder:
    """包在 WebSocket 外面，收集一轮问答后落盘。

    只覆写 send_text / close，其余属性（receive_text、client_state 等）
    通过 __getattr__ 原样转发给真实 websocket，所以原有代码无需改动。
    """

    def __init__(self, ws, user_id: str, session_id: str):
        self._ws = ws
        self.user_id = user_id
        self.session_id = str(session_id)
        self._turn = None
        self._t0 = 0.0

    def __getattr__(self, name):
        return getattr(self._ws, name)

    # ---------------- websocket 代理 ----------------
    async def send_text(self, text: str):
        # 先发给前端，再记录，记录本身不能拖慢用户
        await self._ws.send_text(text)
        self._collect(text)

    async def close(self, *args, **kwargs):
        self.flush()
        return await self._ws.close(*args, **kwargs)

    # ---------------- 一轮的边界 ----------------
    def begin(self, query: str, payload: dict | None = None):
        """开始新一轮。上一轮如果还没落盘（例如走了 continue 分支），先写掉。"""
        self.flush()
        self._t0 = time.monotonic()
        self._turn = {
            "schema": 1,
            "turn_id": uuid.uuid4().hex,
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "user_id": self.user_id,
            "session_id": self.session_id,
            "mode": (payload or {}).get("mode") or "agent",
            "intent": None,
            "query": query,
            "image_url": (payload or {}).get("image_url") or None,
            "answer": "",
            "asks": [],
            "errors": [],
        }

    def set_intent(self, intent: str | None):
        """补充本轮意图，供画像/统计按模块聚合。"""
        if self._turn is not None:
            self._turn["intent"] = intent

    def _collect(self, text: str):
        """从下发给前端的事件里提取答案/追问/错误，其余事件忽略。"""
        if self._turn is None:
            return
        try:
            obj = json.loads(text)
        except (TypeError, ValueError):
            return
        if not isinstance(obj, dict):
            return
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        typ = data.get("type")
        if typ == "answer":
            self._turn["answer"] += data.get("content") or ""
        elif typ == "ask":
            self._turn["asks"].append(data.get("question") or "")
        elif typ == "error" or obj.get("error"):
            self._turn["errors"].append(
                data.get("content") or obj.get("error") or obj.get("message") or ""
            )

    def flush(self):
        """把当前轮写入 JSONL。纯场景动作/状态事件（无文本）不记录。"""
        turn, self._turn = self._turn, None
        if not turn:
            return
        if not turn["answer"] and not turn["asks"] and not turn["errors"]:
            return
        turn["latency_ms"] = int((time.monotonic() - self._t0) * 1000)
        append_turn(turn)

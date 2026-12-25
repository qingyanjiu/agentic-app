"""对话历史持久化（SQLite / MySQL 双后端，走 `db/` 那层）。

## 为什么先落盘

现状是**单实例部署**（容器里一个 uvicorn），先要的是"重启不失忆"，
而不是"多副本共享"。SQLite 是标准库、无外部服务、单文件可备份，正好够用；
需要多副本或统一运维时把 `MEMORY_DB_BACKEND` 切成 `mysql`，
表结构与 SQL 都是同一份（见 `db/models.py`、`db/database.py`）。

`agent/loop/ws_bridge.py` 只依赖下面 `get_store()` 返回对象上的几个方法，
不关心底层是哪种库。

## 存什么

只存**给模型的对话历史**（user / assistant 纯文本，和 `Session.history` 同构）：

| 列 | 说明 |
|---|---|
| `user_id` / `session_id` | 会话键，与 WS 路径里的 `{user_id}/{session_id}` 一致 |
| `role` | `user` / `assistant` |
| `content` | 消息正文 |
| `created_at` | unix 时间戳，用于过期清理 |

追问态落 `chat_sessions.pending`（JSON 文本，见 `db/models.py` 的 `ChatSession`），
每轮结束覆盖写一行。场景链路自己的 `IntentState.slots`
（`memory/session_state.py`，handoff 出去的旧状态机）仍是纯内存 TTLCache，不落库。

## 环境变量

| 变量 | 作用 | 默认 |
|---|---|---|
| `MEMORY_DB_BACKEND` | `sqlite` / `mysql`，全局持久化后端 | `sqlite` |
| `CHAT_DB_PATH` | SQLite 文件路径；`:memory:` = 不落盘（进程内临时库，重启即丢） | `<项目根>/chat_history.db` |
| `CHAT_RETENTION_DAYS` | 超过多少天的消息会被清掉（每天首次取用 store 时清理一次）；`0` = 不清理 | `30` |
| `CHAT_HISTORY_MESSAGES` | 重启后还原并喂给模型的**消息条数**上限（1 轮 = 2 条） | `24` |

空字符串按"未设置"处理（compose 的 `${VAR:-}` 会传空串），与 `models/llm.py` 一致。
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import date
from typing import Optional

from sqlalchemy import delete, func, select

from db import database
from db.models import ChatMessage, ChatSession

logger = logging.getLogger(__name__)

# 项目根目录（本文件在 <root>/memory/ 下）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB_PATH = os.path.join(_ROOT, "chat_history.db")

DEFAULT_RETENTION_DAYS = 30
# 还原并喂给模型的条数上限（约等于轮数 × 2）；与 Session.max_history 对齐
DEFAULT_HISTORY_MESSAGES = 24

# 失败/超时/不可用类兜底回答的特征词：这些回答写进历史会污染后续轮次
# （模型会照抄失败话术、不调工具），所以既不写盘，读历史时也过滤掉。
_FAILURE_REPLY_HINTS = (
    "服务异常",
    "服务访问异常",
    "连接异常",
    "访问异常",
    "服务不可用",
    "服务连接失败",
    "服务连接超时",
    "查询超时",
    "接口超时",
    "请求超时",
    "暂时无法获取",
    "暂时无法查询",
    "模型调用失败",
    "智能体执行失败",
    "智能体服务调用失败",
    "执行被中断",
)


def is_failure_reply(text: str) -> bool:
    """判断一条助手回答是否是失败/超时/不可用类兜底话术。"""
    content = (text or "").strip()
    if not content:
        return False
    return any(hint in content for hint in _FAILURE_REPLY_HINTS)


def _env(name: str) -> str:
    """读环境变量并去空白；空串视为未设置。"""
    return (os.getenv(name) or "").strip()


def resolve_db_path(path: Optional[str] = None) -> str:
    """决定数据库文件路径：显式入参 > 环境变量 > 项目根默认值。

    MySQL 后端下这个路径只用于日志与 engine 缓存键，不参与连接。
    """
    return (path or "").strip() or _env("CHAT_DB_PATH") or DEFAULT_DB_PATH


def _resolve_retention_days() -> int:
    raw = _env("CHAT_RETENTION_DAYS")
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("[chat-store] CHAT_RETENTION_DAYS=%r 不是整数，按默认 %s 天",
                       raw, DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS


def _resolve_history_messages() -> int:
    """还原/喂给模型的条数上限：CHAT_HISTORY_MESSAGES，默认 24（≈12 轮）。"""
    raw = _env("CHAT_HISTORY_MESSAGES")
    if not raw:
        return DEFAULT_HISTORY_MESSAGES
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("[chat-store] CHAT_HISTORY_MESSAGES=%r 不是整数，按默认 %s 条",
                       raw, DEFAULT_HISTORY_MESSAGES)
        return DEFAULT_HISTORY_MESSAGES


# ============================================================
# 会话标题（T21 的 first_message 档）：从首条 user 消息派生
# ============================================================
TITLE_MAX_CHARS = 20
# 常见口语前缀；长的排前面（"请帮我" 要在 "请" 之前命中）
_TITLE_PREFIXES = (
    "请帮我", "帮我查一下", "请问一下", "帮我", "帮忙", "请问", "麻烦",
    "我想知道", "我想问", "查一下", "查询一下", "查查", "看一下", "看看",
    "给我", "我要", "我想", "能不能", "可以",
)


def derive_title(text: str, limit: int = TITLE_MAX_CHARS) -> str:
    """取首条 user 消息生成会话标题：去口语前缀、折叠空白、截断到 limit 字。

    例：「帮我查一下 5 楼有哪些监控设备」→「5 楼有哪些监控设备」。
    去掉前缀后为空（比如用户只说了「帮我」）就退回原文，不产生空标题。
    超长时截到 limit 字并补一个省略号。
    """
    raw = " ".join((text or "").split())
    if not raw:
        return ""
    s = raw
    changed = True
    while changed:
        changed = False
        for prefix in _TITLE_PREFIXES:
            if s.startswith(prefix):
                rest = s[len(prefix):].lstrip(" ，,、。.！!？?")
                if rest:
                    s = rest
                    changed = True
                    break
    if len(s) > limit:
        s = s[:limit].rstrip() + "…"
    return s


def _touch_session(session, user_id: str, session_id: str, rows: list, now: float) -> None:
    """维护 `chat_sessions` 行：标题（首条 user 消息派生）+ `updated_at`（最后消息时间）。

    会话行 `save_pending()` 也会写，两处都按"没有就建"处理；这里只补空标题，
    已有标题不再改写。
    """
    row = session.get(ChatSession, (user_id, session_id))
    first_user = next(
        (m.content for m in rows if m.role == "user" and (m.content or "").strip()), ""
    )
    if row is None:
        session.add(
            ChatSession(
                user_id=user_id,
                session_id=session_id,
                pending=None,
                title=derive_title(first_user) if first_user else "",
                created_at=now,
                updated_at=now,
            )
        )
        return
    if not row.title and first_user:
        row.title = derive_title(first_user)
    row.updated_at = now


class ChatStore:
    """对话历史存储。方法都是同步的（单条 insert/select，毫秒级以内）。"""

    def __init__(
        self,
        path: Optional[str] = None,
        *,
        retention_days: Optional[int] = None,
        history_messages: Optional[int] = None,
    ):
        self.path = resolve_db_path(path)
        self._retention_days = retention_days
        self._history_messages = history_messages
        self._pruned = False
        self._init_schema()

    @property
    def retention_days(self) -> int:
        """历史保留天数：显式传入优先，否则每次读 CHAT_RETENTION_DAYS（默认 30，0 = 不清理）。"""
        if self._retention_days is not None:
            return max(0, self._retention_days)
        return _resolve_retention_days()

    @property
    def history_messages(self) -> int:
        """喂给模型的历史条数上限：显式传入优先，否则每次读 CHAT_HISTORY_MESSAGES（默认 24）。"""
        if self._history_messages is not None:
            return max(0, self._history_messages)
        return _resolve_history_messages()

    # ------------------------------------------------------------ #
    # 底层
    # ------------------------------------------------------------ #
    def describe(self) -> str:
        """日志用的落点描述（MySQL 下路径无意义，避免误导）。"""
        if database.is_mysql():
            return "MySQL"
        return self.path

    def _init_schema(self) -> None:
        try:
            database.init_schema(database.KIND_CHAT, self.path)
        except Exception as exc:
            # 存储不可用不该拖垮对话：降级成"只记内存"，每轮会打一次 warning 由调用方决定
            logger.error("[chat-store] 初始化失败，历史将不会落盘: %s", exc)

    # ------------------------------------------------------------ #
    # 对外接口（ws_bridge 只用这几个）
    # ------------------------------------------------------------ #
    def load(self, user_id: str, session_id: str, limit: Optional[int] = None) -> list[dict]:
        """取最近 limit 条消息，按时间正序返回（直接喂给模型）。

        limit 不传就用 `CHAT_HISTORY_MESSAGES`（默认 24 条 ≈ 12 轮）：
        条数可配是为了控制上下文预算，跟"跨不跨会话"是两件事。
        """
        limit = self.history_messages if limit is None else limit
        if limit <= 0:
            return []
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                rows = session.execute(
                    select(ChatMessage.role, ChatMessage.content)
                    .where(
                        ChatMessage.user_id == user_id,
                        ChatMessage.session_id == session_id,
                    )
                    .order_by(ChatMessage.id.desc())
                    .limit(int(limit))
                ).all()
        except Exception as exc:
            logger.warning("[chat-store] 读取历史失败（按空历史继续）: %s", exc)
            return []
        return [{"role": row[0], "content": row[1]} for row in reversed(rows)]

    def load_messages(
        self,
        user_id: str,
        session_id: str,
        limit: int = 200,
        before_id: Optional[int] = None,
    ) -> tuple[list[dict], bool]:
        """按时间正序返回一段消息（给前端回显历史用），带"还有更早的"标记。

        与 `load()` 的区别：`load()` 是**喂给模型**的最小集（只有 role/content，默认 24 条）；
        这里是**给人看**的完整行（带 id / created_at），默认 200 条，支持 `before_id` 往前翻页。

        :return: (messages, has_more)
        """
        limit = max(1, min(int(limit or 200), 500))
        stmt = select(
            ChatMessage.id, ChatMessage.role, ChatMessage.content, ChatMessage.created_at
        ).where(
            ChatMessage.user_id == user_id,
            ChatMessage.session_id == session_id,
        )
        if before_id:
            stmt = stmt.where(ChatMessage.id < int(before_id))
        stmt = stmt.order_by(ChatMessage.id.desc()).limit(limit + 1)  # 多取一条判断 has_more
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                rows = session.execute(stmt).all()
        except Exception as exc:
            logger.warning("[chat-store] 读取消息列表失败: %s", exc)
            return [], False

        has_more = len(rows) > limit
        rows = rows[:limit]
        messages = [
            {
                "id": row[0],
                "role": row[1],
                "content": row[2],
                "created_at": row[3],
            }
            for row in reversed(rows)
        ]
        return messages, has_more

    def count_messages(self, user_id: str, session_id: str) -> int:
        """该会话有多少条消息（列表页显示"12 轮"用；失败返回 0）。"""
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                total = session.execute(
                    select(func.count())
                    .select_from(ChatMessage)
                    .where(
                        ChatMessage.user_id == user_id,
                        ChatMessage.session_id == session_id,
                    )
                ).scalar()
        except Exception as exc:
            logger.warning("[chat-store] 统计消息数失败: %s", exc)
            return 0
        return int(total or 0)

    def append_messages(
        self,
        user_id: str,
        session_id: str,
        messages: list[dict],
        *,
        started_at: Optional[float] = None,
    ) -> int:
        """批量追加消息，返回写入条数。content 为空的消息跳过。

        `created_at` 的语义：
        - `user` 行 = 本轮开始时间（`started_at`，不给就用现在）
        - `assistant` 行 = 写盘时刻（本轮回答完成时间）

        以前整批共用一个 `time.time()`，同一轮 user / assistant 两条时间一模一样，
        看不出问答先后。排序本来就靠 `id`，这里只是把时间戳修成语义正确。
        """
        now = time.time()
        user_ts = started_at if started_at else now
        rows = [
            ChatMessage(
                user_id=user_id,
                session_id=session_id,
                role=str(m.get("role") or ""),
                content=str(m.get("content") or ""),
                created_at=user_ts if str(m.get("role") or "") == "user" else now,
            )
            for m in messages
            if (m.get("content") or "").strip() and m.get("role")
        ]
        if not rows:
            return 0
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                session.add_all(rows)
                _touch_session(session, user_id, session_id, rows, now)
        except Exception as exc:
            logger.warning("[chat-store] 写入历史失败（本轮只留内存）: %s", exc)
            return 0
        return len(rows)

    def delete_session(self, user_id: str, session_id: str) -> int:
        """删掉某个会话的全部**消息**和追问态（前端「新对话」不需要调，session_id 本来就换了）。"""
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                result = session.execute(
                    delete(ChatMessage).where(
                        ChatMessage.user_id == user_id,
                        ChatMessage.session_id == session_id,
                    )
                )
                removed = int(result.rowcount or 0)
                session.execute(
                    delete(ChatSession).where(
                        ChatSession.user_id == user_id,
                        ChatSession.session_id == session_id,
                    )
                )
                return removed
        except Exception as exc:
            logger.warning("[chat-store] 删除会话失败: %s", exc)
            return 0

    # ------------------------------------------------------------ #
    # 会话级状态（追问态）：一行一个会话，覆盖写，不留历史
    # ------------------------------------------------------------ #
    def save_pending(
        self, user_id: str, session_id: str, pending: Optional[dict] = None
    ) -> None:
        """写入/清空追问态；`pending=None` 表示当前没有追问态（该列置 NULL）。

        每轮结束调一次，覆盖写同一行。失败只记日志：追问态丢了只是下一轮
        要重新问一遍，不该因为持久化把对话带崩。
        """
        payload: Optional[str] = None
        if pending:
            try:
                payload = json.dumps(pending, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                logger.warning("[chat-store] 追问态序列化失败（跳过）: %s", exc)
                return
        now = time.time()
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                row = session.get(ChatSession, (user_id, session_id))
                if row is None:
                    session.add(
                        ChatSession(
                            user_id=user_id,
                            session_id=session_id,
                            pending=payload,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                else:
                    row.pending = payload
                    # 不动 updated_at：它是"最后一条消息时间"（会话列表排序用），
                    # 只由 append_messages 更新。
        except Exception as exc:
            logger.warning("[chat-store] 追问态写入失败（忽略）: %s", exc)

    def load_pending(self, user_id: str, session_id: str) -> Optional[dict]:
        """读回追问态；没有、读失败或 JSON 坏了都返回 None（按"从头理解"处理）。"""
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                raw = session.execute(
                    select(ChatSession.pending).where(
                        ChatSession.user_id == user_id,
                        ChatSession.session_id == session_id,
                    )
                ).scalar()
        except Exception as exc:
            logger.warning("[chat-store] 追问态读取失败（按无追问态处理）: %s", exc)
            return None
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            logger.warning("[chat-store] 追问态解析失败（忽略）: %s", exc)
            return None
        return data if isinstance(data, dict) else None

    def prune(self, days: Optional[int] = None) -> int:
        """清理超过 N 天的消息与会话行；days<=0 表示不清理。返回删除的消息条数。"""
        days = self.retention_days if days is None else days
        if days <= 0:
            return 0
        cutoff = time.time() - days * 86400
        try:
            with database.session_scope(database.KIND_CHAT, self.path) as session:
                result = session.execute(
                    delete(ChatMessage).where(ChatMessage.created_at < cutoff)
                )
                removed = int(result.rowcount or 0)
                # 会话行按 updated_at 清：消息都过期了，追问态更没有保留价值，
                # 留着只会让"最后活跃"停在一个月前。
                session.execute(
                    delete(ChatSession).where(ChatSession.updated_at < cutoff)
                )
                return removed
        except Exception as exc:
            logger.warning("[chat-store] 过期清理失败: %s", exc)
            return 0


class NullChatStore(ChatStore):
    """不落盘的空实现：`CHAT_DB_PATH=:memory:` 或初始化失败时用。"""

    def __init__(self) -> None:  # 故意不调 super().__init__，不建库
        self.path = ":memory:"
        self._retention_days = 0
        # 不落盘，但"喂多少条给模型"的预算仍然生效（内存会话的轮数上限跟着它走）
        self._history_messages = None
        self._pruned = True

    def describe(self) -> str:
        return ":memory:（不落盘）"

    def load(self, user_id: str, session_id: str, limit: Optional[int] = None) -> list[dict]:
        return []

    def load_messages(
        self,
        user_id: str,
        session_id: str,
        limit: int = 200,
        before_id: Optional[int] = None,
    ) -> tuple[list[dict], bool]:
        return [], False

    def count_messages(self, user_id: str, session_id: str) -> int:
        return 0

    def append_messages(
        self,
        user_id: str,
        session_id: str,
        messages: list[dict],
        *,
        started_at: Optional[float] = None,
    ) -> int:
        return 0

    def delete_session(self, user_id: str, session_id: str) -> int:
        return 0

    def prune(self, days: Optional[int] = None) -> int:
        return 0

    def save_pending(
        self, user_id: str, session_id: str, pending: Optional[dict] = None
    ) -> None:
        return None

    def load_pending(self, user_id: str, session_id: str) -> Optional[dict]:
        return None


_store: Optional[ChatStore] = None
# 每日清理的日期标记（同一进程每天只在第一次取用 store 时清理一次）
_last_prune_day: Optional[str] = None


def build_store(path: Optional[str] = None) -> ChatStore:
    """按路径/环境变量造一个 store。`:memory:` 返回不落盘实现。

    MySQL 后端下不看路径（`MEMORY_DB_BACKEND=mysql` 时 `:memory:` 仍然生效：
    显式要求不落盘就真的不落盘）。
    """
    if resolve_db_path(path) == ":memory:":
        return NullChatStore()
    return ChatStore(path)


def _maybe_prune_daily(store: ChatStore) -> None:
    """每天首次取用 store 时按当前 `CHAT_RETENTION_DAYS` 清理一次过期历史（改配置次日生效）。"""
    global _last_prune_day
    today = date.today().isoformat()
    if _last_prune_day == today:
        return
    _last_prune_day = today
    try:
        removed = store.prune()
    except Exception as exc:  # 清理失败不能影响对话
        logger.warning("[chat-store] 过期清理失败: %s", exc)
        return
    if removed:
        logger.info("[chat-store] 清理 %s 条过期历史（保留 %s 天）",
                    removed, store.retention_days)


def get_store() -> ChatStore:
    """进程单例；第一次取用时建库，并且每天首次取用时做一次过期清理。"""
    global _store
    if _store is None:
        _store = build_store()
        logger.info("[chat-store] 对话历史落盘: %s", _store.describe())
    _maybe_prune_daily(_store)
    return _store


def reset_store() -> None:
    """测试用：丢掉单例（下次 get_store 重新按环境变量建）。"""
    global _store, _last_prune_day
    _store = None
    _last_prune_day = None

import os
import time
from typing import Optional
from dataclasses import dataclass, field

from cachetools import TTLCache

import runtime_config

# ============================================================
# 意图状态数据类
# 用于保存某一次用户会话中，当前意图的完整上下文
# ============================================================
@dataclass
class IntentState:
    # 当前识别的意图模块名称，例如 "person_status"
    module: str
    
    # 已经从用户输入中提取到的参数（slot），例如 person_name、date 等
    slots: dict = field(default_factory=dict)
    
    # 当前还缺少的参数列表，例如 ["person_name"]
    missing_params: list = field(default_factory=list)
    
    # 系统已经追问的次数，防止无限追问
    ask_count: int = 0
    
    # 用户连续回复不相关的次数，超过阈值则放弃
    unrelated_count: int = 0
    
    # 上次系统提出的问题，用于在不相关时再次提醒用户
    last_question: str = ""
    
    # 用户最初触发该意图的问题，用于判断上下文
    original_query: str = ""
    
    # 状态最后一次更新的时间戳，用于超时清理
    last_update_time: float = 0.0
    
    # 当前意图流程是否已经完成
    done: bool = False


# ============================================================
# 会话状态管理器
# 负责按 user_id + session_id 保存和读取多轮对话状态
# ============================================================
# 上限只是兜底：TTLCache 的 ttl（默认 30 分钟）才是主要回收手段，超过 ttl 的会话
# 自动淘汰。实际并发是几十人的量级，200 已有 4 倍余量 —— 真撞到上限说明 30 分钟内
# 有 200 个不同的 user:session 活跃，那该看日志确认是不是 session_id 在乱涨。
DEFAULT_MAX_SESSIONS = 200


def _session_ttl() -> float:
    """空闲有效期（秒）：读运行时配置 SESSION_TTL_SECONDS（默认 1800）。"""
    return runtime_config.get_float("SESSION_TTL_SECONDS", 1800.0)


def _state_maxsize() -> int:
    """会话状态池上限：默认 200，SESSION_STATE_MAX 覆盖。"""
    raw = (os.getenv("SESSION_STATE_MAX") or "").strip()
    if not raw:
        return DEFAULT_MAX_SESSIONS
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_SESSIONS


class SessionStateManager:
    def __init__(self, timeout: float | None = None, maxsize: int | None = None):
        """初始化状态管理器。

        :param timeout: 空闲过期时间（秒）。不传（None）时每次读运行时配置
                        `SESSION_TTL_SECONDS`（默认 1800，即时生效）；显式传入（测试用）后固定为该值
        :param maxsize: 最多保留的会话状态数，超出按 LRU 淘汰；
                        默认 DEFAULT_MAX_SESSIONS，可用 SESSION_STATE_MAX 覆盖
        """
        self._timeout = timeout
        self._maxsize = maxsize or _state_maxsize()
        # 用 TTLCache 而不是裸 dict：原来只在 get() 里顺手清当前 key，
        # 过期后再没人访问的会话就永远留在内存里（TODO T16 的泄漏）。
        # set() 每次写入都会重置计时，与"空闲 timeout 秒才过期"的语义一致。
        self._cache_ttl = self.timeout
        self.states: TTLCache = TTLCache(maxsize=self._maxsize, ttl=self._cache_ttl)

    @property
    def timeout(self) -> float:
        """当前空闲过期时间：显式传入优先，否则每次读运行时配置。"""
        return self._timeout if self._timeout is not None else _session_ttl()

    def _cache(self) -> TTLCache:
        """取当前 TTLCache；`SESSION_TTL_SECONDS` 变了就按新 ttl 重建并保留未过期条目。"""
        ttl = self.timeout
        if ttl != self._cache_ttl:
            now = time.time()
            surviving = {k: v for k, v in self.states.items() if now - v.last_update_time <= ttl}
            self.states = TTLCache(maxsize=self._maxsize, ttl=ttl)
            self.states.update(surviving)
            self._cache_ttl = ttl
        return self.states
    
    def _key(self, user_id: str, session_id: str) -> str:
        """
        生成状态存储的 key
        用 user_id 和 session_id 拼接，保证每个会话独立
        """
        return f"{user_id}:{session_id}"
    
    def get(self, user_id: str, session_id: str) -> Optional[IntentState]:
        """
        获取某个会话的当前状态
        如果状态已过期，则自动清理并返回 None
        """
        key = self._key(user_id, session_id)
        state = self._cache().get(key)
        
        # 如果状态存在且已超时，则清空返回 None
        if state and (time.time() - state.last_update_time) > self.timeout:
            self.clear(user_id, session_id)
            return None
        
        return state
    
    def set(self, user_id: str, session_id: str, state: IntentState):
        """
        保存某个会话的状态
        同时更新最后操作时间
        """
        state.last_update_time = time.time()
        self._cache()[self._key(user_id, session_id)] = state
    
    def update(self, user_id: str, session_id: str, **kwargs):
        """
        增量更新某个会话的状态字段
        例如 update(user_id, session_id, ask_count=1)
        """
        state = self.get(user_id, session_id)
        if state:
            for k, v in kwargs.items():
                setattr(state, k, v)
            state.last_update_time = time.time()
            self.set(user_id, session_id, state)
    
    def clear(self, user_id: str, session_id: str):
        """
        清空某个会话的状态
        通常在任务完成、放弃或超时时调用
        """
        self._cache().pop(self._key(user_id, session_id), None)


# 全局单例，供整个项目使用。
# 空闲有效期与 loop 会话共用 SESSION_TTL_SECONDS，默认 30 分钟——
# 追问态要跨几分钟（用户去确认设备名再回来），5 分钟太短。
session_state = SessionStateManager()
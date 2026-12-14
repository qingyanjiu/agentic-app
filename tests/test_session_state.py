"""会话状态池：TTLCache 的过期自动回收（TODO T16 的泄漏修复）。

原来 `self.states` 是裸 dict，过期判断只在 `get()` 里顺手做 —— 用户开过会话
再也没回来，那个 key 就永远不释放。换成 TTLCache 后过期自动淘汰。
"""
import time

from memory.session_state import (
    DEFAULT_MAX_SESSIONS,
    IntentState,
    SessionStateManager,
    _state_maxsize,
)


def _state(module: str = "person_status") -> IntentState:
    return IntentState(module=module)


def test_set_and_get():
    manager = SessionStateManager(timeout=60)
    manager.set("u1", "s1", _state())
    assert manager.get("u1", "s1").module == "person_status"


def test_expired_state_is_dropped_without_being_accessed():
    """关键：过期后**没人再访问**也要能释放 —— 裸 dict 做不到这点。"""
    manager = SessionStateManager(timeout=0.05)
    manager.set("u1", "s1", _state())
    time.sleep(0.12)
    assert len(manager.states) == 0


def test_maxsize_evicts_oldest():
    manager = SessionStateManager(timeout=60, maxsize=2)
    manager.set("u1", "s1", _state())
    manager.set("u2", "s2", _state())
    manager.set("u3", "s3", _state())

    assert len(manager.states) == 2
    assert manager.get("u1", "s1") is None, "最旧的应被淘汰"


def test_maxsize_from_env(monkeypatch):
    monkeypatch.setenv("SESSION_STATE_MAX", "5")
    assert _state_maxsize() == 5

    monkeypatch.setenv("SESSION_STATE_MAX", "不是数字")
    assert _state_maxsize() == DEFAULT_MAX_SESSIONS

    monkeypatch.delenv("SESSION_STATE_MAX", raising=False)
    assert _state_maxsize() == DEFAULT_MAX_SESSIONS


def test_clear_removes_key():
    manager = SessionStateManager(timeout=60)
    manager.set("u1", "s1", _state())
    manager.clear("u1", "s1")
    assert manager.get("u1", "s1") is None


def test_update_refreshes_idle_timer():
    """update() 走 set()，会把空闲计时重置 —— 与「空闲 N 秒才过期」语义一致。"""
    manager = SessionStateManager(timeout=0.15)
    manager.set("u1", "s1", _state())
    time.sleep(0.1)
    manager.update("u1", "s1", ask_count=1)
    time.sleep(0.1)
    assert manager.get("u1", "s1") is not None, "刚 update 过不该过期"


def test_get_missing_returns_none():
    assert SessionStateManager(timeout=60).get("nobody", "nothing") is None

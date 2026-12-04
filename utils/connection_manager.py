"""在线连接计数：`/chat`、`/gen_doc` 两条 WebSocket 入口共用。

口径：

- `connections`：当前未断开的 WS 连接数（一个标签页/客户端算一条）；
- `users`：当前连接里 `user_id` 去重后的人数（同一用户多开只算 1）；
- `opened_total`：**当日累计建立过的连接数**（人次），不是采样条数。
  跨进程重启时从 `t_conn_sample` 当天最后一条恢复，避免重启就清零；
  跨天时归零重算。

为什么放在进程内：WebSocket 连接本身就是进程内状态，没有共享存储时
只能各算各的。多副本部署需要把计数搬到 Redis（见运营后台文档 4.8）。

采样任务 `start_sampler()` 默认 60 秒写一行 `t_conn_sample`，
大屏的「今日峰值 / 近 2 小时并发曲线」从采样表聚合，5 分钟一个点。
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import uuid
from datetime import date
from typing import Any

logger = logging.getLogger(__name__)

# 采样间隔：默认 60 秒；允许用环境变量调大（曲线上 5 分钟一个点）
_DEFAULT_INTERVAL = 60.0
_MIN_INTERVAL = 10.0
_MAX_INTERVAL = 3600.0


def _sample_interval() -> float:
    raw = (os.getenv("CONN_SAMPLE_INTERVAL") or "").strip()
    try:
        value = float(raw) if raw else _DEFAULT_INTERVAL
    except ValueError:
        value = _DEFAULT_INTERVAL
    return min(max(value, _MIN_INTERVAL), _MAX_INTERVAL)


class ConnectionManager:
    """进程内连接登记表。事件循环和统计接口都可能读写，统一加锁。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connections: dict[str, str] = {}
        self._day = date.today().isoformat()
        self._opened_total = 0

    def _roll_day_locked(self) -> None:
        today = date.today().isoformat()
        if self._day != today:
            self._day = today
            # 跨天重置：今日累计从 0 开始，不是把昨天的数带过来
            self._opened_total = 0

    def register(self, user_id: str | None) -> str:
        """登记一条连接，返回连接 id（注销时用）。"""
        conn_id = uuid.uuid4().hex
        with self._lock:
            self._roll_day_locked()
            self._connections[conn_id] = str(user_id or "")
            self._opened_total += 1
        return conn_id

    def unregister(self, conn_id: str) -> None:
        """注销连接；重复注销是安全的。"""
        with self._lock:
            self._connections.pop(conn_id, None)

    def restore_opened_total(self, total: int | None) -> None:
        """启动时用当天最后一条采样恢复「今日累计」。

        只接受非负整数；恢复值不回退——采样写入可能晚于最后一次连接
        建立，进程内计数只会比库里新，直接用库里的值即可。
        """
        with self._lock:
            self._roll_day_locked()
            if total is not None and int(total) > self._opened_total:
                self._opened_total = int(total)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            self._roll_day_locked()
            return {
                "connections": len(self._connections),
                "users": len({u for u in self._connections.values() if u}),
                "opened_total": self._opened_total,
                "day": self._day,
            }

    def reset(self) -> None:
        """清空进程内状态，仅供单测使用。"""
        with self._lock:
            self._connections.clear()
            self._day = date.today().isoformat()
            self._opened_total = 0


manager = ConnectionManager()


def register_connection(user_id: str | None) -> str:
    return manager.register(user_id)


def unregister_connection(conn_id: str) -> None:
    manager.unregister(conn_id)


def restore_opened_total(total: int | None) -> None:
    manager.restore_opened_total(total)


async def _sample_loop(interval: float) -> None:
    from memory.connection_store import record_sample

    while True:
        try:
            stats = manager.stats()
            # 采样是同步 sqlite 写入（约 1ms），丢线程池避免偶发锁等待卡事件循环
            await asyncio.to_thread(
                record_sample,
                connections=stats["connections"],
                users=stats["users"],
                opened_total=stats["opened_total"],
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 埋点失败绝不能影响服务
            logger.debug("[conn] 采样失败（已忽略）: %s", exc)
        await asyncio.sleep(interval)


_sampler_task: asyncio.Task | None = None


def start_sampler() -> asyncio.Task | None:
    """启动后台采样任务；进程内只允许一个。"""
    global _sampler_task
    if _sampler_task is not None and not _sampler_task.done():
        return _sampler_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("[conn] 没有运行中的事件循环，跳过连接采样")
        return None
    _sampler_task = loop.create_task(_sample_loop(_sample_interval()))
    logger.info("[conn] 连接采样已启动，间隔 %.0f 秒", _sample_interval())
    return _sampler_task


def stop_sampler() -> None:
    global _sampler_task
    if _sampler_task is not None and not _sampler_task.done():
        _sampler_task.cancel()
    _sampler_task = None

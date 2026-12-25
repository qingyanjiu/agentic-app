"""工具输出治理。

MCP 返回体经常很大（设备台账、告警列表），直接塞进上下文会撑爆窗口，
也会让模型在噪声里找不到重点。这里统一做三件事：

1. 超过行数/字节上限就截断；
2. 完整内容落盘**仅供人工排查**，路径只写日志、不进提示（loop 的工具没有读文件能力，
   把路径塞给模型既占 token，又可能诱发它编造"我已查看完整文件"）；
3. 截断方向可选：head（结构化列表，保留开头）或 tail（日志/命令输出，保留结尾）。

阈值和 smartbot 的 truncate 保持一致：2000 行 / 50KB。
"""
from __future__ import annotations

import logging
import os
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_LINES = 2000
MAX_BYTES = 50 * 1024

_DEFAULT_SPILL_DIR = os.path.join(tempfile.gettempdir(), "agentic-loop-spill")

# 落盘文件的回收：完整结果只用于事后排查，没必要久留。按数量滚动（默认 200 个），
# 避免 /tmp 无限增长 —— 设备台账这类大返回每轮都可能落一个文件。
MAX_SPILL_FILES = 200


def _spill_max_files() -> int:
    raw = (os.getenv("LOOP_SPILL_MAX_FILES") or "").strip()
    if not raw:
        return MAX_SPILL_FILES
    try:
        return max(1, int(raw))
    except ValueError:
        return MAX_SPILL_FILES


def _prune_spill(directory: str) -> None:
    """只保留最新的 N 个落盘文件，超出部分按 mtime 从旧到新删。

    清理失败不能影响工具调用（落盘本身只是诊断手段），所以整段静默。
    """
    limit = _spill_max_files()
    try:
        files = [path for path in Path(directory).iterdir() if path.is_file()]
        if len(files) <= limit:
            return
        files.sort(key=lambda path: path.stat().st_mtime)
        stale = files[: len(files) - limit]
    except OSError:
        return
    for path in stale:
        try:
            path.unlink()
        except OSError:
            pass

def _count_lines(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _spill(text: str, label: str, spill_dir: str | None) -> str:
    directory = spill_dir or _DEFAULT_SPILL_DIR
    os.makedirs(directory, exist_ok=True)
    safe_label = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)[:40]
    path = os.path.join(directory, f"{safe_label}-{int(time.time() * 1000)}.txt")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    _prune_spill(directory)
    return path


def govern(
    text: str | None,
    *,
    label: str = "tool",
    mode: str = "head",
    spill_dir: str | None = None,
    max_lines: int = MAX_LINES,
    max_bytes: int = MAX_BYTES,
) -> str:
    """把工具输出压到可进上下文的体量。

    :param mode: head 保留开头（列表/结构化数据），tail 保留结尾（日志/命令输出）
    """
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)

    total_lines = _count_lines(text)
    total_bytes = len(text.encode("utf-8"))

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return text

    lines = text.split("\n")
    if mode == "tail":
        kept = lines[-max_lines:]
    else:
        kept = lines[:max_lines]

    body = "\n".join(kept)
    # 行数没超但字节超了，按字节再截一次，避免多字节字符被切断
    if len(body.encode("utf-8")) > max_bytes:
        encoded = body.encode("utf-8")[:max_bytes]
        body = encoded.decode("utf-8", errors="ignore")

    path = _spill(text, label, spill_dir)
    direction = "前" if mode == "head" else "后"
    # 路径只进日志，不进提示：loop 的 35 个工具全是 MCP 业务接口，没有任何
    # 读文件能力（全仓无 read_file）。把路径告诉模型既白占 token，又可能诱发
    # 它编造「我已查看完整文件」。落盘仍然保留，给人排查用。
    logger.info(
        "[govern] %s 输出已截断（原始 %s 行 / %s 字节），完整内容落盘仅供排查: %s",
        label, total_lines, total_bytes, path,
    )
    notice = (
        f"\n\n[输出已截断：原始 {total_lines} 行 / {total_bytes} 字节，"
        f"这里保留{direction} {_count_lines(body)} 行]"
    )
    return body + notice

"""业务域展示名配置（config/domain_labels.yaml）。

`t_intent_call.domain` 存的是英文 key（如 `time_query`、`security_status`），
大屏需要显示中文名。映射统一放在一个 YAML 文件里，一个 label 可以对应多个 key
（多个工具/业务域合并成一行统计）。未配置的 key 原样显示。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Iterable

import yaml

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_LABELS_FILE = "config/domain_labels.yaml"
ENV_LABELS_FILE = "DOMAIN_LABELS_FILE"


def labels_file_path() -> str:
    """配置文件路径：环境变量 `DOMAIN_LABELS_FILE` 优先，否则默认 `config/domain_labels.yaml`。"""
    raw = (os.getenv(ENV_LABELS_FILE) or "").strip()
    path = raw or DEFAULT_LABELS_FILE
    if not os.path.isabs(path):
        path = os.path.join(_PROJECT_ROOT, path)
    return path


def load_label_groups(path: str | None = None) -> list[tuple[str, tuple[str, ...]]]:
    """读取配置，返回 [(label, (key1, key2, ...)), ...]；文件缺失或格式错返回空列表。"""
    target = path or labels_file_path()
    try:
        with open(target, encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except OSError as exc:
        logger.warning("[domain-labels] 读取配置失败（%s）: %s", target, exc)
        return []
    except yaml.YAMLError as exc:
        logger.warning("[domain-labels] 配置 YAML 格式错误（%s）: %s", target, exc)
        return []

    entries = raw.get("labels") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        logger.warning("[domain-labels] 配置缺少 labels 列表: %s", target)
        return []

    groups: list[tuple[str, tuple[str, ...]]] = []
    seen_keys: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip()
        raw_keys = entry.get("keys")
        if isinstance(raw_keys, str):
            raw_keys = [raw_keys]
        if not label or not isinstance(raw_keys, list):
            continue
        keys: list[str] = []
        for item in raw_keys:
            key = str(item or "").strip()
            if not key or key in keys:
                continue
            if key in seen_keys:
                logger.warning("[domain-labels] key 重复配置，忽略后出现的: %s", key)
                continue
            seen_keys.add(key)
            keys.append(key)
        if keys:
            groups.append((label, tuple(keys)))
    return groups


def label_map(path: str | None = None) -> dict[str, str]:
    """key → label 的扁平映射。"""
    return {key: label for label, keys in load_label_groups(path) for key in keys}


def label_for(key: str, path: str | None = None) -> str:
    """单个 key 的中文名；未配置返回 key 本身。"""
    return label_map(path).get(key, key)


def map_domain_rows(rows: Iterable[dict[str, Any]], path: str | None = None) -> list[dict[str, Any]]:
    """给按 key（domain）聚合好的调用次数补上展示名。

    入参 `[{"domain": "time_query", "calls": 3}, ...]`（SQL 已经按 domain 分组）；
    返回每行 `{"domain", "label", "calls"}`，**仍然按 key 各占一行**，不按 label 合并——
    多个 key 可以共用一个 label（显示名相同），但统计各自独立。按 calls 倒序。
    """
    mapping = label_map(path)
    result = [
        {
            "domain": str(row.get("domain") or ""),
            "label": mapping.get(str(row.get("domain") or ""), str(row.get("domain") or "")),
            "calls": int(row.get("calls") or 0),
        }
        for row in rows
    ]
    result.sort(key=lambda item: (-item["calls"], item["domain"]))
    return result

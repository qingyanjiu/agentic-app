#!/usr/bin/env python3
"""给 .env 里的运行时可变项打 `[运行时可改]` 标记。

## 为什么是脚本而不是直接改

`.env` 属于凭据文件，被工作区安全策略挡住，工具不能读也不能写。
这个脚本交给运维自己执行，密钥不会离开本机。

## 标记格式

    # [运行时可改] KB_TOP_K 生效：下一轮对话（按配置版本重建管线）
    KB_TOP_K=5

行里带变量名，是为了让脚本可以幂等判断（重复执行不会重复插入），
也方便 `grep '\[运行时可改\] KB_' .env` 直接捞出全部知识库项。

## 用法

    python3 scripts/mark_env_runtime_flags.py                  # 干跑，只打印计划
    python3 scripts/mark_env_runtime_flags.py --apply          # 写入，原文件先备份
    python3 scripts/mark_env_runtime_flags.py --file /root/agentic-app/.env --apply

只处理 `runtime_config.SPECS` 白名单内的项；不在白名单的变量一个字不动。
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import runtime_config as rc  # noqa: E402

MARK = "[运行时可改]"
LINE_RE = re.compile(r"^\s*#?\s*([A-Z][A-Z0-9_]{2,})=")

# 与 docs/运行时配置中心.md 的说法保持一致
EFFECT_TEXT = {
    ("知识库检索", "immediate"): "下一轮对话（按配置版本重建管线）",
    ("模型", "new_session"): "下一轮对话（loop 链路）；legacy 旧图需重连",
    ("接入密钥", "new_session"): "新建立的 MCP 连接",
}
DEFAULT_EFFECT = "下一轮对话"


def effect_text(spec: rc.Spec) -> str:
    return EFFECT_TEXT.get((spec.group, spec.effect), DEFAULT_EFFECT)


def main() -> None:
    parser = argparse.ArgumentParser(description="给 .env 打运行时可改标记")
    parser.add_argument("--file", default=str(ROOT / ".env"), help="目标文件，默认项目根的 .env")
    parser.add_argument("--apply", action="store_true", help="实际写入（默认只干跑）")
    args = parser.parse_args()

    path = Path(args.file)
    if not path.exists():
        sys.exit(f"找不到 {path}")

    specs = {s.name: s for s in rc.SPECS}
    lines = path.read_text(encoding="utf-8").splitlines()

    # 已经标过的项：从现有行里收集「标记行 + 变量名」
    already = {
        m.group(1)
        for line in lines
        if MARK in line and (m := re.search(r"([A-Z][A-Z0-9_]{2,})", line))
    }

    out: list[str] = []
    added: list[tuple[str, str]] = []
    for line in lines:
        match = LINE_RE.match(line)
        name = match.group(1) if match else None
        if name in specs and name not in already:
            tag = f"# {MARK} {name} 生效：{effect_text(specs[name])}"
            out.append(tag)
            added.append((name, tag))
            already.add(name)
        out.append(line)

    for name, tag in added:
        print(f"  + {name}: {tag}")

    print(f"\n目标文件：{path}（{len(lines)} 行）")
    print(f"计划插入 {len(added)} 项标记")

    if not added:
        print("没有需要补的标记，文件保持不动。")
        return

    if not args.apply:
        print("\n干跑结束。确认无误后加 --apply 写入。")
        return

    backup = path.with_name(f"{path.name}.bak.{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"\n已写入。原文件备份为 {backup.name}")
    print("可用 grep '\\[运行时可改\\]' 复核。")


if __name__ == "__main__":
    main()

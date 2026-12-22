# -*- coding: utf-8 -*-
"""agent/skill_package.py：skill zip 解析、名称校验和路径安全。"""
from __future__ import annotations

import base64
import io
import zipfile

import pytest

from agent.skill_package import SkillPackageError, parse_skill_zip

SKILL_MD = """---
name: device-query-guide
description: 查询设备台账时使用的口径和步骤
---

# 设备查询
按楼层查询设备。
"""


def _zip(entries: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_parse_root_zip_and_binary_asset():
    data = _zip(
        {
            "SKILL.md": SKILL_MD,
            "references/fields.md": "字段说明",
            "logo.bin": b"\xff\x00\x01",
            "__MACOSX/._SKILL.md": "ignored",
            ".DS_Store": "ignored",
        }
    )
    parsed = parse_skill_zip(data)
    assert parsed.name == "device-query-guide"
    assert parsed.description == "查询设备台账时使用的口径和步骤"
    assert [item["path"] for item in parsed.files] == ["SKILL.md", "logo.bin", "references/fields.md"]
    by_path = {item["path"]: item for item in parsed.files}
    assert by_path["references/fields.md"]["encoding"] == "utf8"
    assert by_path["logo.bin"]["encoding"] == "base64"
    assert base64.b64decode(by_path["logo.bin"]["content"]) == b"\xff\x00\x01"
    assert parsed.zip_size == len(data)
    assert len(parsed.revision) == 64


def test_parse_nested_skill_directory_strips_common_root():
    parsed = parse_skill_zip(
        _zip(
            {
                "my-skill/SKILL.md": SKILL_MD.replace("device-query-guide", "nested-skill"),
                "my-skill/references/fields.md": "字段说明",
            }
        )
    )
    assert parsed.name == "nested-skill"
    assert [item["path"] for item in parsed.files] == ["SKILL.md", "references/fields.md"]


@pytest.mark.parametrize(
    "skill_md,message",
    [
        ("# no frontmatter", "缺少 frontmatter"),
        ("---\ndescription: 无 name\n---\n", "缺少 name"),
        ("---\nname: Bad_Name\ndescription: 非法名称\n---\n", "skill name"),
        ("---\nname: demo\ndescription: x\n---\n", "description 不能超过"),
    ],
)
def test_rejects_invalid_frontmatter(skill_md, message):
    if message == "description 不能超过":
        skill_md = "---\nname: demo\ndescription: " + "x" * 1025 + "\n---\n"
    with pytest.raises(SkillPackageError, match=message):
        parse_skill_zip(_zip({"SKILL.md": skill_md}))


@pytest.mark.parametrize(
    "entries,message",
    [
        ({"README.md": "x"}, "没有 SKILL.md"),
        (
            {
                "a/SKILL.md": SKILL_MD.replace("device-query-guide", "skill-a"),
                "b/SKILL.md": SKILL_MD.replace("device-query-guide", "skill-b"),
            },
            "只能包含一个 skill",
        ),
        ({"../evil.md": "x", "SKILL.md": SKILL_MD}, "路径穿越"),
        ({"/abs.md": "x", "SKILL.md": SKILL_MD}, "绝对路径"),
    ],
)
def test_rejects_bad_archives(entries, message):
    with pytest.raises(SkillPackageError, match=message):
        parse_skill_zip(_zip(entries))


def test_rejects_symlink_and_empty_or_corrupt_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", SKILL_MD)
        info = zipfile.ZipInfo("link")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "target")
    with pytest.raises(SkillPackageError, match="软链接"):
        parse_skill_zip(buf.getvalue())
    with pytest.raises(SkillPackageError, match="空文件"):
        parse_skill_zip(b"")
    with pytest.raises(SkillPackageError, match="不是合法 zip"):
        parse_skill_zip(b"not-a-zip")

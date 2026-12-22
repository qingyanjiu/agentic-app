"""smart-bot agent 级 skill zip 包的解析与安全校验。

管理员在配置页上传的是一个 zip；这里在 agentic-app 侧完成解压校验并转成
可下发、可落库的规范化文件列表，smart-bot 不再直接处理压缩包：

- 只允许一个 skill（一个 zip 里恰好一个 `SKILL.md`）；
- `SKILL.md` frontmatter 必须有合法的 `name` 和 `description`；
- 拒绝路径穿越、绝对路径、软链接、加密 zip、异常体积；
- 文本文件按 utf-8 保存，其它文件转 base64 随配置一起下发。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import stat
import zipfile
from dataclasses import dataclass

import yaml


MAX_SKILL_ZIP_BYTES = 2 * 1024 * 1024
MAX_SKILL_TOTAL_BYTES = 2 * 1024 * 1024
MAX_SKILL_FILE_BYTES = 1 * 1024 * 1024
MAX_SKILL_FILES = 100
MAX_SKILL_NAME_LENGTH = 64
MAX_SKILL_DESCRIPTION_LENGTH = 1024

SKILL_FILE_NAME = "SKILL.md"
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_IGNORED_BASENAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


class SkillPackageError(ValueError):
    """上传的 zip 不是合法的 single-skill 包。"""


@dataclass(frozen=True)
class ParsedSkill:
    """解析后的 skill；`files` 可直接写入数据库并随配置下发。"""

    name: str
    description: str
    files: tuple[dict[str, str], ...]
    zip_sha256: str
    zip_size: int
    revision: str


def parse_skill_zip(data: bytes) -> ParsedSkill:
    """解析并校验一个 skill zip，失败抛 `SkillPackageError`。"""
    if not data:
        raise SkillPackageError("上传的 zip 是空文件")
    if len(data) > MAX_SKILL_ZIP_BYTES:
        raise SkillPackageError(f"zip 不能超过 {MAX_SKILL_ZIP_BYTES // 1024} KB")

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillPackageError("上传的文件不是合法 zip") from exc

    raw_files: dict[str, bytes] = {}
    total_bytes = 0
    try:
        with archive:
            for info in archive.infolist():
                normalized = _normalize_zip_path(info.filename)
                if normalized is None:
                    continue
                if _is_ignored_path(normalized):
                    continue
                if info.flag_bits & 0x1:
                    raise SkillPackageError("不支持加密的 zip")
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise SkillPackageError(f"zip 不能包含软链接: {normalized}")
                if info.is_dir():
                    continue
                if normalized in raw_files:
                    raise SkillPackageError(f"zip 里存在重复文件: {normalized}")
                if len(raw_files) >= MAX_SKILL_FILES:
                    raise SkillPackageError(f"skill 文件数不能超过 {MAX_SKILL_FILES}")
                if info.file_size > MAX_SKILL_FILE_BYTES:
                    raise SkillPackageError(
                        f"单个文件不能超过 {MAX_SKILL_FILE_BYTES // 1024} KB: {normalized}"
                    )
                total_bytes += info.file_size
                if total_bytes > MAX_SKILL_TOTAL_BYTES:
                    raise SkillPackageError(
                        f"解压后的总大小不能超过 {MAX_SKILL_TOTAL_BYTES // 1024} KB"
                    )
                content = archive.read(info)
                if len(content) > MAX_SKILL_FILE_BYTES:
                    raise SkillPackageError(
                        f"单个文件不能超过 {MAX_SKILL_FILE_BYTES // 1024} KB: {normalized}"
                    )
                raw_files[normalized] = content
    except SkillPackageError:
        raise
    except (RuntimeError, zipfile.BadZipFile, OSError) as exc:
        raise SkillPackageError(f"读取 zip 失败: {exc}") from exc

    skill_paths = [path for path in raw_files if _basename(path) == SKILL_FILE_NAME]
    if not skill_paths:
        raise SkillPackageError("zip 中没有 SKILL.md")
    if len(skill_paths) > 1:
        raise SkillPackageError("一个 zip 只能包含一个 skill（检测到多个 SKILL.md）")

    skill_path = skill_paths[0]
    root = skill_path.rpartition("/")[0]
    prefix = f"{root}/" if root else ""
    scoped: dict[str, bytes] = {}
    for path, content in raw_files.items():
        if root and not path.startswith(prefix):
            continue
        relative = path[len(prefix) :]
        if not relative:
            continue
        scoped[relative] = content
    skill_md = scoped.get(SKILL_FILE_NAME)
    if skill_md is None:
        raise SkillPackageError("zip 中没有 SKILL.md")

    try:
        skill_md_text = skill_md.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillPackageError("SKILL.md 必须是 UTF-8 文本") from exc
    name, description = _parse_frontmatter(skill_md_text)

    files: list[dict[str, str]] = []
    for relative in sorted(scoped):
        content = scoped[relative]
        try:
            files.append({"path": relative, "content": content.decode("utf-8"), "encoding": "utf8"})
        except UnicodeDecodeError:
            files.append(
                {
                    "path": relative,
                    "content": base64.b64encode(content).decode("ascii"),
                    "encoding": "base64",
                }
            )

    revision = _revision(name, description, files)
    return ParsedSkill(
        name=name,
        description=description,
        files=tuple(files),
        zip_sha256=hashlib.sha256(data).hexdigest(),
        zip_size=len(data),
        revision=revision,
    )


def _normalize_zip_path(raw: str) -> str | None:
    """把 zip 成员路径规范成相对 POSIX 路径；越界路径直接拒绝。"""
    path = raw.replace("\\", "/")
    if "\x00" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise SkillPackageError(f"zip 不能包含绝对路径或非法字符: {raw}")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise SkillPackageError(f"zip 不能包含路径穿越: {raw}")
    if not parts:
        return None
    return "/".join(parts)


def _is_ignored_path(path: str) -> bool:
    parts = path.split("/")
    if parts[0] == "__MACOSX":
        return True
    return parts[-1] in _IGNORED_BASENAMES


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _parse_frontmatter(text: str) -> tuple[str, str]:
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise SkillPackageError("SKILL.md 缺少 frontmatter（--- 包裹的 YAML）")
    try:
        frontmatter = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise SkillPackageError(f"SKILL.md frontmatter 不是合法 YAML: {exc}") from exc
    if not isinstance(frontmatter, dict):
        raise SkillPackageError("SKILL.md frontmatter 必须是对象")

    name = str(frontmatter.get("name") or "").strip()
    if not name:
        raise SkillPackageError("SKILL.md 缺少 name（必须写在 frontmatter 中）")
    if len(name) > MAX_SKILL_NAME_LENGTH or not SKILL_NAME_RE.fullmatch(name):
        raise SkillPackageError(
            "skill name 只能包含小写字母、数字和连字符，不能以连字符开头/结尾或连续出现，"
            f"最长 {MAX_SKILL_NAME_LENGTH} 个字符"
        )

    description = str(frontmatter.get("description") or "").strip()
    if not description:
        raise SkillPackageError("SKILL.md 缺少 description（必须写在 frontmatter 中）")
    if len(description) > MAX_SKILL_DESCRIPTION_LENGTH:
        raise SkillPackageError(
            f"skill description 不能超过 {MAX_SKILL_DESCRIPTION_LENGTH} 个字符"
        )
    return name, description


def _revision(name: str, description: str, files: list[dict[str, str]]) -> str:
    payload = json.dumps(
        {"name": name, "description": description, "files": files},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

# -*- coding: utf-8 -*-
"""admin_api/skills.py + memory/smart_bot_skill_store.py：skill 上传/列表/删除与下发。"""
from __future__ import annotations

import io
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin_api.skills import router
from db import database
from memory import smart_bot_skill_store as store

CONFIG_HEADERS = {"X-Config-Token": "cfg-token"}


def _zip(name: str, description: str = "查询设备台账口径") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "SKILL.md",
            f"---\nname: {name}\ndescription: {description}\n---\n\n# skill\n",
        )
        zf.writestr("references/fields.md", "字段说明")
    return buf.getvalue()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "MEMORY_STORE_PATH_SQLITE", str(tmp_path / "main.db"))
    store.reset_for_tests()
    database.reset_for_tests()
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-token")
    monkeypatch.delenv("ADMIN_API_TOKEN", raising=False)
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)
    store.reset_for_tests()
    database.reset_for_tests()


def test_upload_list_overwrite_delete_and_config_delivery(client):
    assert client.get("/admin/api/skills", headers=CONFIG_HEADERS).json()["data"]["skills"] == []

    uploaded = client.post(
        "/admin/api/skills?filename=device-query-guide.zip",
        content=_zip("device-query-guide"),
        headers={**CONFIG_HEADERS, "Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 200
    skill = uploaded.json()["data"]["skill"]
    assert skill["name"] == "device-query-guide"
    assert skill["version"] == 1
    assert skill["original_filename"] == "device-query-guide.zip"
    assert skill["file_count"] == 2
    assert uploaded.json()["data"]["updated"] is False

    listing = client.get("/admin/api/skills", headers=CONFIG_HEADERS).json()["data"]
    assert listing["count"] == 1
    assert listing["skills"][0]["name"] == "device-query-guide"

    conflict = client.post(
        "/admin/api/skills?filename=other.zip",
        content=_zip("device-query-guide", "新的描述"),
        headers=CONFIG_HEADERS,
    )
    assert conflict.status_code == 409
    detail = conflict.json()["detail"]
    assert detail["key"] == "skill_conflict"
    assert detail["skill"]["name"] == "device-query-guide"

    overwritten = client.post(
        "/admin/api/skills?filename=new.zip&overwrite=true",
        content=_zip("device-query-guide", "覆盖后的描述"),
        headers=CONFIG_HEADERS,
    )
    assert overwritten.status_code == 200
    assert overwritten.json()["data"]["skill"]["version"] == 2
    assert overwritten.json()["data"]["updated"] is True

    delivered = store.config_skills()
    assert len(delivered) == 1
    assert delivered[0]["name"] == "device-query-guide"
    assert delivered[0]["description"] == "覆盖后的描述"
    assert delivered[0]["version"] == 2
    assert len(delivered[0]["revision"]) == 64
    assert [item["path"] for item in delivered[0]["files"]] == ["SKILL.md", "references/fields.md"]

    deleted = client.delete("/admin/api/skills/device-query-guide", headers=CONFIG_HEADERS)
    assert deleted.status_code == 200
    assert client.get("/admin/api/skills", headers=CONFIG_HEADERS).json()["data"]["count"] == 0
    assert store.config_skills() == []
    assert client.delete("/admin/api/skills/missing", headers=CONFIG_HEADERS).status_code == 404


def test_upload_rejects_invalid_package_and_requires_config_token(client):
    invalid = client.post(
        "/admin/api/skills?filename=bad.zip",
        content=b"not-a-zip",
        headers=CONFIG_HEADERS,
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"]["key"] == "skill_package"

    unauthorized = client.post(
        "/admin/api/skills?filename=bad.zip",
        content=b"not-a-zip",
        headers={"X-Config-Token": "wrong"},
    )
    assert unauthorized.status_code == 401
    assert client.get("/admin/api/skills").status_code == 401

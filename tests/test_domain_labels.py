# -*- coding: utf-8 -*-
"""业务域展示名配置（config/domain_labels.yaml / utils/domain_labels.py）与 /admin/api/intent 合并。"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin_api import intent as intent_api
from utils import domain_labels


def test_default_config_maps_time_and_business_domains():
    mapping = domain_labels.label_map()
    # 具体中文名由配置维护（可随时改）；这里只保证关键 key 都有展示名
    for key in ("time_query", "weather_query", "security_status", "energy_status"):
        assert mapping.get(key), key
    assert mapping["security_status"] == "安防态势"


def test_unknown_domain_falls_back_to_key():
    assert domain_labels.label_for("not_configured_domain") == "not_configured_domain"


def test_multiple_keys_can_share_one_label(tmp_path, monkeypatch):
    path = tmp_path / "labels.yaml"
    path.write_text(
        "labels:\n"
        "  - label: 时间与天气\n"
        "    keys: [time_query, weather_query]\n"
        "  - label: 安防态势\n"
        "    keys: [security_status]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(domain_labels.ENV_LABELS_FILE, str(path))
    assert domain_labels.label_for("time_query") == "时间与天气"
    assert domain_labels.label_for("weather_query") == "时间与天气"

    mapped = domain_labels.map_domain_rows(
        [
            {"domain": "time_query", "calls": 3},
            {"domain": "weather_query", "calls": 4},
            {"domain": "security_status", "calls": 5},
            {"domain": "mystery", "calls": 1},
        ]
    )
    # 统计按 key 分组：共用同一 label 的两个 key 仍各自一行、分别计数
    assert mapped == [
        {"domain": "security_status", "label": "安防态势", "calls": 5},
        {"domain": "weather_query", "label": "时间与天气", "calls": 4},
        {"domain": "time_query", "label": "时间与天气", "calls": 3},
        {"domain": "mystery", "label": "mystery", "calls": 1},
    ]


def test_missing_or_bad_config_does_not_break(monkeypatch, tmp_path):
    monkeypatch.setenv(domain_labels.ENV_LABELS_FILE, str(tmp_path / "missing.yaml"))
    assert domain_labels.load_label_groups() == []

    broken = tmp_path / "broken.yaml"
    broken.write_text("labels: [not-a-mapping]\n", encoding="utf-8")
    monkeypatch.setenv(domain_labels.ENV_LABELS_FILE, str(broken))
    assert domain_labels.load_label_groups() == []
    # 无配置时原样返回 key
    assert domain_labels.map_domain_rows([{"domain": "security_status", "calls": 2}]) == [
        {"domain": "security_status", "label": "security_status", "calls": 2}
    ]


def test_intent_endpoint_returns_labels_and_merges_counts(monkeypatch, tmp_path):
    path = tmp_path / "labels.yaml"
    path.write_text(
        "labels:\n  - label: 时间与天气\n    keys: [time_query, weather_query]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(domain_labels.ENV_LABELS_FILE, str(path))
    monkeypatch.setattr(
        intent_api,
        "_fetch_one",
        lambda sql, params: {"calls": 8, "domains": 3, "timeouts": 1},
    )
    monkeypatch.setattr(
        intent_api,
        "_fetch_all",
        lambda sql, params: [
            {"domain": "time_query", "calls": 3},
            {"domain": "weather_query", "calls": 4},
            {"domain": "unknown_key", "calls": 1},
        ],
    )
    app = FastAPI()
    app.include_router(intent_api.router)
    response = TestClient(app).get("/admin/api/intent?range=today")
    assert response.status_code == 200
    data = response.json()["data"]
    # by_domain 仍按 key 分组（3 行），只补 label；summary.domains 来自 SQL 的 distinct domain 数
    assert data["summary"]["domains"] == 3
    assert data["by_domain"] == [
        {"domain": "weather_query", "label": "时间与天气", "calls": 4},
        {"domain": "time_query", "label": "时间与天气", "calls": 3},
        {"domain": "unknown_key", "label": "unknown_key", "calls": 1},
    ]

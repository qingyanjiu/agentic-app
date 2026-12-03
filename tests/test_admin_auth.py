# -*- coding: utf-8 -*-
"""运营后台的鉴权规则。

两层：服务令牌（反代注入）+ 页面口令（用户输入）。
这里只测函数级行为，不起 HTTP 服务——依赖函数本身就是 FastAPI 的 dependency，
直接调用即可，返回值/异常就是最终行为。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from admin_api.auth import (
    require_admin_token,
    require_config_access,
    require_config_write,
    require_screen_access,
)


# ============================================================
# 服务令牌（第一层）
# ============================================================

def test_admin_token_skipped_when_not_configured(monkeypatch):
    monkeypatch.delenv("ADMIN_API_TOKEN", raising=False)
    require_admin_token(None)          # 不抛


def test_admin_token_rejects_wrong_value(monkeypatch):
    monkeypatch.setenv("ADMIN_API_TOKEN", "right")
    with pytest.raises(HTTPException) as exc:
        require_admin_token("wrong")
    assert exc.value.status_code == 401


def test_admin_token_accepts_right_value(monkeypatch):
    monkeypatch.setenv("ADMIN_API_TOKEN", "right")
    require_admin_token("right")


# ============================================================
# 大屏口令
# ============================================================

def test_screen_access_requires_token(monkeypatch):
    monkeypatch.setenv("SCREEN_TOKEN", "screen-secret")
    with pytest.raises(HTTPException) as exc:
        require_screen_access(None, None)
    assert exc.value.status_code == 401

    require_screen_access(None, "screen-secret")   # 不抛


def test_screen_access_skipped_when_not_configured(monkeypatch):
    """大屏是只读统计，漏配只是回到改造前的状态。"""
    monkeypatch.delenv("SCREEN_TOKEN", raising=False)
    require_screen_access(None, None)


def test_screen_access_still_checks_admin_token(monkeypatch):
    """第一层不过，第二层对也不放行。"""
    monkeypatch.setenv("ADMIN_API_TOKEN", "admin-secret")
    monkeypatch.setenv("SCREEN_TOKEN", "screen-secret")
    with pytest.raises(HTTPException):
        require_screen_access("wrong", "screen-secret")


# ============================================================
# 配置口令：读放行、写强校验
# ============================================================

def test_config_access_skipped_when_not_configured(monkeypatch):
    monkeypatch.delenv("CONFIG_TOKEN", raising=False)
    require_config_access(None, None)


def test_config_access_rejects_wrong_token(monkeypatch):
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-secret")
    with pytest.raises(HTTPException) as exc:
        require_config_access(None, "nope")
    assert exc.value.status_code == 401


def test_config_write_disabled_when_token_not_configured(monkeypatch):
    """写接口在没配口令时直接 503，不能因为漏配就让改配置敞着。"""
    monkeypatch.delenv("CONFIG_TOKEN", raising=False)
    with pytest.raises(HTTPException) as exc:
        require_config_write(None, None)
    assert exc.value.status_code == 503


def test_config_write_rejects_wrong_token(monkeypatch):
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-secret")
    with pytest.raises(HTTPException) as exc:
        require_config_write(None, "nope")
    assert exc.value.status_code == 401


def test_config_write_accepts_right_token(monkeypatch):
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-secret")
    require_config_write(None, "cfg-secret")


def test_config_write_still_checks_admin_token(monkeypatch):
    monkeypatch.setenv("ADMIN_API_TOKEN", "admin-secret")
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-secret")
    with pytest.raises(HTTPException):
        require_config_write("wrong", "cfg-secret")


def test_screen_and_config_tokens_are_independent(monkeypatch):
    """两把钥匙互不通用：大屏口令打不开配置写。"""
    monkeypatch.setenv("SCREEN_TOKEN", "screen-secret")
    monkeypatch.setenv("CONFIG_TOKEN", "cfg-secret")

    require_screen_access(None, "screen-secret")

    with pytest.raises(HTTPException) as exc:
        require_config_write(None, "screen-secret")
    assert exc.value.status_code == 401

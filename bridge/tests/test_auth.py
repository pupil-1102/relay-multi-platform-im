"""Authentication and start-up guards.

The bridge is the only process holding the operator's WeCom login, so these are
security tests, not just plumbing tests: no token, wrong token, empty configured
token and an unknown driver must all be hard failures.
"""
from __future__ import annotations

import hmac
import os
import subprocess
import sys

import pytest

from support import REPO_ROOT, TOKEN, TOKEN_HEADER, assert_envelope

from bridge.app.config import ConfigError, Settings
from bridge.app.drivers import available_drivers, create_driver

SEND_BODY = {"chat_id": "zhangsan", "chat_type": "direct", "text": "认证测试"}
SEND_FILE_DATA = {"chat_id": "zhangsan", "text": "认证测试文件"}
SEND_FILE_FILES = {"file": ("auth.txt", b"auth-bytes", "text/plain")}

# (id, method, path, params)
ENDPOINTS = [
    ("health", "GET", "/v1/health", None),
    ("self", "GET", "/v1/self", None),
    ("capabilities", "GET", "/v1/capabilities", None),
    ("conversations", "GET", "/v1/conversations", {"limit": 5}),
    ("messages", "GET", "/v1/messages", {"chat_id": "zhangsan"}),
    ("resource", "GET", "/v1/messages/sc:seed-3/resources/res-seed-3", None),
    ("send", "POST", "/v1/send", None),
    ("send-file", "POST", "/v1/send-file", None),
    ("contacts", "GET", "/v1/contacts", {"limit": 5}),
    ("members", "GET", "/v1/conversations/zhangsan/members", None),
]


def call(client, method: str, path: str, params, headers):
    if method == "GET":
        return client.get(path, headers=headers, params=params or {})
    if path == "/v1/send":
        return client.post(path, headers=headers, json=SEND_BODY)
    return client.post(
        path, headers=headers, data=SEND_FILE_DATA, files=SEND_FILE_FILES
    )


@pytest.mark.parametrize("name,method,path,params", ENDPOINTS, ids=[e[0] for e in ENDPOINTS])
def test_missing_token_is_unauthorized(client, name, method, path, params):
    response = call(client, method, path, params, headers={})
    assert response.status_code == 401, (name, response.status_code, response.text)
    assert_envelope(response.json(), code="unauthorized", retryable=False)


@pytest.mark.parametrize("name,method,path,params", ENDPOINTS, ids=[e[0] for e in ENDPOINTS])
def test_wrong_token_is_unauthorized(client, name, method, path, params):
    response = call(
        client, method, path, params, headers={TOKEN_HEADER: "definitely-wrong"}
    )
    assert response.status_code == 401, (name, response.status_code, response.text)
    assert_envelope(response.json(), code="unauthorized", retryable=False)


def test_token_comparison_uses_hmac_compare_digest(client, auth, monkeypatch):
    """A token check that is not constant-time is a contract violation."""
    calls: list[tuple[bytes, bytes]] = []
    original = hmac.compare_digest

    def spy(left, right):  # noqa: ANN001 - transparent wrapper
        calls.append((left, right))
        return original(left, right)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    response = client.get("/v1/health", headers=auth)
    assert response.status_code == 200
    assert calls, "未调用 hmac.compare_digest：token 比较不是常量时间"
    left, right = calls[0]
    assert TOKEN.encode("utf-8") in (left, right)
    assert isinstance(left, bytes) and isinstance(right, bytes)


def test_empty_configured_token_fails_startup(tmp_root):
    """Importing the ASGI entry point with an empty BRIDGE_TOKEN must abort."""
    env = os.environ.copy()
    env.pop("BRIDGE_DB_PATH", None)
    env["BRIDGE_TOKEN"] = ""
    completed = subprocess.run(
        [sys.executable, "-c", "import bridge.app.main"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert completed.returncode != 0, "BRIDGE_TOKEN 为空时进程不应正常退出"
    output = (completed.stderr or "") + (completed.stdout or "")
    assert "BRIDGE_TOKEN" in output, output
    assert "wecom-bridge" in output, output


@pytest.mark.parametrize("token", ["", "   ", "\t\n"])
def test_settings_rejects_blank_token(token, tmp_root):
    with pytest.raises(ConfigError):
        Settings(
            token=token, driver="mock", db_path=tmp_root / "x" / "registry.sqlite3"
        )
    with pytest.raises(ConfigError):
        Settings.from_env({"BRIDGE_TOKEN": token})


def test_settings_reads_documented_environment():
    settings = Settings.from_env(
        {
            "BRIDGE_TOKEN": "abc",
            "BRIDGE_DRIVER": "Mock",
            "BRIDGE_DB_PATH": "bridge-data/registry.sqlite3",
            "BRIDGE_MAX_FILE_BYTES": "1024",
            "BRIDGE_MOCK_LOGGED_IN": "false",
            "BRIDGE_PORT": "8899",
        }
    )
    assert settings.driver_name == "mock"
    assert settings.max_file_bytes == 1024
    assert settings.mock_logged_in is False
    assert settings.port == 8899
    assert settings.db_path.name == "registry.sqlite3"
    assert "bridge-data" in str(settings.db_path)


def test_unknown_driver_fails_fast(tmp_root):
    settings = Settings(
        token=TOKEN, driver="does-not-exist", db_path=tmp_root / "x" / "registry.sqlite3"
    )
    with pytest.raises(ConfigError):
        create_driver(settings)
    assert "mock" in available_drivers()


def test_empty_driver_name_fails_fast(tmp_root):
    with pytest.raises(ConfigError):
        Settings(
            token=TOKEN, driver="  ", db_path=tmp_root / "x" / "registry.sqlite3"
        )

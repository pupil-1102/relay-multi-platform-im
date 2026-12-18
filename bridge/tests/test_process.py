"""Black-box tests against a real uvicorn process.

``.venv\\Scripts\\python.exe -m uvicorn bridge.app.main:app --port 8790`` is the
documented deployment command. These tests prove that exact command works with
``BRIDGE_DRIVER=mock`` and that the HTTP surface — not just an in-process
TestClient — implements the contract.
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid

from support import (
    REPO_ROOT,
    TOKEN_HEADER,
    assert_capabilities,
    assert_envelope,
    assert_health,
    assert_message,
    assert_self,
    free_port,
)


def headers_for(token: str) -> dict[str, str]:
    return {TOKEN_HEADER: token}


def test_uvicorn_serves_all_endpoints_over_http(running_bridge, bridge_http, tmp_root):
    db_path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    with running_bridge(db_path) as (base_url, token):
        headers = headers_for(token)

        health = bridge_http.get(f"{base_url}/v1/health", headers=headers)
        assert health.status_code == 200
        assert_health(health.json())
        assert health.json()["ok"] is True

        self_info = bridge_http.get(f"{base_url}/v1/self", headers=headers)
        assert self_info.status_code == 200
        assert_self(self_info.json())

        capabilities = bridge_http.get(f"{base_url}/v1/capabilities", headers=headers)
        assert capabilities.status_code == 200
        assert_capabilities(capabilities.json())

        conversations = bridge_http.get(
            f"{base_url}/v1/conversations", headers=headers, params={"limit": 50}
        )
        assert conversations.status_code == 200
        assert conversations.json()["items"]

        messages = bridge_http.get(
            f"{base_url}/v1/messages",
            headers=headers,
            params={"chat_id": "zhangsan", "limit": 50},
        )
        assert messages.status_code == 200
        for item in messages.json()["items"]:
            assert_message(item)
        image = next(item for item in messages.json()["items"] if item["resources"])
        resource = image["resources"][0]
        download = bridge_http.get(
            f"{base_url}/v1/messages/{image['msg_id']}/resources/{resource['resource_id']}",
            headers=headers,
        )
        assert download.status_code == 200
        assert download.headers["content-type"].startswith("image/png")
        assert "filename*=UTF-8''" in download.headers["content-disposition"]

        contacts = bridge_http.get(f"{base_url}/v1/contacts", headers=headers)
        assert contacts.status_code == 200 and contacts.json()["items"]

        members = bridge_http.get(
            f"{base_url}/v1/conversations/group_demo/members", headers=headers
        )
        assert members.status_code == 200 and members.json()["items"]

        sent = bridge_http.post(
            f"{base_url}/v1/send",
            headers=headers,
            json={
                "chat_id": "zhangsan",
                "chat_type": "direct",
                "text": "真实进程发送",
                "client_msg_id": "uvicorn-1",
            },
        )
        assert sent.status_code == 200
        msg_id = sent.json()["msg_id"]
        readback = bridge_http.get(
            f"{base_url}/v1/messages",
            headers=headers,
            params={"chat_id": "zhangsan", "limit": 50},
        ).json()["items"]
        assert any(item["msg_id"] == msg_id for item in readback)

        uploaded = bridge_http.post(
            f"{base_url}/v1/send-file",
            headers=headers,
            data={"chat_id": "zhangsan", "text": "真实进程文件"},
            files={"file": ("进程.txt", b"uvicorn-file", "text/plain")},
        )
        assert uploaded.status_code == 200
        assert uploaded.json()["caption_msg_id"]


def test_uvicorn_rejects_wrong_token(running_bridge, bridge_http, tmp_root):
    db_path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    with running_bridge(db_path) as (base_url, token):
        for path in ("/v1/health", "/v1/self", "/v1/conversations"):
            response = bridge_http.get(
                f"{base_url}{path}", headers={TOKEN_HEADER: "wrong"}
            )
            assert response.status_code == 401, path
            assert_envelope(response.json(), code="unauthorized", retryable=False)
        assert bridge_http.get(f"{base_url}/v1/health").status_code == 401


def test_uvicorn_logged_out_mode(running_bridge, bridge_http, tmp_root):
    db_path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    with running_bridge(db_path, extra_env={"BRIDGE_MOCK_LOGGED_IN": "false"}) as (
        base_url,
        token,
    ):
        headers = headers_for(token)
        health = bridge_http.get(f"{base_url}/v1/health", headers=headers)
        assert health.status_code == 200
        payload = health.json()
        assert payload["ok"] is False and payload["logged_in"] is False
        assert payload["state"] == "login_required"

        self_info = bridge_http.get(f"{base_url}/v1/self", headers=headers)
        assert self_info.status_code == 401
        assert_envelope(self_info.json(), code="logged_out", retryable=False)


def test_uvicorn_exits_when_bridge_token_is_empty(tmp_root):
    port = free_port()
    env = os.environ.copy()
    env["BRIDGE_TOKEN"] = ""
    env["BRIDGE_DRIVER"] = "mock"
    env.pop("BRIDGE_DB_PATH", None)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "bridge.app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert completed.returncode != 0, "BRIDGE_TOKEN 为空时 uvicorn 不应启动成功"
    output = (completed.stderr or "") + (completed.stdout or "")
    assert "BRIDGE_TOKEN" in output, output

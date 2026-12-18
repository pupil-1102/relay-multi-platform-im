"""Shared, dependency-free fixtures for the bridge contract tests.

Two rules from the repo's existing test setup are respected:

* never use ``pytest``'s ``tmp_path`` (its numbered temp dirs are not removable
  in this environment) — scratch state lives under ``.tmp/`` and is removed in a
  session finaliser;
* tests run from the repository root, so the repo root is prepended to
  ``sys.path`` before importing ``bridge.*``.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = Path(__file__).resolve().parent
for _entry in (str(REPO_ROOT), str(TESTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from bridge.app.config import Settings  # noqa: E402
from bridge.app.factory import create_app  # noqa: E402
from support import TOKEN, TOKEN_HEADER, free_port  # noqa: E402


@pytest.fixture(scope="session")
def tmp_root() -> Iterator[Path]:
    base = REPO_ROOT / ".tmp" / f"wecom-bridge-tests-{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def db_path(tmp_root: Path) -> Path:
    return tmp_root / uuid.uuid4().hex / "registry.sqlite3"


@pytest.fixture
def settings(db_path: Path) -> Settings:
    return Settings(token=TOKEN, driver="mock", db_path=db_path)


@pytest.fixture
def client_factory(tmp_root: Path):
    """Factory that builds isolated bridge apps (fresh SQLite per instance)."""
    opened: list[TestClient] = []

    def factory(
        *,
        settings: Settings | None = None,
        driver=None,
        token: str = TOKEN,
        **overrides,
    ) -> TestClient:
        if settings is None:
            values: dict = {
                "token": token,
                "driver": "mock",
                "db_path": tmp_root / uuid.uuid4().hex / "registry.sqlite3",
            }
            values.update(overrides)
            settings = Settings(**values)
        app = create_app(settings, driver=driver)
        client = TestClient(app, raise_server_exceptions=False)
        opened.append(client)
        return client

    yield factory
    for client in opened:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - best effort teardown
            pass


@pytest.fixture
def client(client_factory) -> TestClient:
    return client_factory()


@pytest.fixture
def auth() -> dict[str, str]:
    return {TOKEN_HEADER: TOKEN}


# --------------------------------------------------------------- subprocesses


def _wait_for_health(process: subprocess.Popen[str], base_url: str, token: str) -> None:
    deadline = time.monotonic() + 30.0
    last_error = ""
    with httpx.Client(trust_env=False, timeout=1.0) as probe:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = ""
                try:
                    output, _ = process.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                raise AssertionError(
                    f"bridge 子进程提前退出（exit={process.returncode}）\n{output}"
                )
            try:
                response = probe.get(
                    f"{base_url}/v1/health", headers={TOKEN_HEADER: token}
                )
                if response.status_code == 200:
                    return
                last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            except httpx.HTTPError as exc:
                last_error = repr(exc)
            time.sleep(0.15)
    raise AssertionError(f"bridge 子进程 30s 内未就绪: {last_error}")


def _stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


@contextmanager
def spawn_bridge(
    db_path: Path, *, token: str = TOKEN, extra_env: dict[str, str] | None = None
) -> Iterator[tuple[str, str]]:
    """Start a real ``uvicorn`` bridge process and yield ``(base_url, token)``."""
    port = free_port()
    env = os.environ.copy()
    env.update(
        {
            "BRIDGE_TOKEN": token,
            "BRIDGE_DRIVER": "mock",
            "BRIDGE_DB_PATH": str(db_path),
            "BRIDGE_MOCK_LOGGED_IN": "true",
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if extra_env:
        env.update(extra_env)
    process = subprocess.Popen(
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
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_for_health(process, base_url, token)
        yield base_url, token
    finally:
        _stop(process)


@pytest.fixture
def running_bridge(tmp_root: Path):
    """Factory fixture: ``with running_bridge(db_path) as (base_url, token)``."""

    @contextmanager
    def factory(
        db_path: Path | None = None,
        *,
        token: str = TOKEN,
        extra_env: dict[str, str] | None = None,
    ):
        path = db_path or (tmp_root / uuid.uuid4().hex / "registry.sqlite3")
        with spawn_bridge(path, token=token, extra_env=extra_env) as pair:
            yield pair

    return factory


@pytest.fixture
def bridge_http() -> Iterator[httpx.Client]:
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        yield client

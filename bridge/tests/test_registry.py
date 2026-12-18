"""Registry repair coverage: whitelist, concurrency, retention, migration, busy."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from support import assert_envelope

from bridge.app.drivers.base import DriverMessagePage
from bridge.app.drivers.mock import MockDriver
from bridge.app.errors import BridgeError
from bridge.app.registry import SqliteRegistry, safe_msg_id_for

SAFE_MSG_ID = re.compile(r"sc:[A-Za-z0-9_.:-]{1,176}")


def registry_at(tmp_root) -> tuple[SqliteRegistry, object]:
    path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    return SqliteRegistry(path), path


# --------------------------------------------------------- native id whitelist


def test_safe_native_id_is_embedded_verbatim(tmp_root):
    registry, _ = registry_at(tmp_root)
    msg_id = registry.resolve(
        driver="d", native_id="abc-123_x.y:z", logical_key="ignored"
    )
    assert msg_id == "sc:abc-123_x.y:z"
    assert registry.lookup_native(driver="d", msg_id=msg_id) == "abc-123_x.y:z"
    assert safe_msg_id_for("d", "abc-123_x.y:z", "ignored") == msg_id


@pytest.mark.parametrize(
    "native",
    ["a/b", "a\\b", "a b", "a\nb", "a\x00b", "x" * 200, "报表.png"],
    ids=["slash", "backslash", "space", "newline", "nul", "overlong", "unicode"],
)
def test_unsafe_native_id_falls_back_to_digest(tmp_root, native):
    registry, _ = registry_at(tmp_root)
    msg_id = registry.resolve(driver="d", native_id=native, logical_key="key")
    assert SAFE_MSG_ID.fullmatch(msg_id), msg_id
    assert msg_id != "sc:" + native
    assert registry.resolve(driver="d", native_id=native, logical_key="key") == msg_id
    assert registry.lookup_native(driver="d", msg_id=msg_id) == native
    # deterministic pure helper mirrors the persisted result
    assert safe_msg_id_for("d", native, "key") == msg_id


# --------------------------------------------------- weird native id downloads


class WeirdNativeDriver(MockDriver):
    """Reports a hostile-looking native id but can still resolve it back."""

    weird = "weird/id\\name with space\nand\x00nul"

    async def list_messages(self, **kwargs):  # noqa: ANN003
        page = await super().list_messages(**kwargs)
        items = []
        for message in page.items:
            if message.native_id == "seed-3":
                items.append(replace(message, native_id=self.weird, logical_key=None))
            else:
                items.append(message)
        return DriverMessagePage(items=items, next_cursor=page.next_cursor)

    async def read_resource(self, *, native_msg_id, resource_id):
        if native_msg_id == self.weird:
            native_msg_id = "seed-3"
        return await super().read_resource(
            native_msg_id=native_msg_id, resource_id=resource_id
        )


def test_weird_native_id_message_is_addressable(client_factory, settings, auth):
    client = client_factory(
        settings=settings, driver=WeirdNativeDriver(db_path=settings.db_path)
    )
    messages = client.get(
        "/v1/messages", headers=auth, params={"chat_id": "zhangsan"}
    )
    assert messages.status_code == 200, messages.text
    items = messages.json()["items"]
    image = next(item for item in items if item["resources"])
    assert SAFE_MSG_ID.fullmatch(image["msg_id"]), image["msg_id"]
    resource = image["resources"][0]
    download = client.get(
        f"/v1/messages/{image['msg_id']}/resources/{resource['resource_id']}",
        headers=auth,
    )
    assert download.status_code == 200, download.text
    assert download.content.startswith(b"\x89PNG")


# -------------------------------------------------------------- concurrency


def test_two_registries_concurrent_resolve_1000(tmp_root):
    path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    first = SqliteRegistry(path)
    second = SqliteRegistry(path)
    results: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(registry: SqliteRegistry, prefix: str) -> None:
        for index in range(500):
            try:
                msg_id = registry.resolve(
                    driver="d",
                    native_id=f"{prefix}-{index}",
                    logical_key=f"{prefix}-{index}",
                )
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                with lock:
                    errors.append(exc)
                return
            with lock:
                results.append(msg_id)

    threads = [
        threading.Thread(target=worker, args=(first, "a")),
        threading.Thread(target=worker, args=(second, "b")),
    ]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    elapsed = time.monotonic() - started

    assert not errors, errors
    assert len(results) == 1000, len(results)
    assert len(set(results)) == 1000, "并发分配出现重复 msg_id"
    assert elapsed < 90
    with sqlite3.connect(path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM msg_ids").fetchone()[0]
        duplicates = connection.execute(
            "SELECT msg_id, COUNT(*) FROM msg_ids GROUP BY msg_id HAVING COUNT(*) > 1"
        ).fetchall()
    assert count == 1000
    assert duplicates == []


# ---------------------------------------------------------------- retention


def test_purge_removes_only_old_rows(tmp_root):
    registry, path = registry_at(tmp_root)
    old_msg = registry.resolve(driver="d", native_id="old", logical_key="k-old")
    new_msg = registry.resolve(driver="d", native_id="new", logical_key="k-new")
    registry.put_receipt(
        driver="d",
        client_msg_id="receipt-old",
        kind="text",
        msg_id=old_msg,
        response={"msg_id": old_msg, "ts": "2026-01-01T00:00:00.000+00:00", "quote_applied": False},
    )
    registry.put_receipt(
        driver="d",
        client_msg_id="receipt-new",
        kind="text",
        msg_id=new_msg,
        response={"msg_id": new_msg, "ts": "2026-01-01T00:00:00.000+00:00", "quote_applied": False},
    )
    old_stamp = (datetime.now(UTC) - timedelta(days=40)).isoformat(
        timespec="milliseconds"
    )
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE msg_ids SET allocated_at = ? WHERE msg_id = ?", (old_stamp, old_msg)
        )
        connection.execute(
            "UPDATE send_receipts SET created_at = ? WHERE client_msg_id = ?",
            (old_stamp, "receipt-old"),
        )
        connection.commit()

    removed = registry.purge(msg_retention_days=30, receipt_retention_days=7)
    assert removed == (1, 1), removed
    assert registry.lookup_native(driver="d", msg_id=new_msg) == "new"
    assert registry.get_receipt(driver="d", client_msg_id="receipt-new") is not None
    assert registry.get_receipt(driver="d", client_msg_id="receipt-old") is None
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM msg_ids").fetchone()[0] == 1
        assert (
            connection.execute("SELECT COUNT(*) FROM send_receipts").fetchone()[0] == 1
        )


def test_purge_is_noop_when_retention_disabled(tmp_root):
    registry, _ = registry_at(tmp_root)
    msg_id = registry.resolve(driver="d", native_id="keep", logical_key="keep")
    assert registry.purge(msg_retention_days=0, receipt_retention_days=0) == (0, 0)
    assert registry.lookup_native(driver="d", msg_id=msg_id) == "keep"


# ------------------------------------------------------------- schema upgrade


def test_legacy_receipt_table_is_migrated(tmp_root):
    path = tmp_root / uuid.uuid4().hex / "registry.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE send_receipts (
                driver TEXT NOT NULL,
                client_msg_id TEXT NOT NULL,
                msg_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (driver, client_msg_id)
            );
            """
        )
        connection.execute(
            "INSERT INTO send_receipts VALUES (?, ?, ?, ?, ?)",
            (
                "mock",
                "legacy-text",
                "sc:legacy-text",
                json.dumps(
                    {
                        "msg_id": "sc:legacy-text",
                        "ts": "2026-01-01T00:00:00.000+00:00",
                        "quote_applied": False,
                    }
                ),
                "2026-01-01T00:00:00.000+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO send_receipts VALUES (?, ?, ?, ?, ?)",
            (
                "mock",
                "legacy-file",
                "sc:legacy-file",
                json.dumps(
                    {
                        "msg_id": "sc:legacy-file",
                        "ts": "2026-01-01T00:00:00.000+00:00",
                        "caption_msg_id": "sc:legacy-caption",
                    }
                ),
                "2026-01-01T00:00:00.000+00:00",
            ),
        )
        connection.commit()

    registry = SqliteRegistry(path)
    text = registry.get_receipt(driver="mock", client_msg_id="legacy-text")
    assert text is not None
    assert text["kind"] == "text"
    assert text["response"]["msg_id"] == "sc:legacy-text"
    file_receipt = registry.get_receipt(driver="mock", client_msg_id="legacy-file")
    assert file_receipt is not None
    assert file_receipt["kind"] == "file"
    assert file_receipt["response"]["caption_msg_id"] == "sc:legacy-caption"
    # new writes work against the migrated table, including both kinds.
    registry.put_receipt(
        driver="mock",
        client_msg_id="fresh",
        kind="file",
        msg_id="sc:fresh",
        response={"msg_id": "sc:fresh", "ts": "x", "caption_msg_id": None},
    )
    fresh = registry.get_receipt(driver="mock", client_msg_id="fresh")
    assert fresh is not None and fresh["kind"] == "file"


# ------------------------------------------------------------ busy → BridgeError


def test_locked_database_becomes_clear_bridge_error(tmp_root, monkeypatch):
    """A busy read maps to the read vocabulary, not a generic 500 (R2)."""
    registry, _ = registry_at(tmp_root)

    def locked(*, busy_timeout=None):  # noqa: ANN001 - fake connect
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(registry, "_connect", locked)
    with pytest.raises(BridgeError) as excinfo:
        registry.resolve(driver="d", native_id="n", logical_key="k")
    assert excinfo.value.code == "client_not_running"
    assert excinfo.value.status_code == 503
    assert excinfo.value.retryable is True


def test_weird_native_envelope_under_http(client_factory, settings, auth):
    """The skip/return contract still produces a contract envelope on bad input."""
    client = client_factory(settings=settings)
    response = client.get(
        "/v1/messages", headers=auth, params={"chat_id": ".."}
    )
    assert response.status_code == 400
    assert_envelope(response.json(), code="bad_request", retryable=False)

"""Driver abstraction: async protocol, registry, environment-based switching.

The point of the abstraction is that swapping the implementation is a deployment
change (``BRIDGE_DRIVER``), not a code change in routes or the contract layer.
"""
from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime

import pytest

from support import TOKEN

from bridge.app.config import ConfigError, Settings
from bridge.app.drivers import (
    DRIVER_FACTORIES,
    Driver,
    MockDriver,
    available_drivers,
    create_driver,
    register_driver,
)
from bridge.app.drivers.base import DriverMessage

PROTOCOL_METHODS = [
    "close",
    "health",
    "self_info",
    "capabilities",
    "list_conversations",
    "list_messages",
    "read_resource",
    "send_text",
    "send_file",
    "list_contacts",
    "list_members",
]


def test_mock_driver_satisfies_async_protocol(db_path):
    driver = MockDriver(db_path=db_path)
    assert isinstance(driver, Driver)
    assert driver.name == "mock"
    for method in PROTOCOL_METHODS:
        implementation = getattr(MockDriver, method)
        assert inspect.iscoroutinefunction(implementation), f"{method} 必须是 async"


def test_protocol_snapshot_via_asyncio_run(db_path):
    driver = MockDriver(db_path=db_path)

    async def snapshot():
        health = await driver.health()
        info = await driver.self_info()
        caps = await driver.capabilities()
        conversations = await driver.list_conversations(since=None, limit=50)
        page = await driver.list_messages(
            chat_id="zhangsan", since=None, limit=50, cursor=None
        )
        contacts = await driver.list_contacts(query="", limit=200)
        members = await driver.list_members(chat_id="group_demo")
        await driver.close()
        return health, info, caps, conversations, page, contacts, members

    health, info, caps, conversations, page, contacts, members = asyncio.run(
        snapshot()
    )
    assert health.state == "running" and health.logged_in is True
    assert info.userid == "owner_wx"
    assert caps.profile == "bridge" and caps.stable_ids is True
    assert conversations and page.items and contacts and members
    assert all(message.native_id for message in page.items)


def test_driver_selected_by_environment_variable(db_path):
    settings = Settings.from_env(
        {
            "BRIDGE_TOKEN": TOKEN,
            "BRIDGE_DRIVER": "mock",
            "BRIDGE_DB_PATH": str(db_path),
        }
    )
    driver = create_driver(settings)
    assert isinstance(driver, MockDriver)
    assert driver.name == "mock"


def test_registering_a_driver_makes_it_selectable(db_path):
    class CustomDriver(MockDriver):
        name = "custom-test"

    register_driver("custom-test", lambda settings: CustomDriver(db_path=settings.db_path))
    try:
        settings = Settings(
            token=TOKEN, driver="custom-test", db_path=db_path
        )
        driver = create_driver(settings)
        assert isinstance(driver, CustomDriver)
        assert driver.name == "custom-test"
    finally:
        DRIVER_FACTORIES.pop("custom-test", None)


def test_unknown_driver_reports_registered_names(db_path):
    settings = Settings(token=TOKEN, driver="nope", db_path=db_path)
    with pytest.raises(ConfigError) as excinfo:
        create_driver(settings)
    message = str(excinfo.value)
    assert "nope" in message
    assert "mock" in message


def test_registry_contains_mock_driver():
    assert "mock" in available_drivers()
    assert "mock" in DRIVER_FACTORIES


def test_driver_message_requires_stable_identity():
    with pytest.raises(ValueError):
        DriverMessage(
            chat_id="c",
            chat_type="direct",
            sender_id="s",
            sender_name="n",
            is_self=False,
            type="text",
            text="",
            ts=datetime.now(UTC),
            ts_precision="ms",
        )


def test_mock_driver_logged_out_state(db_path):
    driver = MockDriver(db_path=db_path, logged_in=False)

    async def read():
        return await driver.health()

    health = asyncio.run(read())
    assert health.logged_in is False
    assert health.state == "login_required"

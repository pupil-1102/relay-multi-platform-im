"""Offline tests for the Windows OCR driver (no WeCom client, no PowerShell).

Every read is driven by the real capture fixtures in ``bridge/tests/fixtures/``;
the write path is exercised through injected capture/write callables so no mouse
or keyboard event is ever produced by the test suite.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import re
from pathlib import Path

import pytest

from support import TOKEN, assert_envelope

from bridge.app.config import Settings
from bridge.app.drivers import create_driver
from bridge.app.drivers.base import Driver
from bridge.app.drivers.windows_ocr import WindowsOcrDriver
from bridge.app.drivers.windows_ocr_layout import (
    CHAT_MIN_X,
    CONVERSATION_LIST_MAX_X,
    LEFT_NAV_MAX_X,
    OcrFormatError,
    chat_id_for_name,
    chat_title,
    column_of,
    message_logical_key,
    normalize_text,
    parse_capture,
    scan_chat_messages,
    scan_conversations,
)
from bridge.app.errors import BridgeError

FIXTURES = Path(__file__).resolve().parent / "fixtures"
LIST_FIXTURE = "ocr_list_1444x814.json"
CHAT_FIXTURE = "ocr_chat_1080x760.json"
CHAT_NAME = "企业微信团队"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8-sig"))


def list_capture() -> dict:
    return load_fixture(LIST_FIXTURE)


def chat_capture() -> dict:
    return load_fixture(CHAT_FIXTURE)


class FakeCapture:
    """Async stand-in for the PowerShell capture; records click/no_ocr calls."""

    def __init__(self, payloads: list[dict]) -> None:
        self.payloads = list(payloads)
        self.calls: list[tuple[tuple[int, int] | None, bool]] = []

    async def __call__(
        self, click: tuple[int, int] | None = None, *, no_ocr: bool = False
    ) -> dict:
        self.calls.append((click, no_ocr))
        if not self.payloads:
            raise AssertionError("FakeCapture ran out of payloads")
        return self.payloads.pop(0)


class FakeWriter:
    """Records the controlled write actions without touching the desktop."""

    def __init__(self) -> None:
        self.steps: list[tuple[str, str | None]] = []

    async def __call__(self, kind: str, payload: str | None) -> None:
        self.steps.append((kind, payload))


class SleepRecorder:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def make_driver(
    *,
    allow_write: bool = False,
    payloads: list[dict] | None = None,
    writer: FakeWriter | None = None,
    sleeps: SleepRecorder | None = None,
    capture: object | None = None,
    clock=None,  # noqa: ANN001
):
    recorder = sleeps or SleepRecorder()
    driver = WindowsOcrDriver(
        allow_write=allow_write,
        capture=capture or FakeCapture(payloads or []),
        write_action=writer or FakeWriter(),
        sleep=recorder,
        rng=lambda low, high: (low + high) / 2.0,
        clock=clock or (lambda: 1000.0),
        action_delay_range=(1.5, 4.0),
        cooldown_seconds=60.0,
    )
    return driver, recorder


# ---------------------------------------------------------------- layout unit


def test_normalize_text_removes_only_cjk_spaces():
    assert normalize_text("文 件 传 输 助 手") == "文件传输助手"
    assert normalize_text("你 好 a b 世 界") == "你好 a b 世界"
    assert normalize_text("4 分 钟 前") == "4 分钟前"
    assert normalize_text("  plain ascii  ") == "plain ascii"


def test_column_classification_uses_left_edges():
    capture = parse_capture(list_capture())
    by_text = {line.text: line for line in capture.lines}
    assert column_of(by_text["助 理"]) == "nav"
    assert by_text["助 理"].x1 < LEFT_NAV_MAX_X
    list_line = next(
        line
        for line in capture.lines
        if line.text == "文 件 传 输 助 手"
    )
    assert column_of(list_line) == "list"
    assert LEFT_NAV_MAX_X <= list_line.x1 < CONVERSATION_LIST_MAX_X
    chat_line = next(
        line
        for line in capture.lines
        if line.text == "企 业 微 信 团 队" and line.x1 >= CHAT_MIN_X
    )
    assert column_of(chat_line) == "chat"


def test_rows_merge_preview_and_timestamp_on_one_baseline():
    capture = parse_capture(list_capture())
    rows = capture.rows("list")
    merged = [row for row in rows if len(row.lines) >= 2]
    assert merged, "同一视觉行的预览与时间戳应被聚成一行"
    assert any("分钟前" in normalize_text(row.text) for row in merged)


def test_parse_capture_reads_metadata_and_lines():
    payload = chat_capture()
    capture = parse_capture(payload)
    assert capture.ok is True
    assert (capture.width, capture.height) == (
        int(payload["width"]),
        int(payload["height"]),
    )
    assert capture.rect_left == int(payload["rect"]["left"])
    assert capture.rect_top == int(payload["rect"]["top"])
    assert len(capture.lines) == 29
    with pytest.raises(OcrFormatError):
        parse_capture({"ok": True})
    not_ok = parse_capture({"ok": False, "error": "no_window", "message": "x"})
    assert not_ok.ok is False and not_ok.lines == ()


def test_conversation_list_parsing_from_fixture():
    scan = scan_conversations(parse_capture(list_capture()))
    names = [candidate.name for candidate in scan.candidates]
    assert names == [
        "文件传输助手",
        "企业微信团队",
        "行业资讯",
        "智能机器人",
        "re | ay 平台 BOT",
    ]
    first = scan.candidates[0]
    # click point is the centre of the OCR name box, never a fixed coordinate.
    assert (first.click_x, first.click_y) == (334, 172)
    for candidate in scan.candidates:
        assert re.fullmatch(r"name:[0-9a-f]{16}", candidate.chat_id)
        assert candidate.chat_id == chat_id_for_name(candidate.name)
    assert chat_id_for_name("企业微信团队") == (
        "name:" + hashlib.sha1("企业微信团队".encode("utf-8")).hexdigest()[:16]
    )


def test_duplicate_conversation_keeps_topmost_and_warns():
    payload = {
        "ok": True,
        "width": 1080,
        "height": 760,
        "rect": {"left": 0, "top": 0},
        "lines": [
            {"x1": 200, "y1": 100, "x2": 300, "y2": 120, "text": "张 三"},
            {"x1": 200, "y1": 125, "x2": 300, "y2": 145, "text": "你 好"},
            {"x1": 506, "y1": 125, "x2": 580, "y2": 145, "text": "5 分 钟 前"},
            {"x1": 200, "y1": 250, "x2": 300, "y2": 270, "text": "张 三"},
            {"x1": 200, "y1": 275, "x2": 300, "y2": 295, "text": "see you"},
            {"x1": 506, "y1": 275, "x2": 580, "y2": 295, "text": "昨 天"},
        ],
    }
    warnings: list[str] = []
    scan = scan_conversations(parse_capture(payload), warn=warnings.append)
    assert len(scan.candidates) == 1
    assert scan.candidates[0].name == "张三"
    assert (scan.candidates[0].click_x, scan.candidates[0].click_y) == (250, 110)
    assert warnings and "duplicate conversation name" in warnings[0]
    assert scan.warnings == tuple(warnings)


def test_chat_title_and_messages_from_fixture():
    capture = parse_capture(chat_capture())
    assert chat_title(capture) == CHAT_NAME
    messages = scan_chat_messages(capture)
    assert len(messages) == 6
    assert all(message.is_self is False for message in messages)
    assert messages[0].text.startswith("你正在")
    assert [message.y for message in messages] == sorted(
        message.y for message in messages
    )


def test_self_detection_uses_55_percent_of_chat_width():
    payload = {
        "ok": True,
        "width": 1080,
        "height": 760,
        "rect": {"left": 0, "top": 0},
        "lines": [
            {"x1": 653, "y1": 50, "x2": 900, "y2": 80, "text": "目 标 会 话"},
            # chat width = 1080-640 = 440; 55% = 242 -> x1 882 is the boundary.
            {"x1": 882, "y1": 150, "x2": 1000, "y2": 170, "text": "边 界"},
            {"x1": 883, "y1": 250, "x2": 1000, "y2": 270, "text": "右 边"},
        ],
    }
    messages = scan_chat_messages(parse_capture(payload))
    assert [message.is_self for message in messages] == [False, True]


def test_layout_module_is_pure_and_offline():
    import bridge.app.drivers.windows_ocr_layout as layout

    source = Path(layout.__file__).read_text(encoding="utf-8")
    for forbidden in (
        "ctypes",
        "win32",
        "pywinauto",
        "uiautomation",
        "subprocess",
        "Windows.Media",
    ):
        assert forbidden not in source, f"layout 模块不应依赖 {forbidden}"


def test_message_logical_key_is_direction_specific_and_stable():
    peer = message_logical_key("name:abc", "你 好", is_self=False)
    own = message_logical_key("name:abc", "你 好", is_self=True)
    assert peer != own
    assert peer == message_logical_key("name:abc", "你好", is_self=False)
    assert peer.startswith("ocr:name:abc:peer:")


# --------------------------------------------------------------- driver unit


def test_driver_capabilities_are_honest():
    driver, _ = make_driver()
    caps = asyncio.run(driver.capabilities())
    assert caps.profile == "uia"
    assert caps.stable_ids is False
    assert caps.per_message_ts is False
    assert caps.history_backfill == "none"
    # OCR only sees pixels and cannot return attachment bytes, so the driver
    # must not claim file_original (read_resource rejects downloads).
    assert caps.file_original is False
    assert caps.send_receipt is False
    assert caps.quote_reply is False
    assert caps.mentions is False
    assert caps.contacts == "conversation_derived"
    assert caps.group_members is False


def test_driver_satisfies_async_protocol():
    driver, _ = make_driver()
    assert isinstance(driver, Driver)
    for method in (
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
        "close",
    ):
        assert inspect.iscoroutinefunction(getattr(WindowsOcrDriver, method))


def test_driver_conversations_are_built_from_fixture():
    driver, _ = make_driver(payloads=[list_capture()])
    conversations = asyncio.run(
        driver.list_conversations(since=None, limit=50)
    )
    assert len(conversations) == 5
    assert conversations[1].chat_id == chat_id_for_name(CHAT_NAME)
    assert conversations[1].chat_type == "group"
    assert conversations[1].last_msg_at is None

    driver_limited, _ = make_driver(payloads=[list_capture()])
    limited = asyncio.run(driver_limited.list_conversations(since=None, limit=2))
    assert len(limited) == 2


def test_driver_messages_are_batch_stamped_and_logically_identified():
    driver, _ = make_driver(payloads=[list_capture(), chat_capture()])
    page = asyncio.run(
        driver.list_messages(
            chat_id=chat_id_for_name(CHAT_NAME), since=None, limit=50, cursor=None
        )
    )
    assert page.next_cursor is None
    assert len(page.items) == 6
    timestamps = {item.ts for item in page.items}
    assert len(timestamps) == 1, "OCR 整批只应有一个采集时间，不伪造逐条时间"
    for item in page.items:
        assert item.chat_id == chat_id_for_name(CHAT_NAME)
        assert item.ts_precision == "batch"
        assert item.native_id is None
        assert item.logical_key and item.logical_key.startswith("ocr:")
        assert item.is_self is False
        assert item.sender_id == "peer"


def test_driver_contacts_and_members():
    driver, _ = make_driver(payloads=[list_capture()])
    contacts = asyncio.run(driver.list_contacts(query="企业", limit=50))
    assert [contact.name for contact in contacts] == ["企业微信团队"]
    assert contacts[0].userid == chat_id_for_name(CHAT_NAME)

    driver_all, _ = make_driver(payloads=[list_capture()])
    assert len(asyncio.run(driver_all.list_contacts(query="", limit=50))) == 5
    assert list(asyncio.run(driver.list_members(chat_id="name:abc"))) == []


def test_driver_health_reports_running_and_missing_window():
    driver, _ = make_driver(payloads=[list_capture()])
    health = asyncio.run(driver.health())
    assert health.state == "running" and health.logged_in is True

    async def failing_capture(click=None, *, no_ocr=False):  # noqa: ANN001
        raise BridgeError.client_not_running("no window")

    driver_down, _ = make_driver(capture=failing_capture)
    health_down = asyncio.run(driver_down.health())
    assert health_down.state == "client_not_running"
    assert health_down.logged_in is True, "窗口不可见时读取应得到 503，而不是 401"


def test_driver_read_resource_reports_ocr_limitation():
    driver, _ = make_driver()
    with pytest.raises(BridgeError) as excinfo:
        asyncio.run(
            driver.read_resource(native_msg_id="n", resource_id="file@2024")
        )
    assert excinfo.value.code == "capability_unsupported"


def test_config_ocr_allow_write_defaults_to_false(tmp_root):
    settings = Settings(
        token=TOKEN, db_path=tmp_root / "ocr" / "registry.sqlite3"
    )
    assert settings.ocr_allow_write is False
    enabled = Settings.from_env(
        {
            "BRIDGE_TOKEN": TOKEN,
            "BRIDGE_OCR_ALLOW_WRITE": "1",
        }
    )
    assert enabled.ocr_allow_write is True


def test_windows_ocr_driver_is_selectable_by_environment(tmp_root):
    settings = Settings.from_env(
        {
            "BRIDGE_TOKEN": TOKEN,
            "BRIDGE_DRIVER": "windows-ocr",
            "BRIDGE_OCR_ALLOW_WRITE": "1",
            "BRIDGE_DB_PATH": str(tmp_root / "ocr" / "registry.sqlite3"),
        }
    )
    driver = create_driver(settings)
    assert isinstance(driver, WindowsOcrDriver)
    assert driver.allow_write is True


# -------------------------------------------------------------- write guards


def test_write_path_default_off_never_captures_or_acts():
    capture = FakeCapture([])
    writer = FakeWriter()
    driver, recorder = make_driver(
        allow_write=False, capture=capture, writer=writer
    )
    with pytest.raises(BridgeError) as excinfo:
        asyncio.run(
            driver.send_text(
                chat_id=chat_id_for_name(CHAT_NAME),
                chat_type="group",
                text="hello",
            )
        )
    assert excinfo.value.code == "capability_unsupported"
    with pytest.raises(BridgeError) as file_excinfo:
        asyncio.run(
            driver.send_file(
                chat_id=chat_id_for_name(CHAT_NAME),
                chat_type="group",
                data=b"x",
                filename="a.txt",
                mime="text/plain",
            )
        )
    assert file_excinfo.value.code == "capability_unsupported"
    assert capture.calls == []
    assert writer.steps == []
    assert recorder.sleeps == []


def test_bridge_send_is_capability_unsupported_when_write_disabled(
    client_factory, settings, auth
):
    capture = FakeCapture([list_capture(), list_capture()])
    writer = FakeWriter()
    driver = WindowsOcrDriver(
        allow_write=False, capture=capture, write_action=writer
    )
    client = client_factory(settings=settings, driver=driver)
    response = client.post(
        "/v1/send",
        headers=auth,
        json={"chat_id": "zhangsan", "chat_type": "direct", "text": "x"},
    )
    assert response.status_code == 400, response.text
    assert_envelope(response.json(), code="capability_unsupported")
    file_response = client.post(
        "/v1/send-file",
        headers=auth,
        data={"chat_id": "zhangsan"},
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert file_response.status_code == 400, file_response.text
    assert_envelope(file_response.json(), code="capability_unsupported")
    assert writer.steps == []


def test_write_send_text_runs_one_sequence_with_delays_and_cooldown():
    clock = {"now": 1000.0}
    capture = FakeCapture([list_capture(), chat_capture()])
    writer = FakeWriter()
    driver, recorder = make_driver(
        allow_write=True, capture=capture, writer=writer, clock=lambda: clock["now"]
    )
    chat_id = chat_id_for_name(CHAT_NAME)
    result = asyncio.run(
        driver.send_text(chat_id=chat_id, chat_type="group", text="hello")
    )
    assert result.native_id is None
    assert result.quote_applied is False
    assert result.logical_key == message_logical_key(
        chat_id, "hello", is_self=True
    )
    assert [step[0] for step in writer.steps] == ["paste_text", "enter"]
    assert writer.steps[0][1] == "hello"
    # activation capture -> pause -> click capture -> pause -> paste -> pause -> enter
    assert len(recorder.sleeps) == 3
    assert all(1.5 <= seconds <= 4.0 for seconds in recorder.sleeps)
    assert len(capture.calls) == 2
    assert capture.calls[0] == (None, False)
    assert capture.calls[1][0] == (334, 298)  # 企业微信团队 name-box centre

    with pytest.raises(BridgeError) as cooldown:
        asyncio.run(
            driver.send_text(chat_id=chat_id, chat_type="group", text="again")
        )
    assert cooldown.value.code == "rate_limited"
    assert len(writer.steps) == 2
    assert len(capture.calls) == 2

    clock["now"] += 61.0
    capture.payloads.extend([list_capture(), chat_capture()])
    second = asyncio.run(
        driver.send_text(chat_id=chat_id, chat_type="group", text="later")
    )
    assert second.logical_key
    assert len(writer.steps) == 4
    assert len(recorder.sleeps) == 6


def test_write_title_mismatch_aborts_before_paste_or_enter():
    mismatched = copy.deepcopy(chat_capture())
    for line in mismatched["lines"]:
        if line["x1"] >= CHAT_MIN_X and line["y1"] < 100:
            line["text"] = "另 一 个 会 话"
    writer = FakeWriter()
    driver, recorder = make_driver(
        allow_write=True,
        payloads=[list_capture(), mismatched],
        writer=writer,
    )
    with pytest.raises(BridgeError) as excinfo:
        asyncio.run(
            driver.send_text(
                chat_id=chat_id_for_name(CHAT_NAME),
                chat_type="group",
                text="must-not-send",
            )
        )
    assert excinfo.value.code == "ui_not_found"
    assert "不一致" in excinfo.value.message
    assert writer.steps == [], "标题不匹配时绝不能粘贴/回车"
    assert len(recorder.sleeps) == 1  # only the activation->click pause happened


def test_write_missing_target_returns_clear_error():
    writer = FakeWriter()
    driver, recorder = make_driver(
        allow_write=True, payloads=[list_capture()], writer=writer
    )
    with pytest.raises(BridgeError) as excinfo:
        asyncio.run(
            driver.send_text(
                chat_id="name:deadbeefdeadbeef",
                chat_type="direct",
                text="hello",
            )
        )
    assert excinfo.value.code == "ui_not_found"
    assert "找不到" in excinfo.value.message
    assert writer.steps == []
    assert recorder.sleeps == []


def test_write_send_file_uses_temp_file_and_same_sequence():
    writer = FakeWriter()
    driver, recorder = make_driver(
        allow_write=True,
        payloads=[list_capture(), chat_capture()],
        writer=writer,
    )
    chat_id = chat_id_for_name(CHAT_NAME)
    result = asyncio.run(
        driver.send_file(
            chat_id=chat_id,
            chat_type="group",
            data=b"bridge-file",
            filename="报告.txt",
            mime="text/plain",
        )
    )
    assert result.native_id is None
    assert result.caption_native_id is None
    assert result.logical_key == message_logical_key(
        chat_id, "报告.txt", is_self=True
    )
    assert [step[0] for step in writer.steps] == ["paste_file", "enter"]
    temp_path = Path(str(writer.steps[0][1]))
    assert temp_path.suffix == ".txt"
    assert not temp_path.exists(), "临时文件应在动作结束后清理"
    assert len(recorder.sleeps) == 3

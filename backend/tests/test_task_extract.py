"""Feature C: message -> task smart extraction.

The contract's hard rule is "never 5xx": every LLM failure must come back as a
regex result carrying a ``degraded_reason``. Most of this file exists to prove
that for each failure mode individually, because a single happy-path test would
let a regression through on exactly the path that matters when the provider is
down.

Two invariants are also pinned that a future prompt edit could silently break:

* the system prompt still contains the literal word ``json`` (DeepSeek's JSON
  mode rejects the request with HTTP 400 otherwise);
* the switch being off means **zero** outbound calls.
"""
from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from sqlalchemy import select

from backend.app.models import Message, User
from backend.app.services.task_extract import (
    REASON_BAD_RESPONSE,
    REASON_DISABLED,
    REASON_HTTP_4XX,
    REASON_HTTP_5XX,
    REASON_NETWORK,
    REASON_NOT_CONFIGURED,
    REASON_TIMEOUT,
    SYSTEM_PROMPT,
    extract,
    regex_extract,
    render_system_prompt,
    resolve_due_date,
)


class _Settings:
    """Minimal stand-in so the service can be exercised without the app."""

    def __init__(self, **overrides):
        self.task_extract_llm_enabled = True
        self.deepseek_api_key = "sk-test-key"
        self.deepseek_base_url = "https://api.deepseek.com"
        self.deepseek_model = "deepseek-chat"
        self.task_extract_timeout_seconds = 5
        self.task_extract_max_chars = 2000
        for key, value in overrides.items():
            setattr(self, key, value)


def _client_returning(payload: object, status_code: int = 200) -> httpx.AsyncClient:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if isinstance(payload, bytes):
            return httpx.Response(status_code, content=payload)
        return httpx.Response(status_code, json=payload)

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


def _ok_body(content: dict) -> dict:
    return {
        "choices": [
            {"message": {"content": json.dumps(content, ensure_ascii=False)}}
        ]
    }


# --- prompt invariant ------------------------------------------------------


def test_system_prompt_contains_literal_json_word():
    """DeepSeek JSON mode returns HTTP 400 unless a message says "json".

    Verified by hand against the live API. Without this assertion a well-meaning
    prompt rewrite ("输出 JSON 格式") would break every production call while all
    other tests kept passing.
    """
    assert "json" in SYSTEM_PROMPT.lower()


# --- LLM happy path --------------------------------------------------------


async def test_llm_success_returns_source_llm():
    settings = _Settings()
    client = _client_returning(
        _ok_body(
            {
                "title": "发送预算表",
                "due_hint": "周五",
                "confidence": 0.92,
                "is_task": True,
            }
        )
    )
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "llm"
    assert result["degraded_reason"] is None
    assert result["is_task"] is True
    assert result["title"] == "发送预算表"
    assert result["due_hint"] == "周五"
    assert result["confidence"] == 0.92
    # The phrase is now converted to an absolute date instead of being dropped.
    # The mock body carries no due_date, so this also proves the local resolver
    # runs as a fallback.
    assert result["due_at"] is not None
    assert result["due_at"].count("-") == 2


async def test_llm_non_task_is_not_invented():
    settings = _Settings()
    client = _client_returning(
        _ok_body(
            {"title": None, "due_hint": None, "confidence": 0.88, "is_task": False}
        )
    )
    result = await extract("哈哈哈今天天气不错", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "llm"
    assert result["is_task"] is False
    assert result["title"] is None
    assert result["degraded_reason"] is None


async def test_llm_is_task_false_forces_title_null():
    """A model that contradicts itself must not smuggle a title through."""
    settings = _Settings()
    client = _client_returning(
        _ok_body(
            {"title": "编造的任务", "due_hint": "明天", "confidence": 0.9, "is_task": False}
        )
    )
    result = await extract("好的收到", settings=settings, client=client)
    await client.aclose()

    assert result["is_task"] is False
    assert result["title"] is None
    assert result["due_hint"] is None


async def test_llm_confidence_is_clamped():
    settings = _Settings()
    client = _client_returning(
        _ok_body({"title": "改周报", "due_hint": None, "confidence": 1.5, "is_task": True})
    )
    result = await extract("改周报", settings=settings, client=client)
    await client.aclose()

    assert result["confidence"] == 1.0


async def test_llm_request_body_asks_for_json_object_and_truncates():
    captured: dict = {}

    async def _handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json=_ok_body(
                {"title": "任务", "due_hint": None, "confidence": 0.8, "is_task": True}
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    settings = _Settings(task_extract_max_chars=10)
    await extract("这是一段很长很长很长很长的消息正文", settings=settings, client=client)
    await client.aclose()

    assert captured["response_format"] == {"type": "json_object"}
    assert captured["model"] == "deepseek-chat"
    assert any("json" in message["content"].lower() for message in captured["messages"])
    # Truncated to TASK_EXTRACT_MAX_CHARS.
    user_message = next(m for m in captured["messages"] if m["role"] == "user")
    assert len(user_message["content"]) == 10


# --- degradation matrix: every one of these must be 200 + regex ------------


async def test_disabled_switch_never_calls_the_network():
    """Switch off => zero outbound requests, source=regex."""
    settings = _Settings(task_extract_llm_enabled=False)
    calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        calls["count"] += 1
        raise AssertionError("LLM must not be called when the switch is off")

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert calls["count"] == 0
    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_DISABLED


async def test_missing_api_key_degrades_to_regex():
    settings = _Settings(deepseek_api_key="")
    result = await extract("周五之前把预算表发我", settings=settings)
    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_NOT_CONFIGURED


async def test_http_400_degrades_to_regex():
    """The exact failure DeepSeek returns when the prompt lacks "json"."""
    settings = _Settings()
    client = _client_returning(
        {"error": {"message": "Prompt must contain the word 'json'"}}, status_code=400
    )
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_HTTP_4XX


async def test_http_401_degrades_to_regex():
    settings = _Settings()
    client = _client_returning({"error": {"message": "invalid key"}}, status_code=401)
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_HTTP_4XX


async def test_http_500_degrades_to_regex():
    settings = _Settings()
    client = _client_returning({"error": "boom"}, status_code=503)
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_HTTP_5XX


async def test_timeout_degrades_to_regex():
    settings = _Settings()

    async def _handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_TIMEOUT


async def test_network_error_degrades_to_regex():
    settings = _Settings()

    async def _handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_NETWORK


async def test_non_json_response_degrades_to_regex():
    settings = _Settings()
    client = _client_returning(b"<html>gateway error</html>")
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_BAD_RESPONSE


async def test_missing_fields_degrades_to_regex():
    settings = _Settings()
    # Valid JSON, but the contract's keys are absent.
    client = _client_returning(_ok_body({"something": "else"}))
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_BAD_RESPONSE


async def test_model_content_not_json_degrades_to_regex():
    settings = _Settings()
    client = _client_returning(
        {"choices": [{"message": {"content": "这不是 JSON，只是一段解释"}}]}
    )
    result = await extract("周五之前把预算表发我", settings=settings, client=client)
    await client.aclose()

    assert result["source"] == "regex"
    assert result["degraded_reason"] == REASON_BAD_RESPONSE


def test_every_degraded_path_still_returns_a_usable_shape():
    """Whatever the reason, the payload must satisfy the response contract."""
    for text in ("周五之前把预算表发我", "哈哈哈", "好的收到", ""):
        result = regex_extract(text)
        assert set(result) == {"title", "due_hint", "due_at", "confidence", "is_task"}
        # due_at is either None or a YYYY-MM-DD string; never an arbitrary value.
        assert result["due_at"] is None or isinstance(result["due_at"], str)
        if result["due_at"] is not None:
            assert date.fromisoformat(result["due_at"])
        assert 0.0 <= result["confidence"] <= 1.0
        if not result["is_task"]:
            assert result["title"] is None
            assert result["due_at"] is None


# --- regex rules -----------------------------------------------------------


@pytest.mark.parametrize("text", ["好的", "收到", "OK", "嗯嗯", "谢谢", "👍", "行"])
def test_acknowledgements_are_not_tasks(text):
    result = regex_extract(text)
    assert result["is_task"] is False
    assert result["title"] is None


@pytest.mark.parametrize(
    "text",
    [
        "好的收到",          # stacked acks are the common shape in chat
        "好的好的",
        "收到谢谢",
        "好嘞收到",
    ],
)
def test_stacked_acknowledgements_are_not_tasks(text):
    """One ack token was not enough: "好的收到" used to become a task title.

    Acknowledgements arrive stacked, and the previous ^(single alternative)$
    pattern matched none of them, so they fell through to the task path.
    """
    result = regex_extract(text)
    assert result["is_task"] is False, f"{text!r} must not become a task"
    assert result["title"] is None


@pytest.mark.parametrize(
    "text",
    [
        "哈哈哈今天天气不错",   # laughter + small talk; 今天 used to be a due hint
        "哈哈哈哈",
        "呵呵随便",
    ],
)
def test_chatter_is_not_turned_into_a_task(text):
    """A due word alone must not promote small talk into a task.

    This is the worst failure mode for trust: the user sees an invented task.
    """
    result = regex_extract(text)
    assert result["is_task"] is False, f"{text!r} must not become a task"


def test_chatter_without_a_request_is_never_a_task():
    """Even containing a due word, a message with no request verb is chatter."""
    for text in ("明天", "下周三", "今天下午"):
        result = regex_extract(text)
        assert result["is_task"] is False


def test_due_adverbial_tail_does_not_leak_into_the_title():
    """'周报下周三之前给我一下' used to yield the title '周报 之前给我一下'."""
    result = regex_extract("张伟：周报下周三之前给我一下")
    assert result["is_task"] is True
    assert "之前" not in (result["title"] or "")
    assert "周报" in (result["title"] or "")


@pytest.mark.parametrize(
    "text",
    [
        "请把文档发我，谢谢",
        "请把文档 @张三 今天发我，谢谢",
        "把预算表发我 多谢",
        "麻烦整理一下清单，辛苦了",
    ],
)
def test_politeness_tail_is_stripped_from_the_title(text):
    """Politeness carries no task meaning and must not survive into the title."""
    result = regex_extract(text)
    assert result["is_task"] is True
    title = result["title"] or ""
    for filler in ("谢谢", "多谢", "辛苦了", "麻烦"):
        assert filler not in title, f"{filler!r} leaked into {title!r}"
    assert title == title.strip()
    assert "  " not in title, f"stray whitespace in {title!r}"


@pytest.mark.parametrize(
    "with_mention, without_mention",
    [
        ("@张伟 请把文档今天发我，谢谢！", "请把文档今天发我，谢谢！"),
        ("@李四 麻烦整理一下清单", "麻烦整理一下清单"),
        ("@王五 请确认这个方案", "请确认这个方案"),
    ],
)
def test_mention_prefix_does_not_block_greeting_stripping(with_mention, without_mention):
    """A leading @mention must not change the extracted title.

    Regression: _MENTION_RE replaces the mention with a space, which moved the
    greeting off ``^`` so the anchored _GREETING_RE stopped matching. Both
    spellings must yield the same title.
    """
    a = regex_extract(with_mention)
    b = regex_extract(without_mention)
    assert a["is_task"] is True
    assert a["title"] == b["title"], (
        f"mention changed the title: {a['title']!r} vs {b['title']!r}"
    )
    for greeting in ("请", "麻烦", "帮忙"):
        assert not (a["title"] or "").startswith(greeting)


@pytest.mark.parametrize(
    "text, expected",
    [
        # The greeting is only a greeting at the start. Stripping it mid-sentence
        # would corrupt the request: "清单请确认" means "please confirm the list",
        # not "list confirm". This pins _GREETING_RE to ^ so the mention-ordering
        # fix cannot be "achieved" by removing the anchor.
        ("清单请确认", "清单请确认"),
        ("把文档发我请", "把文档发我请"),
    ],
)
def test_greeting_is_only_stripped_at_the_start(text, expected):
    """Mid-sentence politeness is part of the request and must be preserved."""
    result = regex_extract(text)
    assert result["title"] == expected






def test_short_and_symbol_only_text_is_not_a_task():
    assert regex_extract("哈")["is_task"] is False
    assert regex_extract("……！？")["is_task"] is False


def test_regex_extracts_action_and_due_hint():
    result = regex_extract("麻烦你周五之前把预算表发我")
    assert result["is_task"] is True
    assert result["due_hint"] == "周五"
    assert "预算表" in result["title"]
    assert result["confidence"] == 0.6


def test_regex_strips_speaker_prefix():
    result = regex_extract("张伟：周报下周三之前给我一下")
    assert result["is_task"] is True
    assert not result["title"].startswith("张伟")
    assert result["due_hint"] in {"下周三", "周三"}


def test_regex_without_action_verb_has_lower_confidence():
    result = regex_extract("那个文档的事情明天再说吧")
    assert result["is_task"] is True
    assert result["confidence"] == 0.4


def test_regex_truncates_long_titles():
    result = regex_extract("请" + "很长的内容" * 30)
    assert result["is_task"] is True
    assert len(result["title"]) <= 41


# --- endpoint contract -----------------------------------------------------


async def test_extract_endpoint_requires_login(client):
    response = await client.post("/api/tasks/extract", json={"text": "周五发预算表"})
    assert response.status_code == 401


async def test_extract_route_is_not_shadowed_by_task_id_wildcard(auth_client):
    """Regression: GET /api/tasks/{task_id} must not swallow /extract.

    Before the dedicated router, the path resolved to the wildcard route and the
    call answered 405 (or 401 before the auth check ran). A real extraction must
    be reachable here.
    """
    response = await auth_client.post(
        "/api/tasks/extract", json={"text": "周五之前把预算表发我"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "title",
        "due_hint",
        "due_at",
        "confidence",
        "source",
        "degraded_reason",
        "is_task",
    }


async def test_extract_endpoint_rejects_both_inputs(auth_client):
    response = await auth_client.post(
        "/api/tasks/extract", json={"message_id": "x" * 32, "text": "hello"}
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "message_id 与 text 只能提供一个"


async def test_extract_endpoint_rejects_missing_input(auth_client):
    response = await auth_client.post("/api/tasks/extract", json={})
    assert response.status_code == 400
    assert response.json()["detail"] == "需要提供 message_id 或 text"


async def test_extract_endpoint_rejects_blank_text(auth_client):
    response = await auth_client.post("/api/tasks/extract", json={"text": "   "})
    assert response.status_code == 400
    assert response.json()["detail"] == "文本不能为空"


async def test_extract_endpoint_404_for_unknown_message(auth_client):
    response = await auth_client.post(
        "/api/tasks/extract", json={"message_id": "0" * 32}
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "源消息不存在"


async def test_extract_endpoint_404_for_another_owners_message(auth_client, app):
    async with app.state.db.session() as session:
        other = User(email="someone.else@relay.local", display_name="别人")
        session.add(other)
        await session.flush()
        message = Message(
            owner_id=other.id,
            platform="feishu",
            direction="inbound",
            platform_msg_id="other-owner-msg",
            platform_chat_id="oc_other",
            sender_name="别人",
            content_type="text",
            text="这条消息不属于当前登录用户",
        )
        session.add(message)
        await session.commit()
        other_message_id = message.id

    response = await auth_client.post(
        "/api/tasks/extract", json={"message_id": other_message_id}
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "源消息不存在"


async def test_extract_endpoint_reads_stored_message_text(auth_client, app):
    async with app.state.db.session() as session:
        owner = await session.scalar(select(User).where(User.email == "demo@relay.local"))
        message = await session.scalar(
            select(Message).where(
                Message.owner_id == owner.id, Message.direction == "inbound"
            )
        )
        assert message is not None
        message_id = message.id

    response = await auth_client.post(
        "/api/tasks/extract", json={"message_id": message_id}
    )
    assert response.status_code == 200
    body = response.json()
    # The demo app runs with the LLM switch off, so this must be the regex path.
    assert body["source"] == "regex"
    assert body["degraded_reason"] == REASON_DISABLED


async def test_extract_endpoint_never_returns_5xx_on_llm_failure(auth_client, app):
    """Wire the app to a failing key and require a 200 with a degraded reason."""
    settings = app.state.settings
    original = (
        settings.task_extract_llm_enabled,
        settings.deepseek_api_key,
        settings.deepseek_base_url,
    )
    settings.task_extract_llm_enabled = True
    settings.deepseek_api_key = "sk-invalid-key"
    settings.deepseek_base_url = "http://127.0.0.1:1"  # nothing listens here
    try:
        response = await auth_client.post(
            "/api/tasks/extract", json={"text": "周五之前把预算表发我"}
        )
    finally:
        (
            settings.task_extract_llm_enabled,
            settings.deepseek_api_key,
            settings.deepseek_base_url,
        ) = original

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "regex"
    assert body["degraded_reason"] in {REASON_NETWORK, "llm_timeout", "llm_error"}
# --- due date resolution ---------------------------------------------------


@pytest.mark.parametrize(
    "hint, expected",
    [
        ("今天", "2026-12-08"),
        ("明天", "2026-12-09"),
        ("后天", "2026-12-10"),
        ("大后天", "2026-12-11"),
        ("本周五", "2026-12-11"),
        ("下周三", "2026-12-16"),
        ("周五", "2026-12-11"),
        ("12月20日", "2026-12-20"),
        ("下周一", "2026-12-14"),
    ],
)
def test_relative_dates_are_converted(hint, expected):
    """The phrase must become an absolute date, not stay a bare hint."""
    anchor = date(2026, 12, 8)  # Tuesday
    got = resolve_due_date(hint, today=anchor)
    assert got is not None, f"{hint!r} should resolve"
    assert got.isoformat() == expected


@pytest.mark.parametrize("hint", ["月底", "尽快", "有空时", "", None])
def test_unresolvable_hints_return_none(hint):
    """Guessing is worse than admitting we do not know."""
    assert resolve_due_date(hint, today=date(2026, 12, 8)) is None


def test_prompt_is_anchored_to_today():
    """A model cannot do date maths without an anchor; every call injects it."""
    rendered = render_system_prompt(date(2026, 12, 8))
    assert "2026-12-08" in rendered
    assert "json" in rendered, "JSON mode requires the literal word"
    assert "{today}" not in rendered, "placeholder must be substituted"


def test_regex_path_fills_due_at():
    result = regex_extract("张伟：周报下周三之前给我一下")
    assert result["is_task"] is True
    assert result["due_hint"] == "下周三"
    assert result["due_at"] is not None
    assert date.fromisoformat(result["due_at"])

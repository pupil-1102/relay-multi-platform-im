"""Identity invariants for the multi-user DingTalk dws paths.

Every test here pins one item of the contract's §5 acceptance list. The
scenario data is constructed on purpose: the real database has **zero** rows
that reach the ``--open-dingtalk-id`` path (all inbound+direct rows carry a
``cid…`` chat id), so nothing below is covered by production data.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from backend.app.config import Settings
from backend.app.platform.base import AccountContext, MessageRef, PlatformError
from backend.app.platform.dingtalk import (
    TARGET_NEEDS_RESOLVE,
    TARGET_OPEN_DINGTALK_ID,
    TARGET_REJECT,
    DingTalkAdapter,
    assert_full_profile,
    pick_resolve_keyword,
    resolve_direct_target,
)

CORP = "dingTestCorp0000000000000000000000"
# Both are real userIds from this host's ``dws profile list``. The second one
# contains a hyphen, which the deleted ``isdigit()`` shape guess misread.
USER_A = "00000000000000000001"
USER_HYPHEN = "000000000001-700000001"
PROFILE_A = f"{CORP}:{USER_A}"
PROFILE_HYPHEN = f"{CORP}:{USER_HYPHEN}"


def _settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        dingtalk_client_id="ding_test",
        dingtalk_client_secret="secret",
        dingtalk_dws_command="dws-test",
        **overrides,
    )


def _account(user_id: str = USER_A) -> AccountContext:
    return AccountContext(
        platform="dingtalk",
        user_id="relay-user-1",
        platform_user_id=user_id,
        union_id="union_1",
        display_name="测试用户",
    )


class _Proc:
    def __init__(self, payload: Any, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


def _healthy_auth(user_id: str) -> dict[str, Any]:
    """A healthy ``auth status`` body.

    Deliberately WITHOUT ``token_valid``: the real response carries only
    ``refresh_token_valid``, and requiring ``token_valid`` would turn every
    healthy session into a failure.
    """
    return {
        "success": True,
        "authenticated": True,
        "refresh_token_valid": True,
        "corp_id": CORP,
        "user_id": user_id,
        "user_name": "测试用户",
    }


def _install(
    monkeypatch,
    *,
    user_id: str = USER_A,
    profile: str | None = None,
    auth_payload: dict[str, Any] | None = None,
    search_payload: dict[str, Any] | None = None,
    send_payload: dict[str, Any] | None = None,
    resolve=None,
):
    """Fake dws: profile resolution, auth probe, contact search and send."""
    calls: list[list[str]] = []
    target_profile = profile or f"{CORP}:{user_id}"

    async def _resolve(settings, uid):  # noqa: ANN001
        if resolve is not None:
            return await resolve(settings, uid)
        return f"{CORP}:{uid}"

    monkeypatch.setattr(
        "backend.app.platform.dingtalk.resolve_dws_profile", _resolve
    )

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            calls.append(argv)
            return _Proc(auth_payload or _healthy_auth(user_id))
        if "search" in argv:
            calls.append(argv)
            return _Proc(search_payload or {"result": []})
        calls.append(argv)
        return _Proc(send_payload or {"messageId": "dt-1"})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls, target_profile


# --------------------------------------------------------------------------
# A-2 / A-7: profile form and ambiguity
# --------------------------------------------------------------------------


def test_bare_corp_id_is_rejected_as_a_profile_form():
    """A bare corpId exits 0 and silently acts as ``currentProfile``.

    Verified on this host: ``--profile <corpId>`` answered ``authenticated:true``
    with another account's ``user_id``.
    """
    with pytest.raises(PlatformError) as exc:
        assert_full_profile(CORP)
    assert exc.value.code == "dingtalk_dws_profile_form"


def test_bare_user_id_is_rejected_as_a_profile_form():
    with pytest.raises(PlatformError) as exc:
        assert_full_profile(USER_A)
    assert exc.value.code == "dingtalk_dws_profile_form"


def test_full_corp_user_form_is_accepted():
    assert assert_full_profile(PROFILE_A) == PROFILE_A


@pytest.mark.asyncio
async def test_profile_resolution_takes_the_full_form_from_profile_list(monkeypatch):
    """The ``profile`` field is already ``corpId:userId`` — never assemble it."""
    from backend.app.platform import dingtalk as module

    module.invalidate_dws_profile_cache()

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        assert "--profile" not in argv, "profile list must NOT be scoped"
        return _Proc(
            {
                "currentProfile": PROFILE_HYPHEN,
                "profiles": [
                    {"profile": PROFILE_A, "corpId": CORP, "userId": USER_A, "status": "expired"},
                    {
                        "profile": PROFILE_HYPHEN,
                        "corpId": CORP,
                        "userId": USER_HYPHEN,
                        "status": "expired",
                    },
                ],
            }
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    settings = _settings()
    assert await module.resolve_dws_profile(settings, USER_A) == PROFILE_A
    assert await module.resolve_dws_profile(settings, USER_HYPHEN) == PROFILE_HYPHEN
    module.invalidate_dws_profile_cache()


@pytest.mark.asyncio
async def test_expired_status_is_not_prejudged(monkeypatch):
    """Both local profiles are ``expired``; pre-judging would reject everyone."""
    from backend.app.platform import dingtalk as module

    module.invalidate_dws_profile_cache()

    async def fake_exec(*args, **kwargs):
        return _Proc(
            {
                "profiles": [
                    {"profile": PROFILE_A, "corpId": CORP, "userId": USER_A, "status": "expired"}
                ]
            }
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert await module.resolve_dws_profile(_settings(), USER_A) == PROFILE_A
    module.invalidate_dws_profile_cache()


@pytest.mark.asyncio
async def test_unknown_user_id_rejects_before_any_auth_probe(monkeypatch):
    """Profile resolution failure must NOT fall through to ``auth status``."""
    from backend.app.platform import dingtalk as module

    module.invalidate_dws_profile_cache()
    spawned: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        spawned.append(argv)
        return _Proc({"profiles": []})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(PlatformError) as exc:
        await module.resolve_dws_profile(_settings(), "not-a-user")
    assert exc.value.code == "dingtalk_dws_profile_not_found"
    assert "dws profile list" in exc.value.message
    assert all("auth" not in argv for argv in spawned), "no auth probe may run"
    module.invalidate_dws_profile_cache()


@pytest.mark.asyncio
async def test_same_user_id_in_two_corps_is_ambiguous(monkeypatch):
    from backend.app.platform import dingtalk as module

    module.invalidate_dws_profile_cache()

    async def fake_exec(*args, **kwargs):
        return _Proc(
            {
                "profiles": [
                    {"profile": f"corpA:{USER_A}", "corpId": "corpA", "userId": USER_A},
                    {"profile": f"corpB:{USER_A}", "corpId": "corpB", "userId": USER_A},
                ]
            }
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(PlatformError) as exc:
        await module.resolve_dws_profile(_settings(), USER_A)
    assert exc.value.code == "dingtalk_dws_profile_ambiguous"
    module.invalidate_dws_profile_cache()


@pytest.mark.asyncio
async def test_profile_list_result_is_cached(monkeypatch):
    """A cache hit must not spawn again."""
    from backend.app.platform import dingtalk as module

    module.invalidate_dws_profile_cache()
    spawns = {"n": 0}

    async def fake_exec(*args, **kwargs):
        spawns["n"] += 1
        return _Proc(
            {"profiles": [{"profile": PROFILE_A, "corpId": CORP, "userId": USER_A}]}
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    settings = _settings()
    assert await module.resolve_dws_profile(settings, USER_A) == PROFILE_A
    assert await module.resolve_dws_profile(settings, USER_A) == PROFILE_A
    assert spawns["n"] == 1, "the second resolution must hit the 60s cache"
    module.invalidate_dws_profile_cache()
    assert await module.resolve_dws_profile(settings, USER_A) == PROFILE_A
    assert spawns["n"] == 2, "invalidation must force a fresh profile list"


# --------------------------------------------------------------------------
# A-3 / A-8: the two failure points are distinct
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_failure_and_identity_failure_have_different_messages(monkeypatch):
    """The two stages must never be merged."""
    async def _not_found(settings, user_id):  # noqa: ANN001
        raise PlatformError(
            f"该 userId 未在 dws profile list 中（userId={user_id}）。",
            code="dingtalk_dws_profile_not_found",
        )

    calls, _ = _install(monkeypatch, resolve=_not_found)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as profile_exc:
        await adapter.send_text_as_user(_account(), "cid_group_1", "hi")

    # Second scenario: resolution works, the probe reports another identity.
    calls2, _ = _install(
        monkeypatch,
        user_id=USER_A,
        auth_payload=_healthy_auth(USER_HYPHEN),
    )
    adapter2 = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as identity_exc:
        await adapter2.send_text_as_user(_account(), "cid_group_1", "hi")

    assert profile_exc.value.code == "dingtalk_dws_profile_not_found"
    assert identity_exc.value.code == "dingtalk_dws_identity_mismatch"
    assert profile_exc.value.message != identity_exc.value.message
    assert "auth status 返回的 user_id 与预期不符" in identity_exc.value.message


@pytest.mark.asyncio
async def test_auth_body_without_token_valid_still_passes(monkeypatch):
    """``token_valid`` is absent from the real response; it must not be required."""
    calls, _ = _install(monkeypatch, user_id=USER_A)
    adapter = DingTalkAdapter(_settings())
    result = await adapter.send_text_as_user(_account(), "cid_group_1", "hi")
    assert result.platform_msg_id == "dt-1"


@pytest.mark.asyncio
async def test_auth_body_missing_identity_fields_fails_closed(monkeypatch):
    calls, _ = _install(
        monkeypatch,
        user_id=USER_A,
        auth_payload={"success": True, "authenticated": True},
    )
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(_account(), "cid_group_1", "hi")
    assert exc.value.code == "dingtalk_dws_identity_mismatch"


@pytest.mark.asyncio
async def test_auth_cache_is_isolated_per_profile(monkeypatch):
    """A dead session for one user must not poison another's."""
    seen: list[str] = []

    async def _resolve(settings, user_id):  # noqa: ANN001
        return f"{CORP}:{user_id}"

    monkeypatch.setattr("backend.app.platform.dingtalk.resolve_dws_profile", _resolve)

    async def fake_exec(*args, **kwargs):
        argv = list(args)
        if "auth" in argv and "status" in argv:
            user = argv[argv.index("--profile") + 1].split(":", 1)[-1]
            seen.append(user)
            if user == USER_A:
                return _Proc({"authenticated": False, "token_valid": False})
            return _Proc(_healthy_auth(user))
        return _Proc({"messageId": "dt-1"})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    adapter = DingTalkAdapter(_settings())

    with pytest.raises(PlatformError):
        await adapter.send_text_as_user(_account(USER_A), "cid_group_1", "hi")
    # The other user is unaffected by A's dead verdict.
    result = await adapter.send_text_as_user(_account(USER_HYPHEN), "cid_group_1", "hi")
    assert result.platform_msg_id == "dt-1"
    assert adapter._dws_auth_ok[f"{CORP}:{USER_A}"] is False
    assert adapter._dws_auth_ok[f"{CORP}:{USER_HYPHEN}"] is True


# --------------------------------------------------------------------------
# A-9 / A-10 / A-18: target type judgement by source
# --------------------------------------------------------------------------


def test_target_judgement_is_by_source_not_shape():
    assert resolve_direct_target("x", {"mirror": True}) == TARGET_OPEN_DINGTALK_ID
    assert resolve_direct_target("x", {"message_id": "m1"}) == TARGET_NEEDS_RESOLVE
    assert resolve_direct_target("x", {"message_type": "text"}) == TARGET_NEEDS_RESOLVE
    assert resolve_direct_target("x", {}) == TARGET_REJECT
    assert resolve_direct_target("x", None) == TARGET_REJECT
    assert resolve_direct_target("", {"mirror": True}) == TARGET_REJECT
    # An old mirror row that lost its ``mirror`` key: senderId is NOT accepted
    # as a mirror marker, so it stays rejected.
    assert (
        resolve_direct_target("x", {"senderId": "s", "conversationId": "c", "createTime": "t"})
        == TARGET_REJECT
    )


@pytest.mark.asyncio
async def test_mirror_target_is_not_resolved_again(monkeypatch):
    """A mirror target already is an openDingTalkId; re-resolving would break it."""
    calls, _ = _install(monkeypatch)
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(
        _account(),
        "DiPgXbkkCqu2qxeIrHFk6ISiPsV0ETXAXq9",
        "hi",
        source_raw={"mirror": True},
        keyword="对端",
    )
    assert not any("search" in argv for argv in calls), "no contact search may run"
    send = next(argv for argv in calls if "+messages-send" in argv)
    assert (
        send[send.index("--open-dingtalk-id") + 1]
        == "DiPgXbkkCqu2qxeIrHFk6ISiPsV0ETXAXq9"
    )


@pytest.mark.asyncio
async def test_bot_stream_target_is_resolved(monkeypatch):
    calls, _ = _install(
        monkeypatch,
        search_payload={
            "result": [
                {"userId": USER_A, "openDingTalkId": "open_a", "name": "本人"},
                {"userId": "other", "openDingTalkId": "open_other", "name": "本人"},
            ]
        },
    )
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(
        _account(),
        USER_A,
        "hi",
        source_raw={"message_id": "m1", "message_type": "text"},
        keyword="本人",
    )
    search = next(argv for argv in calls if "search" in argv)
    assert search[search.index("--query") + 1] == "本人"
    assert search[search.index("--profile") + 1] == PROFILE_A
    send = next(argv for argv in calls if "+messages-send" in argv)
    # The row whose userId matches wins — never the first row.
    assert send[send.index("--open-dingtalk-id") + 1] == "open_a"


@pytest.mark.asyncio
async def test_search_without_a_matching_user_id_rejects(monkeypatch):
    """Never take the first row when no userId matches."""
    calls, _ = _install(
        monkeypatch,
        search_payload={
            "result": [{"userId": "someone_else", "openDingTalkId": "open_x", "name": "人"}]
        },
    )
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(
            _account(),
            USER_A,
            "hi",
            source_raw={"message_id": "m1"},
            keyword="人",
        )
    assert exc.value.code == "dingtalk_open_id_not_found"
    assert not any("+messages-send" in argv for argv in calls), "nothing may be sent"


@pytest.mark.asyncio
async def test_unknown_source_rejects_without_resolving(monkeypatch):
    calls, _ = _install(monkeypatch)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(
            _account(), USER_A, "hi", source_raw={}, keyword="人"
        )
    assert exc.value.code == "dingtalk_direct_target_unknown"
    assert not any("search" in argv for argv in calls)


# --------------------------------------------------------------------------
# A-11 / A-13: keyword rules
# --------------------------------------------------------------------------


def test_masked_keyword_is_rejected():
    """``*`` is not a search wildcard; the masked name looks plausible but finds nothing."""
    with pytest.raises(PlatformError) as exc:
        pick_resolve_keyword("137******02")
    assert exc.value.code == "dingtalk_open_id_no_keyword"


def test_empty_keyword_is_rejected():
    with pytest.raises(PlatformError):
        pick_resolve_keyword("", None)


def test_first_unmasked_keyword_wins():
    assert pick_resolve_keyword("137******02", "郑微") == "郑微"
    assert pick_resolve_keyword("郑微", "137******02") == "郑微"


@pytest.mark.asyncio
async def test_masked_keyword_blocks_the_send(monkeypatch):
    calls, _ = _install(monkeypatch)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(
            _account(),
            USER_A,
            "hi",
            source_raw={"message_id": "m1"},
            keyword="137******02",
        )
    assert exc.value.code == "dingtalk_open_id_no_keyword"
    assert not any("+messages-send" in argv for argv in calls)


# --------------------------------------------------------------------------
# A-14 / A-15 / A-17: @-mentions
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mention_keyword_comes_from_backend_not_the_front_end(monkeypatch):
    """The front-end ``name`` may rewrite the body, never the ``--query``."""
    calls, _ = _install(
        monkeypatch,
        search_payload={
            "result": [
                {"userId": USER_HYPHEN, "openDingTalkId": "open_h", "name": "测试甲"}
            ]
        },
    )
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(
        _account(),
        "cid_group_1",
        "@测试甲 你好",
        mentions=[
            # ``name`` is users.display_name; ``keyword`` is what send.py
            # resolved from platform_accounts.display_name.
            {"id": USER_HYPHEN, "name": "测试甲", "keyword": "测试甲真人测试"}
        ],
    )
    search = next(argv for argv in calls if "search" in argv)
    assert search[search.index("--query") + 1] == "测试甲真人测试"
    send = next(argv for argv in calls if "+messages-send" in argv)
    assert send[send.index("--at-open-dingtalk-ids") + 1] == "open_h"
    text = send[send.index("--text") + 1]
    assert "<@open_h>" in text, "the body is still rewritten with the front-end label"


@pytest.mark.asyncio
async def test_hyphenated_user_id_is_not_mistaken_for_an_open_id(monkeypatch):
    """``000000000001-700000001`` is a real userId; the old isdigit() guess broke it."""
    calls, _ = _install(
        monkeypatch,
        search_payload={
            "result": [{"userId": USER_HYPHEN, "openDingTalkId": "open_h", "name": "人"}]
        },
    )
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(
        _account(),
        "cid_group_1",
        "@人 你好",
        mentions=[{"id": USER_HYPHEN, "name": "人", "keyword": "人"}],
    )
    search = next(argv for argv in calls if "search" in argv)
    assert search[search.index("--query") + 1] == "人", "it must be resolved, not passed through"
    send = next(argv for argv in calls if "+messages-send" in argv)
    assert send[send.index("--at-open-dingtalk-ids") + 1] == "open_h"


@pytest.mark.asyncio
async def test_mention_resolution_failure_rejects_instead_of_dropping(monkeypatch):
    """Dropping a mention would silently change what the message means."""
    calls, _ = _install(monkeypatch, search_payload={"result": []})
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(
            _account(),
            "cid_group_1",
            "@人 你好",
            mentions=[{"id": USER_A, "name": "人", "keyword": "人"}],
        )
    assert exc.value.code == "dingtalk_open_id_not_found"
    assert not any("+messages-send" in argv for argv in calls), "nothing may be sent"


@pytest.mark.asyncio
async def test_mention_without_keyword_rejects(monkeypatch):
    calls, _ = _install(monkeypatch)
    adapter = DingTalkAdapter(_settings())
    with pytest.raises(PlatformError) as exc:
        await adapter.send_text_as_user(
            _account(),
            "cid_group_1",
            "@人 你好",
            mentions=[{"id": USER_A, "name": "人"}],
        )
    assert exc.value.code == "dingtalk_open_id_no_keyword"


# --------------------------------------------------------------------------
# A-1 / A-19: argv shape
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_business_spawn_point_carries_the_profile(monkeypatch):
    calls, _ = _install(
        monkeypatch,
        search_payload={"result": [{"userId": USER_A, "openDingTalkId": "open_a"}]},
    )
    adapter = DingTalkAdapter(_settings())
    await adapter.send_text_as_user(
        _account(),
        USER_A,
        "hi",
        source_raw={"message_id": "m1"},
        keyword="人",
        mentions=[{"id": USER_A, "name": "人", "keyword": "人"}],
    )
    business = [argv for argv in calls if "profile" not in argv or True]
    assert business, "dws must be invoked"
    for argv in business:
        assert "--profile" in argv, argv
        assert argv[argv.index("--profile") + 1] == PROFILE_A


@pytest.mark.asyncio
async def test_reply_ref_sender_keeps_the_user_id(monkeypatch):
    """``--ref-sender`` accepts openDingTalkId OR userId; it must stay the userId."""
    calls, _ = _install(
        monkeypatch,
        search_payload={"result": [{"userId": USER_A, "openDingTalkId": "open_a"}]},
    )
    adapter = DingTalkAdapter(_settings(dingtalk_user_reply_enabled=True))
    ref = MessageRef(
        id="m1",
        platform="dingtalk",
        platform_msg_id="msg-1",
        chat_id=USER_A,
        chat_type="direct",
        sender_platform_id=USER_A,
        source_raw={"message_id": "msg-1"},
    )
    await adapter.reply_text(_account(), ref, "收到", keyword="人")
    reply = next(argv for argv in calls if "+messages-reply" in argv)
    # The target flag is resolved...
    assert reply[reply.index("--open-dingtalk-id") + 1] == "open_a"
    # ...while --ref-sender is untouched.
    assert reply[reply.index("--ref-sender") + 1] == USER_A
    assert reply[reply.index("--profile") + 1] == PROFILE_A

"""Round 10: Feishu monthly OpenAPI quota resilience.

Background (prod 2026-12-18): the tenant's free-plan 1,000,000 counted
OpenAPI calls/month were exhausted. Feishu answers HTTP 429 / code 99991403
("This month's API call quota has been exceeded") for every counted call until
the 1st of next month (2027-01-01 00:00 UTC+8) or a plan upgrade.

Before this round:
  * 99991403 was classified as a transient 429 -> the resilience gate retried
    it 3x per idempotent call;
  * the mirror polled every 5s (FEISHU_USER_MIRROR_INTERVAL=5) and re-read
    every chat's whole history each poll;
  * chat discovery (list + paginated p2p search) ran on every poll;
  * health said "飞书运行正常" while sends failed with 99991403;
  * there was no monthly budget, so the tenant quota was the only brake.

This file pins the new behaviour:
  * adapter maps 99991403 to a non-retryable, actionable PlatformError and
    records the verdict in the quota guard;
  * the guard pauses until next month's reset (probe schedule, no extension on
    repeated failures, success clears it) and counts monthly calls;
  * mirror pauses without burning calls, resumes on reset, caches discovery,
    passes a per-chat start_time watermark, and keeps quiet chats backed off;
  * health surfaces feishu_api_quota_exhausted as an error with reset advice,
    without adding keys to the locked payload shapes;
  * realtime aggregate reports the pause instead of "0 running = stopped".
"""
from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.models import Message, PlatformAccount, User
from backend.app.platform.base import AccountContext, PlatformError
from backend.app.platform.feishu import QUOTA_EXHAUSTED_CODE, FeishuAdapter
from backend.app.platform.registry import AdapterRegistry
from backend.app.security import encrypt_secret
from backend.app.services.events import EventBus
from backend.app.services.feishu_mirror import FeishuUserMirror
from backend.app.services.feishu_quota import (
    CST,
    PROBE_CAP_SECONDS,
    FeishuQuotaGuard,
    is_quota_error,
    next_probe_seconds,
    quota_guard,
    quota_reset_at,
)
from backend.app.services.platform_health import build_health
from backend.app.services.realtime import RealtimeManager
from backend.app.services.send import send_text

SCRATCH = Path(__file__).resolve().parents[2] / ".tmp"


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        demo_mode=False,
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        **overrides,
    )


def _account(*, token: str | None = "user-token") -> AccountContext:
    return AccountContext(
        platform="feishu",
        user_id="user-1",
        platform_user_id="ou_1",
        display_name="测试用户",
        access_token=token,
    )


@asynccontextmanager
async def scratch_db(**settings_overrides):
    root = SCRATCH / f"feishu-quota-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    settings = _settings(
        database_url=f"sqlite+aiosqlite:///{(root / 'app.db').as_posix()}",
        data_dir=root,
        file_dir=root / "files",
        seed_demo=False,
        **settings_overrides,
    )
    db = Database(settings)
    await db.init()
    try:
        yield settings, db, root
    finally:
        await db.dispose()
        shutil.rmtree(root, ignore_errors=True)


async def _owner(db: Database, *, with_token: bool = True) -> str:
    async with db.session() as session:
        owner = User(display_name="演示用户")
        session.add(owner)
        await session.flush()
        session.add(
            PlatformAccount(
                user_id=owner.id,
                platform="feishu",
                platform_user_id="ou_owner",
                display_name="演示用户",
                status="connected",
                access_token_enc=(
                    encrypt_secret("user-token", _settings()) if with_token else None
                ),
            )
        )
        await session.commit()
        return owner.id


def _msg(mid: str, *, text: str = "hello", created: str = "1795171910044", **kw) -> dict:
    return {
        "message_id": mid,
        "msg_type": "text",
        "body": {"content": json.dumps({"text": text})},
        "chat_id": "oc_chat_1",
        "sender": {"id": "ou_peer"},
        "create_time": created,
        **kw,
    }


class QuotaFake:
    """Mirror fake that can fail with 99991403 and records every call."""

    platform = "feishu"

    def __init__(self) -> None:
        self.chats: list[dict] = []
        self.messages: dict[str, list[dict]] = {}
        self.chat_calls: list[dict] = []
        self.list_calls = 0
        self.search_calls = 0
        self.recent_calls = 0
        self.recent_chats: list[dict] = []
        self.quota_error: Exception | None = None
        self.download_result: tuple[bytes, str, str] | None = None

    async def list_user_chats(self, account) -> list[dict]:
        self.list_calls += 1
        if self.quota_error:
            raise self.quota_error
        return list(self.chats)

    async def search_user_p2p_chats(self, account, days: int = 7) -> list[dict]:
        self.search_calls += 1
        if self.quota_error:
            raise self.quota_error
        return []

    async def search_recent_p2p_chats(self, account, seconds: int = 180, page_size: int = 50) -> list[dict]:
        self.recent_calls += 1
        if self.quota_error:
            raise self.quota_error
        return list(self.recent_chats)

    async def list_user_chat_messages(self, account, chat_id: str, **kwargs) -> list[dict]:
        self.chat_calls.append({"chat_id": chat_id, **kwargs})
        if self.quota_error:
            raise self.quota_error
        return list(self.messages.get(chat_id, []))

    async def download_message_resource(
        self, account, message_id, file_key, resource_type, *, as_user=False, max_bytes=None
    ):
        if self.quota_error:
            raise self.quota_error
        if self.download_result is None:
            raise RuntimeError("no download configured")
        return self.download_result

    async def download_file(self, account, file):
        if self.quota_error:
            raise self.quota_error
        if self.download_result is None:
            raise RuntimeError("no download configured")
        return self.download_result[0]


def _mirror(settings, db, fake, owner_id: str) -> FeishuUserMirror:
    mirror = FeishuUserMirror(
        settings, db, AdapterRegistry({"feishu": fake}, demo_mode=False), EventBus()
    )
    mirror._owner_id = owner_id
    mirror._running = True
    return mirror


def _quota_exhausted() -> PlatformError:
    return PlatformError(
        "飞书本月 API 调用额度已用尽（99991403）。",
        code="feishu_99991403",
        retryable=False,
    )


@pytest.fixture(autouse=True)
def _clean_quota_guard():
    quota_guard.reset()
    yield
    quota_guard.reset()


# --------------------------------------------------------------------------
# reset date / probe schedule / guard
# --------------------------------------------------------------------------


def test_reset_is_the_first_of_next_month_at_midnight_beijing_time():
    # 2026-12-18 15:00 UTC+8 -> 2027-01-01 00:00 UTC+8 (= 2026-12-31 16:00 UTC)
    now = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    reset = quota_reset_at(now)
    assert reset == datetime(2026, 12, 31, 16, 0, tzinfo=UTC)
    local = reset.astimezone(CST)
    assert (local.year, local.month, local.day, local.hour) == (2027, 1, 1, 0)
    # Not a fixed "30 days": Jan 31 -> Feb 1 (already the next month).
    assert quota_reset_at(datetime(2027, 1, 31, 12, 0, tzinfo=CST)).astimezone(CST).month == 2
    # Exactly on the boundary: the quota just refreshed; the next exhaustion
    # belongs to the following month, not "in 0 seconds".
    boundary = datetime(2027, 1, 1, 0, 0, tzinfo=CST)
    assert quota_reset_at(boundary) == datetime(2027, 2, 1, 0, 0, tzinfo=CST).astimezone(UTC)


def test_probe_schedule_is_bounded_and_wakes_after_reset():
    mid_month = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    assert next_probe_seconds(mid_month) == PROBE_CAP_SECONDS
    # Two minutes before the reset: probe just after the reset (<= 5 minutes).
    before_reset = datetime(2026, 12, 31, 16, 0, tzinfo=UTC) - timedelta(minutes=2)
    seconds = next_probe_seconds(before_reset)
    assert 300 <= seconds <= 5 * 60
    # A frozen clock in the past must not create a multi-year pause.
    past = datetime(2026, 1, 1, tzinfo=UTC)
    assert next_probe_seconds(past) == PROBE_CAP_SECONDS
    assert next_probe_seconds(past) <= 7 * 24 * 3600


def test_guard_blocks_without_extending_and_clears_on_success():
    guard = FeishuQuotaGuard()
    now = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    first = guard.note_exhausted("cli_test", probe_seconds=600, now=now)
    assert first["blocked"] is True
    assert first["blocked_until"] == "2026-12-18T07:10:00Z"
    # A second failure 30s later must NOT push the probe out.
    second = guard.note_exhausted("cli_test", probe_seconds=600, now=now + timedelta(seconds=30))
    assert second["blocked"] is True
    assert second["blocked_until"] == "2026-12-18T07:10:00Z"
    assert guard.blocked("cli_test", now=now + timedelta(minutes=5)) is True
    assert guard.blocked("cli_test", now=now + timedelta(minutes=11)) is False
    # Time passes, probe fails again -> a new window.
    third = guard.note_exhausted("cli_test", probe_seconds=600, now=now + timedelta(minutes=11))
    assert third["blocked"] is True
    guard.note_success("cli_test", now=now + timedelta(minutes=12))
    assert guard.blocked("cli_test", now=now + timedelta(minutes=13)) is False
    assert guard.status("cli_test", now=now + timedelta(minutes=13))["last_success_at"] == "2026-12-18T07:12:00Z"


def test_guard_status_exposes_reset_and_monthly_count_only():
    guard = FeishuQuotaGuard()
    now = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    guard.record_call("cli_test", n=7, now=now)
    status = guard.status("cli_test", now=now)
    assert status["month_calls"] == 7
    assert status["resets_at_local"] == "2027-01-01 00:00"
    assert set(status) >= {
        "blocked",
        "blocked_until",
        "probe_at_local",
        "resets_at_local",
        "month_calls",
    }
    # A new month starts from zero.
    assert guard.month_calls("cli_test", now=datetime(2027, 1, 1, 0, 1, tzinfo=CST)) == 0


def test_is_quota_error_matches_code_or_message():
    assert is_quota_error(_quota_exhausted())
    assert is_quota_error(PlatformError("x", code="feishu_http_429")) is False
    assert is_quota_error(RuntimeError("This month's API call quota has been exceeded"))
    assert is_quota_error(RuntimeError("99991403"))


def test_guard_state_persists_across_a_restart(tmp_path):
    """A deploy mid-incident must not forget the pause or the monthly count."""
    path = tmp_path / "feishu_quota_state.json"
    now = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    first = FeishuQuotaGuard()
    first.attach(path)
    first.note_exhausted("cli_test", probe_seconds=3600, detail="quota", now=now)
    first.record_call("cli_test", n=3, now=now)
    first.flush()
    first.record_call("cli_test", n=1, now=now)  # flushed only on explicit flush
    first.flush()

    # New process: same file, fresh guard.
    second = FeishuQuotaGuard()
    second.attach(path)
    status = second.status("cli_test", now=now + timedelta(minutes=10))
    assert status["blocked"] is True
    assert status["blocked_until"] == "2026-12-18T08:00:00Z"
    assert status["detail"] == "quota"
    assert second.month_calls("cli_test", now=now) == 4

    # A corrupt file degrades to empty state, never raises.
    path.write_text("{not json", encoding="utf-8")
    third = FeishuQuotaGuard()
    third.attach(path)
    assert third.blocked("cli_test", now=now) is False


def test_guard_count_flushes_every_twenty_calls(tmp_path):
    path = tmp_path / "feishu_quota_state.json"
    guard = FeishuQuotaGuard()
    guard.attach(path)
    now = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    for _ in range(19):
        guard.record_call("cli_test", now=now)
    assert not path.exists() or "month_calls" not in path.read_text(encoding="utf-8")
    guard.record_call("cli_test", now=now)
    assert path.exists()
    reloaded = FeishuQuotaGuard()
    reloaded.attach(path)
    assert reloaded.month_calls("cli_test", now=now) == 20


# --------------------------------------------------------------------------
# adapter: 99991403 is actionable and non-retryable, recorded in the guard
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adapter_marks_99991403_non_retryable_and_actionable():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(
                429,
                json={
                    "code": QUOTA_EXHAUSTED_CODE,
                    "msg": "This month's API call quota has been exceeded",
                },
            )
        )
        with pytest.raises(PlatformError) as exc:
            await adapter.send_text_as_user(_account(), "ou_peer", "hi")
    assert exc.value.code == "feishu_99991403"
    assert exc.value.retryable is False
    assert "额度已用尽" in exc.value.message
    assert "2027" not in exc.value.message  # message is stable, date is in health
    assert quota_guard.blocked("cli_test") is True
    assert quota_guard.status("cli_test")["detail"]


@pytest.mark.asyncio
async def test_adapter_does_not_retry_99991403_through_the_gate(monkeypatch):
    adapter = FeishuAdapter(_settings())
    calls = {"n": 0}

    async def _fake_post(*args, **kwargs):  # noqa: ANN002, ANN003
        calls["n"] += 1
        return httpx.Response(429, json={"code": QUOTA_EXHAUSTED_CODE, "msg": "quota"})

    class _Client:
        def __init__(self, *a, **kw):  # noqa: ANN002, ANN003
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):  # noqa: ANN002
            return False

        async def post(self, *a, **kw):  # noqa: ANN002, ANN003
            return await _fake_post()

    import backend.app.platform.feishu as feishu_module
    from backend.app.services.resilience import PlatformGate

    monkeypatch.setattr(feishu_module.httpx, "AsyncClient", _Client)
    gate = PlatformGate()
    with pytest.raises(PlatformError) as exc:
        await gate.idempotent("feishu", lambda: adapter.send_text_as_user(_account(), "ou_peer", "hi"))
    assert exc.value.code == "feishu_99991403"
    assert calls["n"] == 1, "non-retryable quota error must be attempted exactly once"


@pytest.mark.asyncio
async def test_adapter_download_quota_error_is_actionable_and_non_retryable():
    adapter = FeishuAdapter(_settings())
    with respx.mock(assert_all_called=False) as mock:
        mock.get(
            "https://open.feishu.cn/open-apis/im/v1/messages/om_1/resources/fk_1"
        ).mock(
            return_value=httpx.Response(
                429, json={"code": QUOTA_EXHAUSTED_CODE, "msg": "quota exceeded"}
            )
        )
        with pytest.raises(PlatformError) as exc:
            await adapter.download_message_resource(_account(), "om_1", "fk_1", "file", as_user=True)
    assert exc.value.code == "feishu_99991403"
    assert exc.value.retryable is False
    assert "额度" in exc.value.message
    assert quota_guard.blocked("cli_test") is True


@pytest.mark.asyncio
async def test_adapter_success_counts_month_calls_but_does_not_clear_a_pause():
    adapter = FeishuAdapter(_settings())
    quota_guard.note_exhausted("cli_test")
    assert quota_guard.blocked("cli_test") is True
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_x"}})
        )
        await adapter.send_text_as_user(_account(), "ou_peer", "hi")
    assert quota_guard.month_calls("cli_test") == 1
    # One success (possibly an uncounted endpoint) must not unlock the pause:
    # only a whole successful mirror round clears it.
    assert quota_guard.blocked("cli_test") is True


@pytest.mark.asyncio
async def test_send_failure_with_quota_error_surfaces_as_a_failed_message():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)

        class _QuotaAdapter:
            platform = "feishu"

            async def send_text(self, account, to_platform_id, text, *, client_msg_id=None):
                raise _quota_exhausted()

        async with db.session() as session:
            owner = await session.get(User, owner_id)
            payload = await send_text(
                session,
                settings=settings,
                adapters=AdapterRegistry({"feishu": _QuotaAdapter()}, demo_mode=False),
                bus=EventBus(),
                owner=owner,
                platform="feishu",
                text="hi",
                to_handle="ou_peer",
                client_msg_id="quota-send-1",
            )
            assert payload["delivery_status"] == "failed"
            assert "[feishu_99991403]" in payload["error"]
            assert "额度已用尽" in payload["error"]
            stored = await session.scalar(
                select(Message).where(Message.client_msg_id == "quota-send-1")
            )
            assert stored is not None
            assert stored.delivery_status == "failed"
            assert "额度" in stored.error


# --------------------------------------------------------------------------
# mirror: pause quickly, no further calls, resume after reset
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mirror_pauses_on_quota_error_and_burns_no_more_calls(caplog):
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": f"oc_{i}", "chat_mode": "p2p"} for i in range(5)]
        fake.quota_error = _quota_exhausted()
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        assert mirror.status["state"] == "quota_exhausted"
        assert "2027-01-01 00:00" in mirror.status["detail"]
        assert "99991403" in mirror.status["detail"]
        assert quota_guard.blocked("cli_test") is True
        first_list_calls = fake.list_calls
        first_chat_calls = len(fake.chat_calls)
        # Subsequent polls while blocked must not touch a single API method.
        for _ in range(5):
            await mirror._poll_once()
        assert fake.list_calls == first_list_calls
        assert len(fake.chat_calls) == first_chat_calls
        assert mirror.status["state"] == "quota_exhausted"
        # Exactly one warning line for six polls: no per-chat, per-poll spam.
        assert caplog.text.count("monthly API quota exhausted") == 1
        assert "额度已用尽" in mirror.status["detail"]


@pytest.mark.asyncio
async def test_mirror_stops_mid_round_after_the_first_quota_failure():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": f"oc_{i}", "chat_mode": "p2p"} for i in range(10)]
        # list/search succeed, the first chat read hits the quota.
        original = fake.list_user_chat_messages

        async def _fail_on_first(account, chat_id, **kwargs):
            fake.chat_calls.append({"chat_id": chat_id, **kwargs})
            raise _quota_exhausted()

        fake.list_user_chat_messages = _fail_on_first  # type: ignore[method-assign]
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        assert mirror.status["state"] == "quota_exhausted"
        assert len(fake.chat_calls) == 1, "must stop the round at the first quota failure"
        assert fake.search_calls == 1


@pytest.mark.asyncio
async def test_poll_failure_status_uses_attempted_size_not_total_chats():
    """With idle chats skipped, 'all attempted failed' must still escalate."""
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": "oc_due", "chat_mode": "p2p"}, {"chat_id": "oc_idle", "chat_mode": "p2p"}]
        mirror = _mirror(settings, db, fake, owner_id)
        mirror._chat_state["oc_idle"] = {"next_at": 1e12, "interval": 60.0}
        original = fake.list_user_chat_messages

        async def _boom(account, chat_id, **kwargs):
            if chat_id == "oc_due":
                raise RuntimeError("sync exploded")
            return []

        fake.list_user_chat_messages = _boom  # type: ignore[method-assign]
        for _ in range(3):
            await mirror._poll_once()
        assert mirror.status["state"] == "error"
        assert "1/1" in mirror.status["detail"]


@pytest.mark.asyncio
async def test_mirror_resumes_after_probe_window_clears(monkeypatch):
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": "oc_1", "chat_mode": "p2p"}]
        mirror = _mirror(settings, db, fake, owner_id)
        quota_guard.note_exhausted("cli_test", probe_seconds=1200)
        mirror._mark_quota_exhausted(quota_guard.status("cli_test"))
        assert mirror.status["state"] == "quota_exhausted"
        # Simulate the probe window having passed without touching the guard's
        # private storage: advance the clock the mirror reads.
        real_now = datetime.now

        class _Later(datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: ANN001
                return real_now(tz) + timedelta(minutes=30)

        monkeypatch.setattr(
            "backend.app.services.feishu_quota.datetime", _Later, raising=True
        )
        # The guard reads the same module-level datetime, so blocked() is now
        # False and the mirror must resume and call the API again.
        await mirror._poll_once()
        assert mirror.status["state"] == "running"
        assert fake.list_calls >= 1


@pytest.mark.asyncio
async def test_mirror_sleeps_until_probe_then_short_interval():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        mirror = _mirror(settings, db, fake, owner_id)
        quota_guard.note_exhausted("cli_test", probe_seconds=1200)
        mirror._mark_quota_exhausted(quota_guard.status("cli_test"))
        assert mirror._sleep_seconds() > 1000
        quota_guard.reset()
        assert mirror._sleep_seconds() == float(max(settings.feishu_user_mirror_interval, 15))


@pytest.mark.asyncio
async def test_mirror_interval_floor_ignores_a_leftover_five_second_env():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        mirror = _mirror(settings, db, fake, owner_id)
        settings.feishu_user_mirror_interval = 5
        assert mirror._base_interval() == 15.0
        settings.feishu_user_mirror_interval = 45
        assert mirror._base_interval() == 45.0


@pytest.mark.asyncio
async def test_mirror_budget_pauses_polling_and_warns_without_calling():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": "oc_1", "chat_mode": "p2p"}]
        settings.feishu_api_monthly_budget = 5
        quota_guard.record_call("cli_test", n=5)
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        assert mirror.status["state"] == "paused"
        assert fake.list_calls == 0
        assert "预算" in mirror.status["detail"]
        assert "2027-01-01 00:00" in mirror.status["detail"]


# --------------------------------------------------------------------------
# mirror: discovery cache + incremental watermark + quiet-chat backoff
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discovery_is_cached_between_polls_but_first_poll_sees_all_chats():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": f"oc_{i}", "chat_mode": "p2p"} for i in range(45)]
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        assert len({c["chat_id"] for c in fake.chat_calls}) == 45
        assert fake.list_calls == 1 and fake.search_calls == 1
        # Second poll inside the discovery window: no re-list, no re-search.
        for chat in mirror._chats or []:
            mirror._chat_state[chat["chat_id"]]["next_at"] = 0.0
        await mirror._poll_once()
        assert fake.list_calls == 1
        assert fake.search_calls == 1
        # Discovery interval elapsed: refreshed once.
        mirror._chats_at = 0.0
        mirror._p2p_at = 0.0
        for chat in mirror._chats or []:
            mirror._chat_state[chat["chat_id"]]["next_at"] = 0.0
        await mirror._poll_once()
        assert fake.list_calls == 2


@pytest.mark.asyncio
async def test_incremental_poll_passes_start_time_from_the_per_chat_watermark():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": "oc_1", "chat_mode": "p2p"}]
        created_ms = 1795171910044
        fake.messages["oc_1"] = [_msg("om_1", created=str(created_ms))]
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        first = fake.chat_calls[0]
        # No watermark yet: bounded first sync, no start_time.
        assert "start_time" not in first
        assert first["max_pages"] == 4
        # Reset backoff so the second poll is due immediately.
        mirror._chat_state["oc_1"]["next_at"] = 0.0
        await mirror._poll_once()
        second = fake.chat_calls[1]
        # 300s lookback before the newest known message.
        assert second["start_time"] == (created_ms // 1000) - 300
        assert second["max_pages"] == 5


@pytest.mark.asyncio
async def test_quiet_chat_backs_off_and_new_message_snaps_back():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": "oc_1", "chat_mode": "p2p"}]
        mirror = _mirror(settings, db, fake, owner_id)
        settings.feishu_user_mirror_interval = 30
        settings.feishu_user_mirror_idle_interval = 600
        await mirror._poll_once()
        assert mirror._chat_state["oc_1"]["interval"] == 60.0
        mirror._chat_state["oc_1"]["next_at"] = 0.0
        await mirror._poll_once()
        assert mirror._chat_state["oc_1"]["interval"] == 120.0
        mirror._chat_state["oc_1"]["next_at"] = 0.0
        await mirror._poll_once()
        assert mirror._chat_state["oc_1"]["interval"] == 240.0
        mirror._chat_state["oc_1"]["next_at"] = 0.0
        await mirror._poll_once()
        assert mirror._chat_state["oc_1"]["interval"] == 480.0
        mirror._chat_state["oc_1"]["next_at"] = 0.0
        await mirror._poll_once()
        assert mirror._chat_state["oc_1"]["interval"] == 600.0  # capped
        # A new message resets the cycle to the base interval.
        fake.messages["oc_1"] = [_msg("om_new", created=str(1795171999000))]
        mirror._chat_state["oc_1"]["next_at"] = 0.0
        await mirror._poll_once()
        assert mirror._chat_state["oc_1"]["interval"] == 30.0


@pytest.mark.asyncio
async def test_default_intervals_keep_receive_latency_short():
    """The 30s/900s/1800s/600s defaults hid replies for minutes.

    A calm p2p chat backed off to a 600s ceiling and a brand-new personal
    conversation was only discovered when the p2p search cache expired after
    30 minutes, so a reply could sit unseen long enough to look like "飞书收不到
    消息". The defaults must cap that: quiet-chat ceiling <= 120s, discovery <=
    300s, p2p search <= 300s (the p2p search cache must not outlive discovery).
    """
    settings = _settings()
    assert settings.feishu_user_mirror_interval == 30
    assert settings.feishu_user_mirror_discovery_interval <= 300
    assert settings.feishu_user_mirror_search_interval <= 300
    assert settings.feishu_user_mirror_idle_interval <= 120
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": "oc_1", "chat_mode": "p2p"}]
        mirror = _mirror(settings, db, fake, owner_id)
        # Five quiet rounds: the ceiling is the default idle interval, not 600.
        await mirror._poll_once()
        for _ in range(5):
            mirror._chat_state["oc_1"]["next_at"] = 0.0
            await mirror._poll_once()
        assert mirror._chat_state["oc_1"]["interval"] == float(
            settings.feishu_user_mirror_idle_interval
        )
        # Discovery/search caches follow the same short defaults.
        assert mirror._discovery_interval() <= 300.0
        assert mirror._search_interval() <= 300.0


@pytest.mark.asyncio
async def test_incremental_fetch_does_not_duplicate_and_keeps_new_rows():
    async with scratch_db() as (settings, db, _root):
        owner_id = await _owner(db)
        fake = QuotaFake()
        fake.chats = [{"chat_id": "oc_1", "chat_mode": "p2p"}]
        fake.messages["oc_1"] = [_msg("om_1")]
        mirror = _mirror(settings, db, fake, owner_id)
        await mirror._poll_once()
        async with db.session() as session:
            assert len((await session.execute(select(Message))).scalars().all()) == 1
        fake.messages["oc_1"] = [_msg("om_2"), _msg("om_1")]  # newest first
        mirror._chat_state["oc_1"]["next_at"] = 0.0
        await mirror._poll_once()
        async with db.session() as session:
            rows = (await session.execute(select(Message))).scalars().all()
        assert {row.platform_msg_id for row in rows} == {"om_1", "om_2"}


# --------------------------------------------------------------------------
# health: quota is an error with reset advice; shapes stay locked
# --------------------------------------------------------------------------


class _HealthSettings:
    dingtalk_dws_enabled = False
    feishu_user_mirror_enabled = True
    feishu_app_id = "cli_test"
    feishu_api_monthly_budget = 300000


class _Account:
    platform = "feishu"
    status = "connected"
    token_expires_at = None


@pytest.mark.asyncio
async def test_health_reports_quota_exhausted_as_error_with_reset_date():
    quota_guard.reset()
    quota_guard.note_exhausted("cli_test")
    health = build_health(
        user=None,
        settings=_HealthSettings(),
        runners_status={"feishu": {"state": "running", "detail": "长连接线程已启动"}},
        accounts=[_Account()],
        dws_state=None,
        feishu_owners={
            "owner-a": {"feishu_mirror": {"state": "quota_exhausted", "detail": "x"}},
            "owner-b": {"feishu_mirror": {"state": "quota_exhausted", "detail": "x"}},
            "owner-c": {"feishu_mirror": {"state": "idle", "detail": ""}},
        },
    )
    row = health["platforms"]["feishu"]
    assert row["level"] == "error"
    assert "feishu_api_quota_exhausted" in row["reasons"]
    assert health["overall"] == "error"
    message = row["remediation"]["message"]
    assert "99991403" in message
    assert "2027-01-01 00:00" in message
    # The strip renders `reasons` before remediation.message, so the reset
    # date and the probe time must also be present as human text there.
    joined = "；".join(row["reasons"])
    assert "2027-01-01 00:00" in joined
    assert "免费版每月 100 万次" in joined
    assert "下次自动探测" in joined
    assert row["remediation"]["command"] is None
    assert row["remediation"]["url"] is None
    # Owner ids never leak into the payload.
    assert "owner-a" not in json.dumps(health, ensure_ascii=False)
    assert set(row) == {
        "channel", "channel_detail", "account", "dws", "level", "reasons", "remediation"
    }
    # Quota outranks an expired token: re-login would only hit the same wall.
    quota_guard.reset()
    expired = _Account()
    expired.token_expires_at = datetime.now(UTC) - timedelta(hours=1)
    expired.status = "expired"
    health = build_health(
        user=None,
        settings=_HealthSettings(),
        runners_status={"feishu": {"state": "running", "detail": ""}},
        accounts=[expired],
        dws_state=None,
        feishu_owners={"o": {"feishu_mirror": {"state": "quota_exhausted"}}},
    )
    row = health["platforms"]["feishu"]
    assert row["level"] == "error"
    assert "feishu_api_quota_exhausted" in row["reasons"]
    assert row["remediation"]["message"].startswith("飞书本月 API 调用额度已用尽")
    assert row["remediation"]["url"] is None


def test_health_quota_state_without_live_guard_still_flags_from_owner_state():
    """After a restart the guard is empty; the mirror's own state still counts."""
    quota_guard.reset()
    health = build_health(
        user=None,
        settings=_HealthSettings(),
        runners_status={"feishu": {"state": "running", "detail": ""}},
        accounts=[_Account()],
        dws_state=None,
        feishu_owners={"o": {"feishu_mirror": {"state": "quota_exhausted"}}},
    )
    row = health["platforms"]["feishu"]
    assert "feishu_api_quota_exhausted" in row["reasons"]
    assert row["level"] == "error"


def test_health_budget_pause_is_warning_and_send_still_ok():
    quota_guard.reset()
    quota_guard.record_call("cli_test", n=300000)
    health = build_health(
        user=None,
        settings=_HealthSettings(),
        runners_status={"feishu": {"state": "running", "detail": ""}},
        accounts=[_Account()],
        dws_state=None,
        feishu_owners={"o": {"feishu_mirror": {"state": "paused", "detail": "预算"}}},
    )
    row = health["platforms"]["feishu"]
    assert row["level"] == "warning"
    assert "feishu_mirror_budget_paused" in row["reasons"]
    assert health["overall"] == "degraded"
    assert "FEISHU_API_MONTHLY_BUDGET" in row["remediation"]["message"]
    assert "发送功能不受影响" in row["remediation"]["message"]
    assert "300000" in "；".join(row["reasons"])


def test_health_healthy_feishu_row_has_no_quota_reason():
    quota_guard.reset()
    health = build_health(
        user=None,
        settings=_HealthSettings(),
        runners_status={
            "feishu": {"state": "running", "detail": ""},
            "dingtalk": {"state": "disabled", "detail": ""},
            "wecom": {"state": "disabled", "detail": ""},
        },
        accounts=[_Account()],
        dws_state=None,
        feishu_owners={"o": {"feishu_mirror": {"state": "running", "detail": ""}}},
    )
    row = health["platforms"]["feishu"]
    assert row["reasons"] == []
    assert row["level"] == "ok"
    assert row["remediation"]["message"].endswith("运行正常。")


@pytest.mark.asyncio
async def test_health_endpoint_reads_quota_state_from_realtime_status(auth_client, app, monkeypatch):
    """The endpoint must surface a mirror quota pause without widening shapes."""
    from backend.app.services.feishu_quota import quota_guard as guard

    guard.reset()
    guard.note_exhausted("cli_test")
    app.state.settings.feishu_enabled = True
    app.state.settings.feishu_user_mirror_enabled = True

    def _fake_status(self):
        return {
            "feishu_mirror": {"state": "error", "detail": "x"},
            "owners": {
                "alice": {"feishu_mirror": {"state": "quota_exhausted", "detail": "额度"}},
                "bob": {"feishu_mirror": {"state": "running", "detail": ""}},
            },
            "dws": {},
        }

    monkeypatch.setattr(type(app.state.realtime), "status", _fake_status)
    monkeypatch.setattr(
        type(app.state.runners),
        "status",
        lambda self: {
            "feishu": {"state": "running", "detail": "长连接线程已启动"},
            "dingtalk": {"state": "disabled", "detail": "未启用"},
            "wecom": {"state": "disabled", "detail": "未启用"},
        },
    )
    response = await auth_client.get("/api/platforms/health")
    assert response.status_code == 200
    body = response.json()
    row = body["platforms"]["feishu"]
    assert row["level"] == "error"
    assert "feishu_api_quota_exhausted" in row["reasons"]
    assert "99991403" in row["remediation"]["message"]
    assert set(row) == {
        "channel", "channel_detail", "account", "dws", "level", "reasons", "remediation"
    }
    assert "alice" not in response.text
    guard.reset()


# --------------------------------------------------------------------------
# realtime aggregate: quota pause is visible, not "stopped"
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_realtime_aggregate_shows_quota_pause_instead_of_stopped():
    class _Mirror:
        def __init__(self, state: str) -> None:
            self.status = {"state": state, "detail": "x", "polls": 1, "messages": 0}

    manager = RealtimeManager.__new__(RealtimeManager)
    manager.settings = _settings(multi_user_channels=True)
    manager._started = True
    manager._dws_sidecars = {}
    manager._owners = {
        "alice": {"feishu_mirror": _Mirror("quota_exhausted")},
        "bob": {"feishu_mirror": _Mirror("running")},
    }
    manager.wecom = type("W", (), {"status": {"state": "stopped", "detail": ""}})()
    manager._dws_status = lambda: {"state": "disabled", "owners": {}}
    status = manager.status()
    aggregate = status["feishu_mirror"]
    assert aggregate["state"] == "error"
    assert "1 个因本月 API 额度用尽暂停" in aggregate["detail"]
    assert "1 个飞书镜像运行中" in aggregate["detail"]
    # Per-owner rows are untouched (consumers read the mirror status directly).
    assert status["owners"]["alice"]["feishu_mirror"]["state"] == "quota_exhausted"

    manager._owners = {
        "alice": {"feishu_mirror": _Mirror("paused")},
        "bob": {"feishu_mirror": _Mirror("running")},
    }
    assert manager.status()["feishu_mirror"]["state"] == "warning"
    assert "达月度调用预算暂停" in manager.status()["feishu_mirror"]["detail"]

    manager._owners = {"alice": {"feishu_mirror": _Mirror("running")}}
    assert manager.status()["feishu_mirror"]["state"] == "running"

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB = DATA_DIR / "app.db"


class Settings(BaseSettings):
    """Runtime configuration. Every value can be overridden by an env var."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Relay · 多平台消息台"
    env: str = "dev"
    host: str = "127.0.0.1"
    port: int = 8000
    secret_key: str = "dev-only-change-me"
    database_url: str = f"sqlite+aiosqlite:///{DEFAULT_DB.as_posix()}"
    data_dir: Path = DATA_DIR
    file_dir: Path = DATA_DIR / "files"
    frontend_dist: Path = BASE_DIR / "frontend" / "dist"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    session_cookie: str = "relay_session"
    session_ttl_hours: int = 24
    encryption_key: str = ""
    cookie_secure: bool = False

    # Demo / mock mode. The application is fully usable in this mode.
    demo_mode: bool = True
    dev_login: bool = True
    seed_demo: bool = True
    allow_registration: bool = True
    # Optional judge/demo login hint shown on the login page. Empty means the
    # page shows no credentials; a real deployment sets these in .env so the
    # account/password never live in the repository.
    demo_login_email: str = ""
    demo_login_password: str = ""
    auto_reply_enabled: bool = True
    # Mirrored messages (Feishu user-token / DingTalk dws / WeCom bridges) are
    # the normal receive path for 1:1 chats; only backfill older than this many
    # seconds is refused as an auto-reply trigger. A live message arrives within
    # roughly one poll interval (30s Feishu / 8s DingTalk) of its platform
    # timestamp, so 30 minutes separates live inbound from history backfill.
    auto_reply_mirror_fresh_seconds: int = 1800
    mock_latency_ms: int = 0
    enable_real_channels: bool = False
    # Start user-token mirrors/pollers for every connected account instead of
    # only the first operator. Bot/app channels stay single-owner.
    multi_user_channels: bool = False
    single_operator: bool = True

    # Feishu
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_redirect_uri: str = "http://127.0.0.1:8000/api/auth/feishu/callback"
    # User-identity paths (reply/send as the operator, personal-chat mirror,
    # resource download) need more than the original im:message scope. Keep the
    # request in sync with the permissions the app asks for in the console.
    feishu_oauth_scope: str = (
        "offline_access task:task:read task:task:write im:message "
        "im:message.send_as_user im:chat:readonly "
        "im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user "
        "search:message im:resource:upload contact:user.base:readonly"
    )
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    feishu_user_mirror_enabled: bool = False
    # Seconds between mirror poll cycles. The free Feishu plan gives a tenant
    # only 1,000,000 counted OpenAPI calls per month for ALL custom apps, and
    # the mirror is the only always-on caller. The budget below is the hard
    # safety net; this interval and the per-chat idle backoff keep the normal
    # burn far below it. ``FeishuUserMirror`` enforces a 15s floor in code so a
    # leftover 5s deployment value cannot quietly re-create the exhaustion.
    feishu_user_mirror_interval: int = 30
    # How often to re-list chats / re-search p2p conversations. Discovery is
    # the expensive part (search paginates), so it is cached in between. Kept
    # short (5 min for group list, 3 min for p2p search): a brand-new personal
    # conversation only becomes visible once search runs again, and the old
    # 900s/1800s caches left first replies unseen for up to half an hour.
    feishu_user_mirror_discovery_interval: int = 300
    feishu_user_mirror_search_interval: int = 300
    # A chat that produced no new messages backs off up to this many seconds
    # between checks (quiet conversations do not need 30s polling). Capped at
    # 120s: the old 600s ceiling meant a reply in a calm chat could sit unseen
    # for ten minutes while the operator watched an empty conversation.
    feishu_user_mirror_idle_interval: int = 120
    # Monthly counted-call budget for ALL Feishu OpenAPI calls Relay makes
    # (mirror polling + sends). One tenant quota is shared by every custom app,
    # so Relay leaves headroom for other integrations and its own sends: when
    # the budget is spent the mirror pauses until next month instead of running
    # the tenant quota down to zero, while sends keep working. 0 disables it.
    feishu_api_monthly_budget: int = 400_000
    feishu_enabled: bool = False

    # DingTalk
    dingtalk_client_id: str = ""
    dingtalk_client_secret: str = ""
    dingtalk_redirect_uri: str = "http://127.0.0.1:8000/api/auth/dingtalk/callback"
    dingtalk_robot_code: str = ""
    dingtalk_corp_id: str = ""
    dingtalk_enabled: bool = False
    dingtalk_dws_enabled: bool = False
    dingtalk_dws_command: str = "dws"
    dingtalk_dws_config_dir: str = ""
    dingtalk_dws_disable_keychain: bool = False
    dingtalk_dws_profile: str = "default"
    dingtalk_dws_role_types: str = "creator,executor,participant"
    dingtalk_dws_im_mirror_enabled: bool = False
    dingtalk_dws_im_interval: int = 8
    # Hard cap on per-owner ``dws event consume`` connections. Whether two
    # profiles can consume concurrently is UNVERIFIED (dws help only says
    # ``--force`` applies to ``--foreground`` and "lets cloud events be split
    # randomly"), so the count is bounded and anything beyond it reports
    # "unavailable" rather than silently getting no todo events.
    dingtalk_dws_max_connections: int = 3
    dingtalk_user_reply_enabled: bool = False

    # Read-only judge / demo mode. When enabled, the session created by the
    # account named in ``readonly_mode_account`` may browse everything but is
    # blocked from destructive or credential-changing endpoints (platform
    # config writes, unbinding, password change, conversation deletion).
    # Relay has no role model, so this is the only way to hand a reviewer the
    # operator account without also handing them the ability to break the demo.
    readonly_mode: bool = False
    readonly_mode_account: str = ""

    # Send group-chat messages as the signed-in operator instead of the bot.
    # Default on: the product requirement is that everything Relay sends looks
    # like it came from the operator. Feishu uses the user_access_token; DingTalk
    # needs a logged-in ``dws`` profile (DINGTALK_USER_REPLY_ENABLED). Set to
    # false to fall back to the old bot-identity behaviour for groups.
    group_send_as_user: bool = True

    # WeCom
    wecom_corp_id: str = ""
    wecom_agent_id: str = ""
    wecom_secret: str = ""
    wecom_contact_secret: str = ""
    wecom_aibot_id: str = ""
    wecom_aibot_secret: str = ""
    wecom_redirect_uri: str = "http://127.0.0.1:8000/api/auth/wecom/callback"
    wecom_enabled: bool = False
    # 接收消息服务器 URL 的回调凭据（企业微信「接收消息 → 设置 API 接收」）。
    # 配好之后才能在企业微信后台填「企业可信IP」，否则 60020 永远过不去。
    # Token / EncodingAESKey 由企业微信后台随机生成，两者都必填才算配置完成。
    wecom_callback_token: str = ""
    wecom_callback_aes_key: str = ""
    # Unverified/personal test tenants cannot enable the app callback, contacts
    # or archive APIs. In that mode only the aibot WebSocket is available.
    wecom_aibot_only: bool = False
    # WeCom personal bridge ("本人身份" channel). A WeCom tenant without
    # 企业认证 has no official user-identity surface at all: no user token, no
    # session archive, no external-contact API. The only way to read and send
    # as the operator is to bridge the official client, so this channel talks
    # to an out-of-process bridge over HTTP.
    #
    # `base_url` is deliberately empty by default: an empty value means
    # "channel disabled", which keeps a half-configured deployment from
    # silently pointing at nothing. Never default it to 127.0.0.1 — that hides
    # "not configured" and breaks the moment Relay moves to another host.
    wecom_personal_enabled: bool = False
    wecom_personal_base_url: str = ""
    wecom_personal_token: str = ""
    wecom_personal_interval: int = 8
    wecom_personal_timeout: int = 10

    # Official WeCom MCP 「消息」 capability. When set, send_text prefers the MCP
    # `message_send` tool, which sends **as the authorised member** (the only
    # official user-identity path; verified: the message reads back under the
    # operator's own name). The apikey is a credential — never logged — and
    # expires 7 days after the console authorisation.
    wecom_mcp_api_key: str = ""
    # Polling interval for the MCP receive mirror (chat_messages_list).
    wecom_mcp_interval: int = 10

    @property
    def wecom_mcp_enabled(self) -> bool:
        return bool((self.wecom_mcp_api_key or "").strip())

    # File handling
    max_file_mb: int = 50
    file_retention_days: int = 0  # 0 = keep forever

    # Message -> task smart extraction (optional, OFF by default).
    # When enabled, the message text the operator chose to extract is sent over
    # HTTPS to the configured LLM. Off by default so a deployment that never
    # opts in cannot leak a single message off the machine: with the switch off
    # every extraction is done locally with regex.
    task_extract_llm_enabled: bool = False
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    # Per-request timeout; on expiry the call degrades to regex instead of erroring.
    task_extract_timeout_seconds: float = 5
    # Characters of the message sent to the model; longer text is truncated.
    task_extract_max_chars: int = 2000

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def session_ttl_seconds(self) -> int:
        return self.session_ttl_hours * 3600

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_mb * 1024 * 1024

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.file_dir.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

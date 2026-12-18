"""Runtime configuration for the bridge.

The contract is security-sensitive: the bridge holds the operator's WeCom login,
so an empty shared secret must abort start-up instead of silently running an
unauthenticated sidecar. Every knob is an environment variable so a real
deployment only has to change ``BRIDGE_DRIVER`` to swap implementations.

``BRIDGE_TOKEN`` is deliberately **not** stripped: the value the operator puts
in Relay's ``WECOM_PERSONAL_TOKEN`` and the value here must match byte for
byte, so silently normalising one side would make a correct-looking token fail.
Only an all-whitespace value is rejected (as "empty"), and the README tells the
operator not to use leading/trailing whitespace.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

DEFAULT_VERSION = "1.0.0"
#: 20 MiB, matching Relay's ``wecom.py:MAX_FILE_BYTES`` outbound cap.
DEFAULT_MAX_FILE_BYTES = 20 * 1024 * 1024
#: Same 20 MiB cap for inbound resource downloads.
DEFAULT_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
#: Contract 1.1: Relay uses 10s for reads and 30s for writes.
DEFAULT_READ_TIMEOUT = 10.0
DEFAULT_WRITE_TIMEOUT = 30.0
#: Retention is opt-in: deleting msg_ids breaks old message ids, so the safe
#: default is "keep forever".
DEFAULT_RETENTION_DAYS = 0
#: Registry + mock state live here when ``BRIDGE_DB_PATH`` is unset. Kept inside
#: the package so the sidecar can be started from any working directory.
DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "data" / "registry.sqlite3"

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


class ConfigError(RuntimeError):
    """Raised when the environment cannot produce a safe, usable config."""


def _read_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    raise ConfigError(f"{name} 取值无法识别: {raw!r}（可选 true/false）")


def _read_int(env: Mapping[str, str], name: str, default: int, *, minimum: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数，收到 {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} 必须 >= {minimum}，收到 {value}")
    return value


def _read_float(
    env: Mapping[str, str], name: str, default: float, *, exclusive_minimum: float
) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是数字，收到 {raw!r}") from exc
    if value <= exclusive_minimum:
        raise ConfigError(f"{name} 必须 > {exclusive_minimum}，收到 {value}")
    return value


@dataclass(frozen=True, slots=True, repr=False)
class Settings:
    """Immutable start-up configuration.

    ``token`` is the shared secret Relay sends in ``X-Relay-Token``. It has no
    default on purpose: there is no safe empty value. It is also excluded from
    the generated repr (``repr(Settings)`` never contains the secret) and only
    all-whitespace values are rejected — a non-blank value is kept verbatim.
    """

    token: str = field(repr=False)
    driver: str = "mock"
    db_path: Path = DEFAULT_DB_PATH
    version: str = DEFAULT_VERSION
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES
    read_timeout: float = DEFAULT_READ_TIMEOUT
    write_timeout: float = DEFAULT_WRITE_TIMEOUT
    retention_days: int = DEFAULT_RETENTION_DAYS
    mock_logged_in: bool = True
    #: Windows OCR driver only: whether the controlled write path is enabled.
    #: Defaults to False; sending through OCR requires an explicit
    #: ``BRIDGE_OCR_ALLOW_WRITE=1`` (never enable it by accident).
    ocr_allow_write: bool = False
    host: str = "127.0.0.1"
    port: int = 8790

    def __post_init__(self) -> None:
        if not isinstance(self.token, str) or not self.token.strip():
            raise ConfigError(
                "BRIDGE_TOKEN 未设置或为空：拒绝以空密钥启动 wecom-bridge。"
                "请提供一个与 Relay 侧 WECOM_PERSONAL_TOKEN 相同的共享密钥。"
            )
        if not self.driver.strip():
            raise ConfigError("BRIDGE_DRIVER 不能为空")
        if self.max_file_bytes <= 0:
            raise ConfigError("BRIDGE_MAX_FILE_BYTES 必须为正数")
        if self.max_download_bytes <= 0:
            raise ConfigError("BRIDGE_MAX_DOWNLOAD_BYTES 必须为正数")
        if not (self.read_timeout > 0):
            raise ConfigError("BRIDGE_READ_TIMEOUT 必须为正数")
        if not (self.write_timeout > 0):
            raise ConfigError("BRIDGE_WRITE_TIMEOUT 必须为正数")
        if self.retention_days < 0:
            raise ConfigError("BRIDGE_RETENTION_DAYS 不能为负数")
        if not (1 <= self.port <= 65535):
            raise ConfigError(f"BRIDGE_PORT 越界: {self.port}")

    def __repr__(self) -> str:
        """Explicit repr that never contains the shared secret."""
        return (
            "Settings("
            "token='***', "
            f"driver={self.driver!r}, "
            f"db_path={str(self.db_path)!r}, "
            f"version={self.version!r}, "
            f"max_file_bytes={self.max_file_bytes}, "
            f"max_download_bytes={self.max_download_bytes}, "
            f"read_timeout={self.read_timeout}, "
            f"write_timeout={self.write_timeout}, "
            f"retention_days={self.retention_days}, "
            f"mock_logged_in={self.mock_logged_in}, "
            f"ocr_allow_write={self.ocr_allow_write}, "
            f"host={self.host!r}, "
            f"port={self.port})"
        )

    @property
    def driver_name(self) -> str:
        return self.driver.strip().lower()

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ
        # Keep the token verbatim: Relay compares it byte for byte. Only reject
        # an empty / whitespace-only value (never start unauthenticated).
        token = env.get("BRIDGE_TOKEN") or ""
        if not token.strip():
            raise ConfigError(
                "BRIDGE_TOKEN 未设置或为空：拒绝以空密钥启动 wecom-bridge。"
                "请提供一个与 Relay 侧 WECOM_PERSONAL_TOKEN 相同的共享密钥。"
            )
        driver = (env.get("BRIDGE_DRIVER") or "mock").strip().lower() or "mock"
        raw_db = (env.get("BRIDGE_DB_PATH") or "").strip()
        db_path = Path(raw_db).expanduser() if raw_db else DEFAULT_DB_PATH
        host = (env.get("BRIDGE_HOST") or "127.0.0.1").strip() or "127.0.0.1"
        version = (env.get("BRIDGE_VERSION") or DEFAULT_VERSION).strip() or DEFAULT_VERSION
        return cls(
            token=token,
            driver=driver,
            db_path=db_path,
            version=version,
            max_file_bytes=_read_int(
                env, "BRIDGE_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES, minimum=1
            ),
            max_download_bytes=_read_int(
                env,
                "BRIDGE_MAX_DOWNLOAD_BYTES",
                DEFAULT_MAX_DOWNLOAD_BYTES,
                minimum=1,
            ),
            read_timeout=_read_float(
                env, "BRIDGE_READ_TIMEOUT", DEFAULT_READ_TIMEOUT, exclusive_minimum=0.0
            ),
            write_timeout=_read_float(
                env, "BRIDGE_WRITE_TIMEOUT", DEFAULT_WRITE_TIMEOUT, exclusive_minimum=0.0
            ),
            retention_days=_read_int(
                env, "BRIDGE_RETENTION_DAYS", DEFAULT_RETENTION_DAYS, minimum=0
            ),
            mock_logged_in=_read_bool(env, "BRIDGE_MOCK_LOGGED_IN", True),
            ocr_allow_write=_read_bool(env, "BRIDGE_OCR_ALLOW_WRITE", False),
            host=host,
            port=_read_int(env, "BRIDGE_PORT", 8790, minimum=1),
        )


__all__ = [
    "ConfigError",
    "DEFAULT_DB_PATH",
    "DEFAULT_MAX_DOWNLOAD_BYTES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_READ_TIMEOUT",
    "DEFAULT_RETENTION_DAYS",
    "DEFAULT_VERSION",
    "DEFAULT_WRITE_TIMEOUT",
    "Settings",
]

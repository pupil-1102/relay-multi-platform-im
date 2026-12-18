"""Config hardening: secret never in repr, token kept verbatim, new knobs."""
from __future__ import annotations

import pytest

from bridge.app.config import ConfigError, Settings


def test_repr_never_contains_the_token(tmp_root):
    settings = Settings(
        token="super-secret-token-value",
        db_path=tmp_root / "cfg" / "registry.sqlite3",
    )
    text = repr(settings)
    assert "super-secret-token-value" not in text
    assert "token='***'" in text
    assert "driver='mock'" in text


def test_from_env_keeps_token_verbatim():
    token = "  padded-secret-token  "
    settings = Settings.from_env({"BRIDGE_TOKEN": token})
    assert settings.token == token, "token 不应被 strip（需与 Relay 逐字节一致）"
    assert "padded-secret-token" not in repr(settings)


@pytest.mark.parametrize("token", ["", " ", "\t\n"])
def test_whitespace_only_token_still_fails(token):
    with pytest.raises(ConfigError):
        Settings.from_env({"BRIDGE_TOKEN": token})


def test_new_environment_knobs_are_parsed():
    settings = Settings.from_env(
        {
            "BRIDGE_TOKEN": "t",
            "BRIDGE_MAX_FILE_BYTES": "1024",
            "BRIDGE_MAX_DOWNLOAD_BYTES": "2048",
            "BRIDGE_READ_TIMEOUT": "2.5",
            "BRIDGE_WRITE_TIMEOUT": "5.5",
            "BRIDGE_RETENTION_DAYS": "30",
        }
    )
    assert settings.max_file_bytes == 1024
    assert settings.max_download_bytes == 2048
    assert settings.read_timeout == 2.5
    assert settings.write_timeout == 5.5
    assert settings.retention_days == 30


def test_defaults_are_documented_safe_values(tmp_root):
    settings = Settings(token="t", db_path=tmp_root / "cfg" / "registry.sqlite3")
    assert settings.max_file_bytes == 20 * 1024 * 1024
    assert settings.max_download_bytes == 20 * 1024 * 1024
    assert settings.read_timeout == 10.0
    assert settings.write_timeout == 30.0
    assert settings.retention_days == 0

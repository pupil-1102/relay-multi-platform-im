"""The remediation command must reference the configured executable.

Bug pinned: it emitted a bare `dws`, which is not on PATH, so the operator's
copy-paste failed with CommandNotFoundException. That is worse than no command.
"""
from __future__ import annotations

from backend.app.services.platform_health import _dws_login_commands

EXE = r"D:\tools\dws\dws.exe"


def test_command_uses_the_configured_executable():
    one_liner, _env = _dws_login_commands(r"D:\relay-workspace\.dws", EXE)
    assert EXE in one_liner, "must call the real path, not a bare 'dws'"
    assert one_liner.startswith("$env:DWS_CONFIG_DIR=")
    assert "auth login" in one_liner


def test_command_always_scopes_the_profile():
    """A bare ``dws auth login`` switches ``currentProfile`` to the new account.

    Verified on this host: logging in without ``--profile`` moved
    ``currentProfile`` to the freshly authorised account, which would make
    every other user's dws calls act as that person.
    """
    for config_dir, exe in (
        (r"D:\relay-workspace\.dws", EXE),
        (None, EXE),
        (r"D:\relay-workspace\.dws", None),
        (None, None),
    ):
        one_liner, _env = _dws_login_commands(config_dir, exe)
        assert "--profile <corpId:userId>" in one_liner, one_liner


def test_command_quotes_a_path_with_spaces():
    spaced = r"C:\Program Files\dingtalk\dws.exe"
    one_liner, _env = _dws_login_commands(None, spaced)
    assert f'& "{spaced}"' in one_liner, "a path with spaces must be quoted"


def test_command_falls_back_to_bare_name_without_config():
    one_liner, _env = _dws_login_commands(None, None)
    assert one_liner == "dws auth login --profile <corpId:userId> --recommend"


def test_env_export_is_reported():
    _one, env = _dws_login_commands(r"D:\relay-workspace\.dws", EXE)
    assert "DWS_CONFIG_DIR" in env
    assert r"D:\relay-workspace\.dws" in env

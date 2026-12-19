"""``migrations/env.py`` must honour the URL the caller configured.

Regression guard for a real defect found in this round: ``env.py`` used to call
``get_settings()`` and overwrite ``config.set_main_option("sqlalchemy.url", ...)``
unconditionally. ``get_settings`` is ``lru_cache``-backed and reads ``.env``,
whose ``DATABASE_URL`` points at the **production** database. So any in-process
``alembic.command.upgrade()`` migrated production, no matter which URL the
caller had set on the ``Config`` — "rehearse the migration on a temp DB" was a
trap.

The test builds a ``Config`` aimed at a temp file, points ``Settings`` at the
real database so the fallback *would* hit it, runs ``command.upgrade`` in
process, and asserts: temp DB upgraded **and** the real database file is
byte-identical before and after. Flipping ``env.py`` back to "always
overwrite" makes this test red.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from backend.app import config as app_config

ROOT = Path(__file__).resolve().parents[2]
INI = ROOT / "alembic.ini"
HEAD = "a7b8c9d0e1f2"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _version(db: Path) -> str | None:
    con = sqlite3.connect(db)
    try:
        return con.execute("select version_num from alembic_version").fetchone()[0]
    finally:
        con.close()


@pytest.fixture
def production_guard(monkeypatch, tmp_path):
    """Make the Settings fallback point at a stand-in 'production' DB.

    A throwaway file stands in for the real one so the test is hermetic and
    never depends on (or touches) ``data/feishu_trial.db``. The stand-in is
    stamped at the previous revision so a mis-aimed upgrade would leave a
    visible mark (version bump) in addition to the hash change.
    """
    stand_in = tmp_path / "PRODUCTION_stand_in.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{stand_in.as_posix()}")
    command.upgrade(cfg, "e3f4a5b6c7d8")
    before_hash = _sha256(stand_in)
    before_version = _version(stand_in)

    class _Settings:
        database_url = f"sqlite+aiosqlite:///{stand_in.as_posix()}"

    # env.py imports get_settings from backend.app.config by name; patch the
    # cached accessor so the fallback resolves to the stand-in.
    monkeypatch.setattr(app_config, "get_settings", lambda: _Settings())
    return stand_in, before_hash, before_version


def test_in_process_upgrade_targets_the_configured_url_not_settings(production_guard, tmp_path):
    stand_in, before_hash, before_version = production_guard
    assert before_version == "e3f4a5b6c7d8"

    temp_db = tmp_path / "rehearsal.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{temp_db.as_posix()}")

    command.upgrade(cfg, "head")

    # The caller's DB was upgraded...
    assert _version(temp_db) == HEAD
    # ...and the Settings DB was not touched at all.
    assert _version(stand_in) == before_version
    assert _sha256(stand_in) == before_hash


def test_bare_ini_placeholder_still_resolves_through_settings(production_guard, tmp_path):
    """A plain ``Config(alembic.ini)`` carries only the ini placeholder URL.

    That placeholder is not a caller decision: the CLI path must keep resolving
    through ``Settings`` exactly as it did before the fix.
    """
    stand_in, before_hash, before_version = production_guard
    assert Config(str(INI)).get_main_option("sqlalchemy.url") == "sqlite+aiosqlite:///./data/app.db"

    command.upgrade(Config(str(INI)), "head")

    assert _version(stand_in) == HEAD, "placeholder must fall back to Settings"
    assert _sha256(stand_in) != before_hash


def test_percent_in_configured_url_is_not_double_escaped(production_guard, tmp_path):
    """A "%" in the caller's URL must survive Config interpolation exactly once.

    ``Config.set_main_option`` is configparser-backed and rejects a bare "%", so
    callers (``migrate.py``) escape it as "%%". ``env.py`` must then leave the
    value alone — re-escaping would turn it into "%%%%" and point the engine at
    a path containing a literal "%%".
    """
    stand_in, before_hash, _ = production_guard
    temp_db = tmp_path / "pct 100% db.sqlite"
    assert "%" in temp_db.as_posix()

    cfg = Config(str(INI))
    cfg.set_main_option(
        "sqlalchemy.url", f"sqlite+aiosqlite:///{temp_db.as_posix()}".replace("%", "%%")
    )

    command.upgrade(cfg, "head")

    assert temp_db.exists(), "caller URL with % must be used verbatim"
    assert _version(temp_db) == HEAD
    assert _sha256(stand_in) == before_hash

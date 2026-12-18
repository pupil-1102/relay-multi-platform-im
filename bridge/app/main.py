"""ASGI entry point used by uvicorn::

    python -m uvicorn bridge.app.main:app --port 8790

The app is built at import time on purpose: an empty ``BRIDGE_TOKEN`` (or an
unknown ``BRIDGE_DRIVER``) raises during import, so uvicorn exits immediately
instead of serving an unauthenticated or unusable sidecar.
"""
from __future__ import annotations

from .config import Settings
from .factory import create_app

app = create_app(Settings.from_env())

__all__ = ["app"]

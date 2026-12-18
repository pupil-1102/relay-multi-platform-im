"""``python -m bridge`` convenience runner.

Equivalent to ``uvicorn bridge.app.main:app`` with ``BRIDGE_HOST``/``BRIDGE_PORT``
applied. The documented deployment command is still the uvicorn one.
"""
from __future__ import annotations

import uvicorn

from .app.config import Settings


def main() -> None:
    settings = Settings.from_env()
    uvicorn.run(
        "bridge.app.main:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()

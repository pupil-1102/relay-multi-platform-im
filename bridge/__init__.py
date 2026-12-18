"""wecom-bridge: out-of-process sidecar for the WeCom personal-identity channel.

The bridge owns the operator's WeCom desktop-client login and exposes the frozen
HTTP contract v1 from ``docs/wecom-p0-taskboard.md`` section 1 to Relay's
``WeComPersonalMirror`` / ``WeComAdapter``. It is an independent runnable package::

    python -m uvicorn bridge.app.main:app --port 8790

See ``bridge/README.md`` for the environment-variable list and for how to add a
real driver next to the bundled mock one.
"""

__version__ = "1.0.0"

__all__ = ["__version__"]

"""
Entry point used by the `infapilot` Poetry script.

Adds the backend root to sys.path so that all existing package imports
(api, core, models, services) continue to work without renaming.
"""
from __future__ import annotations

import os
import sys

# Ensure the backend root is on the path when invoked via `poetry run infapilot`
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def serve() -> None:
    import uvicorn

    from core.config import settings  # noqa: PLC0415

    uvicorn.run(
        "main:app",
        app_dir=_ROOT,
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        log_level="debug" if settings.debug else "info",
    )

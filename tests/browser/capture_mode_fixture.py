"""Canonical capture smoke app with a fixture-local switch, never an HTTP admin endpoint."""
from pathlib import Path

from app.config import get_settings
from app.web.app import app as production


async def app(scope, receive, send):
    # The wrapper owns cwd, database, marker and loopback listener. Sample the
    # same settings object the routes read; do not fake responses or custody.
    if scope["type"] == "http":
        get_settings().read_only = Path("read-only").is_file()
    await production(scope, receive, send)

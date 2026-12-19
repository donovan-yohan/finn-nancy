"""Shared form and browser-origin checks."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from ipaddress import ip_address

from fastapi import HTTPException, Request

from ..config import get_settings


def local_origin(request: Request) -> str | None:
    # Configured origin is authoritative behind a reverse proxy. Without it,
    # trust only the loopback listener supplied by the server, never Host.
    origin = get_settings().plaid_origin
    if origin:
        return origin
    if request.scope.get("scheme") != "http":
        return None
    server = request.scope.get("server")
    if not server:
        return None
    host, port = server
    try:
        address = ip_address(host)
    except ValueError:
        return None
    if not address.is_loopback or type(port) is not int or not 0 < port < 65536:
        return None
    literal = f"[{address}]" if address.version == 6 else str(address)
    return f"http://{literal}" + (f":{port}" if port != 80 else "")


def dollars_to_cents(raw: str) -> int:
    """Parse a dollar string (optional leading '-') into integer cents.

    Ties round away from zero (ROUND_HALF_UP) so '19.995' -> 2000, matching how
    a human would round a half-cent rather than silently truncating it.
    """
    try:
        return int((Decimal(raw.strip()) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, AttributeError):
        raise HTTPException(400, "invalid amount") from None

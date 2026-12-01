"""Shared HTTP credentials and validation for the single-owner server."""

from __future__ import annotations

import hmac
import ipaddress
import os


def tokens_match(provided: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(provided.encode(), expected.encode())


def validate_server_access(host: str, *, remote: bool = False) -> None:
    """Refuse network exposure without a separately configured client credential."""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"
    token = os.environ.get("DIGITAL_CHILD_API_TOKEN", "").strip()
    if remote or not loopback or token:
        invalid = not token.isascii() or not token.isprintable() or any(c.isspace() for c in token)
        if len(token) < 32 or invalid:
            raise ValueError(
                "Для удалённого API задайте DIGITAL_CHILD_API_TOKEN: минимум 32 ASCII-символа "
                "без пробелов. Создание: "
                "python3 -c 'import secrets; print(secrets.token_urlsafe(32))'"
            )

"""The one validator of the loopback endpoint URL, shared by config validation and the embedding client."""
from __future__ import annotations

import ipaddress
import urllib.parse


def validate_loopback_url(value: str) -> str:
    """Return ``value`` when it is a plain ``http`` URL without credentials, query or fragment, with a valid port,
    whose host is localhost or a loopback address; otherwise raise ``ValueError`` naming the problem."""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("URL must be a plain http URL without credentials, query or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("URL has an invalid port") from exc
    try:
        local = parsed.hostname.casefold() == "localhost" or ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = parsed.hostname.casefold() == "localhost"
    if not local:
        raise ValueError("URL host must be localhost or a loopback IP")
    return value

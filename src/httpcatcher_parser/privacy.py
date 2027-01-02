"""Private creation modes and opt-in sanitization of exported records."""

import os
from urllib.parse import urlsplit, urlunsplit

REDACTED = "[REDACTED]"


def private_opener(path: str, flags: int) -> int:
    """Create new output files without granting group or other access."""
    return os.open(path, flags, 0o600)


def redact_url(url: str) -> str:
    """Keep the origin of absolute URLs. Omit opaque or malformed targets."""
    try:
        parts = urlsplit(url)
        if parts.scheme and parts.hostname:
            return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], "/", "", ""))
    except ValueError:
        pass
    return "/"


def redact_fields(message: dict) -> None:
    """Keep field names and order in an export, dropping values and cookie attributes."""
    for key in ("headers", "cookies"):
        if key in message:
            message[key] = [{"name": item["name"], "value": REDACTED} for item in message[key]]

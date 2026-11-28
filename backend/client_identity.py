import hashlib
import hmac
import ipaddress
import logging

logger = logging.getLogger(__name__)
_missing_header_warned = False  # log once per process, not once per request


def railway_client_ip(raw_headers: list[tuple[bytes, bytes]]) -> str | None:
    """Canonical right-most X-Forwarded-For address, or None when missing or malformed."""
    global _missing_header_warned
    final = None
    for name, value in raw_headers:
        if name.lower() == b"x-forwarded-for":
            final = value.split(b",")[-1]
    if final is None:
        if not _missing_header_warned:
            _missing_header_warned = True
            logger.warning("X-Forwarded-For header missing; per-IP rate limits are skipped for such requests")
        return None
    if any(byte < 32 or byte == 127 for byte in final if byte != 9):
        return None
    try:
        candidate = final.decode("ascii").strip(" \t")
        if not candidate or "%" in candidate:
            return None
        return ipaddress.ip_address(candidate).compressed
    except (UnicodeDecodeError, ValueError):
        return None


def rate_limit_key(secret: bytes, domain: str, identity: str) -> bytes:
    message = (
        b"ween-machine-rate-limit\0"
        + domain.encode("ascii")
        + b"\0"
        + identity.encode("ascii")
    )
    return hmac.new(secret, message, hashlib.sha256).digest()

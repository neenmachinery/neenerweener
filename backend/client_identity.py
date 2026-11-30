import hashlib
import hmac
import ipaddress
import logging

logger = logging.getLogger(__name__)
_missing_header_warned = False  # log once per process, not once per request


def railway_client_ip(raw_headers: list[tuple[bytes, bytes]]) -> str | None:
    """Canonical X-Real-IP address, or None when missing, repeated or malformed.

    Railway's edge overwrites X-Real-IP with the real client address, even when the
    client sends its own. It rewrites X-Forwarded-For as `<client>, <CDN edge>`, so the
    right-most entry is a CDN node that many visitors share; never read it.
    """
    global _missing_header_warned
    ip = _parse_real_ip([value for name, value in raw_headers if name.lower() == b"x-real-ip"])
    if ip is None and not _missing_header_warned:
        _missing_header_warned = True
        logger.warning("X-Real-IP header missing or invalid; per-IP rate limits are skipped for such requests")
    return ip


def _parse_real_ip(values: list[bytes]) -> str | None:
    if len(values) != 1:
        return None
    final = values[0]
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

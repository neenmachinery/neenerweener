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


def railway_rate_ip(raw_headers: list[tuple[bytes, bytes]]) -> str | None:
    """Per-IP rate-limit identity of the request: `rate_limit_ip` of X-Real-IP, or None."""
    ip = railway_client_ip(raw_headers)
    return rate_limit_ip(ip) if ip is not None else None


def rate_limit_ip(ip: str) -> str:
    """Identity for per-IP rate limits: IPv4 as is, IPv6 as its /64 network.

    One host or customer usually controls a whole IPv6 /64, so keying on the full
    address would give it unlimited buckets. IPv4-mapped IPv6 (::ffff:a.b.c.d) maps to
    the IPv4 address. Use only for rate limiting; it is not the client's address.
    Other IPv6 forms that embed IPv4 (deprecated IPv4-compatible ::a.b.c.d, Teredo
    2001::/32, 6to4 2002::/16) are not unwrapped, so their /64 can cover many clients.
    """
    address = ipaddress.ip_address(ip)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped.compressed
        return ipaddress.ip_network(f"{address.compressed}/64", strict=False).compressed
    return address.compressed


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

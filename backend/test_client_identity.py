import logging

import pytest

import client_identity
from client_identity import railway_client_ip


def real_ip(*values: bytes) -> list[tuple[bytes, bytes]]:
    return [(b"x-real-ip", value) for value in values]


CDN = (b"x-forwarded-for", b"203.0.113.50, 198.51.100.200")  # Railway edge: `<client>, <CDN node>`


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([], None),
        (real_ip(b""), None),
        (real_ip(b"   "), None),
        (real_ip(b"\t"), None),
        (real_ip(b"198.51.100.7"), "198.51.100.7"),
        (real_ip(b" 198.51.100.7\t"), "198.51.100.7"),
        (real_ip(b"attacker, 198.51.100.7"), None),
        (real_ip(b"198.51.100.7,"), None),
        ([(b"X-Real-IP", b"192.0.2.1")], "192.0.2.1"),
        ([CDN, *real_ip(b"203.0.113.50")], "203.0.113.50"),
        (real_ip(b"unknown"), None),
        (real_ip(b'"192.0.2.1"'), None),
        (real_ip(b"192.0.2.01"), None),
        (real_ip(b"2001:0db8:0:0::1"), "2001:db8::1"),
        (real_ip(b"::ffff:192.0.2.1"), "::ffff:192.0.2.1"),
        (real_ip(b"fe80::1%eth0"), None),
        (real_ip(b"[2001:db8::1]"), None),
        (real_ip(b"198.51.100.7:443"), None),
        (real_ip(b"[2001:db8::1]:443"), None),
        (real_ip(b"192.0.2.1\x00"), None),
        (real_ip(b"192.0.2.1\x1f"), None),
        (real_ip(b"192.0.2.1\xa0"), None),
        (real_ip(b"\r192.0.2.1"), None),
    ],
)
def test_railway_client_ip_input_classes(headers, expected, monkeypatch):
    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    assert railway_client_ip(headers) == expected


def test_missing_header_warns_once_without_header_contents(monkeypatch, caplog):
    monkeypatch.setattr(client_identity, "_missing_header_warned", False)
    with caplog.at_level(logging.WARNING, logger="client_identity"):
        assert railway_client_ip([(b"host", b"203.0.113.5")]) is None
        assert railway_client_ip([]) is None
        assert railway_client_ip(real_ip(b"198.51.100.7")) == "198.51.100.7"
    warnings = [r for r in caplog.records if r.name == "client_identity" and r.levelno == logging.WARNING]
    assert len(warnings) == 1, "missing X-Real-IP must log one warning per process"
    assert "X-Real-IP" in warnings[0].getMessage()
    assert "203.0.113.5" not in caplog.text and "198.51.100.7" not in caplog.text


def test_valid_header_does_not_warn(monkeypatch, caplog):
    monkeypatch.setattr(client_identity, "_missing_header_warned", False)
    with caplog.at_level(logging.WARNING, logger="client_identity"):
        assert railway_client_ip([CDN, *real_ip(b"198.51.100.7")]) == "198.51.100.7"
    assert not [r for r in caplog.records if r.name == "client_identity"]


def test_repeated_or_garbage_header_shares_the_one_warning(monkeypatch, caplog):
    monkeypatch.setattr(client_identity, "_missing_header_warned", False)
    with caplog.at_level(logging.WARNING, logger="client_identity"):
        assert railway_client_ip([(b"x-forwarded-for", b"bogus"), *real_ip(b"bogus")]) is None
        first = [r for r in caplog.records if r.name == "client_identity"]
        assert len(first) == 1, "a garbage X-Real-IP must warn like a missing one"
        assert railway_client_ip(real_ip(b"192.0.2.1", b"192.0.2.2")) is None
        assert railway_client_ip(real_ip(b"")) is None
        assert railway_client_ip([]) is None
    warnings = [r for r in caplog.records if r.name == "client_identity"]
    assert len(warnings) == 1, "missing or invalid X-Real-IP must log one warning per process"
    assert "bogus" not in caplog.text and "192.0.2.1" not in caplog.text


def test_admin_login_rate_identity_warns_when_header_missing(monkeypatch, caplog):
    from auth import RateIdentity

    monkeypatch.setattr(client_identity, "_missing_header_warned", False, raising=False)
    with caplog.at_level(logging.WARNING):
        identity = RateIdentity.from_headers(b"r" * 32, [(b"host", b"203.0.113.5")])
    assert identity.ip is None
    warnings = [r for r in caplog.records if "X-Real-IP" in r.getMessage()]
    assert len(warnings) == 1, "admin login must warn when X-Real-IP is missing"
    assert "203.0.113.5" not in caplog.text


def test_forwarded_for_without_real_ip_has_no_client_ip(monkeypatch):
    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    assert railway_client_ip([CDN]) is None, "the right-most X-Forwarded-For entry is a shared CDN node"


def test_repeated_real_ip_has_no_client_ip(monkeypatch):
    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    headers = [CDN, *real_ip(b"192.0.2.1", b"203.0.113.50")]
    assert railway_client_ip(headers) is None, "a repeated X-Real-IP is ambiguous"


def test_spoofed_forwarded_for_does_not_change_identity(monkeypatch):
    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    spoofed = [(b"x-forwarded-for", b"192.0.2.99, 198.51.100.1"), *real_ip(b"203.0.113.50")]
    assert railway_client_ip(spoofed) == railway_client_ip([CDN, *real_ip(b"203.0.113.50")]) == "203.0.113.50"


# Per-IP rate limits key IPv6 on its /64: one host or customer usually holds a whole /64.
@pytest.mark.parametrize(
    ("ip", "expected"),
    [
        ("198.51.100.7", "198.51.100.7"),
        ("::ffff:192.0.2.1", "192.0.2.1"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
    ],
)
def test_rate_limit_ip(ip, expected):
    from client_identity import rate_limit_ip

    assert rate_limit_ip(ip) == expected


def test_same_ipv6_64_shares_one_rate_key(monkeypatch):
    from client_identity import railway_rate_ip

    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    first = railway_rate_ip(real_ip(b"2001:db8:1:2::1"))
    assert first == railway_rate_ip(real_ip(b"2001:db8:1:2::1e"))
    assert first == railway_rate_ip(real_ip(b"2001:0db8:0001:0002:abcd:1234:5678:9abc"))
    assert first != railway_rate_ip(real_ip(b"2001:db8:1:3::1"))


def test_ipv4_mapped_ipv6_shares_the_ipv4_rate_key(monkeypatch):
    from client_identity import railway_rate_ip

    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    assert railway_rate_ip(real_ip(b"::ffff:192.0.2.1")) == railway_rate_ip(real_ip(b"192.0.2.1")) == "192.0.2.1"
    assert railway_rate_ip(real_ip(b"192.0.2.1")) != railway_rate_ip(real_ip(b"192.0.2.2"))


def test_missing_real_ip_has_no_rate_ip(monkeypatch):
    from client_identity import railway_rate_ip

    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    assert railway_rate_ip([CDN]) is None
    assert railway_rate_ip(real_ip(b"bogus")) is None


def test_admin_login_ip_bucket_covers_the_ipv6_64(monkeypatch):
    from auth import RateIdentity

    monkeypatch.setattr(client_identity, "_missing_header_warned", True)
    secret = b"r" * 32
    a = RateIdentity.from_headers(secret, real_ip(b"2001:db8:1:2::1")).ip
    assert a is not None
    assert a == RateIdentity.from_headers(secret, real_ip(b"2001:db8:1:2::1e")).ip
    assert a != RateIdentity.from_headers(secret, real_ip(b"2001:db8:1:3::1")).ip
    mapped = RateIdentity.from_headers(secret, real_ip(b"::ffff:192.0.2.1")).ip
    assert mapped == RateIdentity.from_headers(secret, real_ip(b"192.0.2.1")).ip


def test_app_rate_ip_for_cli_agent_canvas_forum_limits_is_the_64(monkeypatch):
    from starlette.requests import Request

    import app

    monkeypatch.setattr(client_identity, "_missing_header_warned", True)

    def request(ip: bytes) -> Request:
        return Request({"type": "http", "method": "POST", "path": "/", "headers": [(b"x-real-ip", ip)]})

    assert app.trusted_client_ip(request(b"2001:db8:1:2::1")) == "2001:db8:1:2::/64"
    assert app.trusted_client_ip(request(b"2001:db8:1:2::1e")) == "2001:db8:1:2::/64"
    assert app.trusted_client_ip(request(b"::ffff:192.0.2.1")) == "192.0.2.1"
    assert app.trusted_client_ip(request(b"198.51.100.7")) == "198.51.100.7"

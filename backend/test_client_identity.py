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

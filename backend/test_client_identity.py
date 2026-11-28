import logging

import pytest

import client_identity
from client_identity import railway_client_ip


def xff(*values: bytes) -> list[tuple[bytes, bytes]]:
    return [(b"x-forwarded-for", value) for value in values]


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([], None),
        (xff(b""), None),
        (xff(b"   "), None),
        (xff(b"\t"), None),
        (xff(b"198.51.100.7"), "198.51.100.7"),
        (xff(b" 198.51.100.7\t"), "198.51.100.7"),
        (xff(b"attacker, 203.0.113.1, 198.51.100.7"), "198.51.100.7"),
        (xff(b"198.51.100.7,"), None),
        (xff(b"192.0.2.1", b"bad, 2001:0db8::1"), "2001:db8::1"),
        ([(b"X-Forwarded-For", b"192.0.2.1")], "192.0.2.1"),
        (xff(b"unknown"), None),
        (xff(b'"192.0.2.1"'), None),
        (xff(b"192.0.2.01"), None),
        (xff(b"2001:0db8:0:0::1"), "2001:db8::1"),
        (xff(b"::ffff:192.0.2.1"), "::ffff:192.0.2.1"),
        (xff(b"fe80::1%eth0"), None),
        (xff(b"[2001:db8::1]"), None),
        (xff(b"198.51.100.7:443"), None),
        (xff(b"[2001:db8::1]:443"), None),
        (xff(b"192.0.2.1\x00"), None),
        (xff(b"192.0.2.1\x1f"), None),
        (xff(b"192.0.2.1\xa0"), None),
        (xff(b"\r192.0.2.1"), None),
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
        assert railway_client_ip(xff(b"198.51.100.7")) == "198.51.100.7"
    warnings = [r for r in caplog.records if r.name == "client_identity" and r.levelno == logging.WARNING]
    assert len(warnings) == 1, "missing X-Forwarded-For must log one warning per process"
    assert "X-Forwarded-For" in warnings[0].getMessage()
    assert "203.0.113.5" not in caplog.text and "198.51.100.7" not in caplog.text


def test_present_header_does_not_warn(monkeypatch, caplog):
    monkeypatch.setattr(client_identity, "_missing_header_warned", False)
    with caplog.at_level(logging.WARNING, logger="client_identity"):
        assert railway_client_ip(xff(b"")) is None
        assert railway_client_ip(xff(b"bogus")) is None
    assert not [r for r in caplog.records if r.name == "client_identity"]


def test_admin_login_rate_identity_warns_when_header_missing(monkeypatch, caplog):
    from auth import RateIdentity

    monkeypatch.setattr(client_identity, "_missing_header_warned", False, raising=False)
    with caplog.at_level(logging.WARNING):
        identity = RateIdentity.from_headers(b"r" * 32, [(b"host", b"203.0.113.5")])
    assert identity.ip is None
    warnings = [r for r in caplog.records if "X-Forwarded-For" in r.getMessage()]
    assert len(warnings) == 1, "admin login must warn when X-Forwarded-For is missing"
    assert "203.0.113.5" not in caplog.text

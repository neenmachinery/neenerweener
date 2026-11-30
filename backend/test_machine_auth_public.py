from fastapi.testclient import TestClient

import app


def test_cli_challenge_public_endpoint_exists(monkeypatch):
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("ADMIN_SSH_KEYS", "[]")
    response = TestClient(app.app).post(
        "/api/cli/auth/challenge",
        json={"key_fingerprint": "SHA256:" + "a" * 43},
    )
    assert response.status_code == 503
    assert response.json() == {"detail": "machine authentication unavailable"}


def test_cli_challenge_message_format_matches_cli_fixture():
    # cli/tests/test_cli.py SERVER_MESSAGE copies this string; the CLI refuses to sign anything else.
    import uuid
    from datetime import datetime, timezone

    from machine_auth import auth_message

    message = auth_message(
        uuid.UUID("123e4567-e89b-12d3-a456-426614174000"),
        "SHA256:fp",
        bytes(32),
        "https://s.example",
        datetime(2099, 1, 1, tzinfo=timezone.utc),
    )
    assert message == (
        "ween-cli-auth-v1\n"
        "challenge_id:123e4567-e89b-12d3-a456-426614174000\n"
        "key_fingerprint:SHA256:fp\n"
        "nonce:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
        "audience:https://s.example\n"
        "expires_at:2099-01-01T00:00:00Z\n"
    )


def test_server_fingerprint_matches_ssh_keygen_fingerprint_the_cli_sends(tmp_path):
    import subprocess

    from machine_auth import parse_ed25519_public_key

    private = tmp_path / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)], check=True)
    public = " ".join(private.with_suffix(".pub").read_text().split()[:2])
    local = subprocess.run(["ssh-keygen", "-lf", str(private), "-E", "sha256"], capture_output=True, text=True, check=True).stdout.split()[1]
    assert parse_ed25519_public_key(public)[1] == local


# libsodium's has_small_order() blocklist (crypto_core/ed25519/ref10), as little-endian encodings.
SMALL_ORDER_ENCODINGS = [
    bytes(32),
    b"\x01" + bytes(31),
    bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"),
    bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"),
    b"\xec" + b"\xff" * 30 + b"\x7f",  # p - 1
    b"\xed" + b"\xff" * 30 + b"\x7f",  # p, non-canonical 0
    b"\xee" + b"\xff" * 30 + b"\x7f",  # p + 1, non-canonical 1
]


def _ssh_ed25519(point: bytes) -> str:
    import base64
    import struct

    def field(value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + value

    return "ssh-ed25519 " + base64.b64encode(field(b"ssh-ed25519") + field(point)).decode()


def _with_sign_bit(point: bytes) -> bytes:
    return point[:31] + bytes([point[31] | 0x80])


def test_small_order_public_keys_are_rejected():
    import pytest

    from machine_auth import parse_agent_ed25519_public_key, parse_ed25519_public_key

    for point in SMALL_ORDER_ENCODINGS:
        for variant in (point, _with_sign_bit(point)):
            for parse in (parse_ed25519_public_key, parse_agent_ed25519_public_key):
                with pytest.raises(ValueError):
                    parse(_ssh_ed25519(variant))


def test_non_canonical_public_keys_are_rejected():
    import pytest

    from machine_auth import parse_ed25519_public_key

    p = 2**255 - 19
    for y in (p, p + 2, p + 18, 2**255 - 1):
        for variant in (y, y | 1 << 255):
            with pytest.raises(ValueError):
                parse_ed25519_public_key(_ssh_ed25519(variant.to_bytes(32, "little")))


def test_small_order_blocklist_matches_curve_arithmetic():
    # Independent check: every canonical blocklist y decodes to a point P with 8P = identity.
    p = 2**255 - 19
    d = -121665 * pow(121666, -1, p) % p

    def add(a, b):
        (x1, y1), (x2, y2) = a, b
        t = d * x1 * x2 * y1 * y2 % p
        return ((x1 * y2 + x2 * y1) * pow(1 + t, -1, p) % p, (y1 * y2 + x1 * x2) * pow(1 - t, -1, p) % p)

    for point in SMALL_ORDER_ENCODINGS:
        y = int.from_bytes(point, "little") & ((1 << 255) - 1)
        if y >= p:
            continue
        xx = (y * y - 1) * pow(d * y * y + 1, -1, p) % p
        x = pow(xx, (p + 3) // 8, p)
        if x * x % p != xx:
            x = x * pow(2, (p - 1) // 4, p) % p
        assert x * x % p == xx
        q = (x, y)
        for _ in range(3):
            q = add(q, q)
        assert q == (0, 1)


def test_ssh_keygen_ed25519_keys_still_parse(tmp_path):
    import subprocess

    from machine_auth import parse_agent_ed25519_public_key

    for index in range(20):
        private = tmp_path / f"id_{index}"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "c@h", "-f", str(private)], check=True)
        line = private.with_suffix(".pub").read_text().strip()
        assert parse_agent_ed25519_public_key(line)[0] == " ".join(line.split()[:2])

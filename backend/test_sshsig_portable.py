import json
import subprocess
import uuid
from datetime import datetime, timezone

from machine_auth import (
    NAMESPACE,
    SUPPORTED_SCOPES,
    _message,
    _parse_keys,
    _verify_signature,
)


def _sign(key_path, message_path, namespace):
    signature_path = message_path.with_suffix(message_path.suffix + ".sig")
    signature_path.unlink(missing_ok=True)
    subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-f", key_path, "-n", namespace, message_path],
        check=True,
        capture_output=True,
        timeout=10,
    )
    return signature_path.read_text()


def test_system_sshsig_verifies_exact_namespace_and_message(tmp_path):
    key_path = tmp_path / "key"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key_path],
        check=True,
        capture_output=True,
        timeout=10,
    )
    public_key = " ".join(key_path.with_suffix(".pub").read_text().split()[:2])
    config = json.dumps(
        [
            {
                "name": "portable-test",
                "public_key": public_key,
                "scopes": sorted(SUPPORTED_SCOPES),
            }
        ]
    )
    key = next(iter(_parse_keys(config).values()))
    message = _message(
        uuid.UUID("12345678-1234-5678-1234-567812345678"),
        key.fingerprint,
        b"n" * 32,
        "https://example.test",
        datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    ).encode()
    message_path = tmp_path / "message"
    message_path.write_bytes(message)

    signature = _sign(key_path, message_path, NAMESPACE)
    assert _verify_signature(message, signature, key)
    assert not _verify_signature(message + b"changed", signature, key)

    wrong_namespace_signature = _sign(key_path, message_path, "wrong-namespace")
    assert not _verify_signature(message, wrong_namespace_signature, key)


def test_identity_point_key_with_forged_signature_is_refused():
    # Auditor repro: with public key = identity point, an SSHSIG whose Ed25519 signature is
    # R = identity, S = 0 verified for any message under OpenSSH 10.2, so the key must be refused at parse time.
    import base64
    import struct

    import pytest

    from machine_auth import parse_agent_ed25519_public_key

    def field(value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + value

    identity = b"\x01" + bytes(31)
    public_blob = field(b"ssh-ed25519") + field(identity)
    public_key = "ssh-ed25519 " + base64.b64encode(public_blob).decode()
    with pytest.raises(ValueError):
        parse_agent_ed25519_public_key(public_key + " forged@host")
    with pytest.raises(ValueError):
        _parse_keys(json.dumps([{"name": "forged", "public_key": public_key, "scopes": sorted(SUPPORTED_SCOPES)}]))

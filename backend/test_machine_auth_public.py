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

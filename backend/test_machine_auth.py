import asyncio
import base64
import concurrent.futures
import json
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, insert, inspect, select, text, update

import app
import machine_auth
from auth import (
    AuthStore,
    admin_login_failures,
    admin_sessions,
    hash_password,
)
from auth import (
    main as auth_main,
)
from client_identity import railway_client_ip, rate_limit_key
from machine_auth import (
    CHALLENGE_SECONDS,
    NAMESPACE,
    InvalidProof,
    MachineAuthConfig,
    MachineAuthStore,
    machine_auth_challenges,
    machine_auth_events,
    machine_auth_tokens,
    Throttled,
    safe_config_summary,
)
from timeline import TimelineStore, timeline_entries

SCOPES = ["timeline:create", "timeline:read"]
# Well-formed armor that never verifies, so it counts as a failed proof.
WRONG_SIGNATURE = "-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n"


@pytest.fixture
def key_pair(tmp_path):
    private = tmp_path / "key"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)], check=True
    )
    parts = private.with_suffix(".pub").read_text().split()
    return private, " ".join(parts[:2])


@pytest.fixture
def machine_app(monkeypatch, key_pair, database_url):
    private, public = key_pair
    rate_secret = b"r" * 32
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("RATE_LIMIT_KEY", rate_secret.decode("ascii"))
    monkeypatch.setenv(
        "ADMIN_SSH_KEYS",
        json.dumps([{"name": "fixture-key", "public_key": public, "scopes": SCOPES}]),
    )
    machine_store = MachineAuthStore(database_url)
    auth_store = AuthStore(database_url)
    timeline_store = TimelineStore(database_url)
    with machine_store.engine.begin() as connection:
        for table in (
            machine_auth_events,
            machine_auth_tokens,
            machine_auth_challenges,
            admin_login_failures,
            admin_sessions,
            timeline_entries,
        ):
            connection.execute(delete(table))
    monkeypatch.setattr(app, "machine_auth_store", machine_store)
    monkeypatch.setattr(app, "auth_store", auth_store)
    monkeypatch.setattr(app, "timeline_store", timeline_store)
    monkeypatch.setattr(app.app.state, "machine_auth_configured", True)
    monkeypatch.setattr(app.app.state, "machine_auth_config", MachineAuthConfig.from_env())
    yield private, public, machine_store, rate_secret
    machine_store.close()
    auth_store.close()
    timeline_store.close()


def sign(private, message, namespace=NAMESPACE):
    return subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-n", namespace, "-f", str(private)],
        input=message,
        text=True,
        capture_output=True,
        check=True,
    ).stdout


def challenge_and_token(client, private, fingerprint=None):
    config = app.app.state.machine_auth_config
    fingerprint = fingerprint or next(iter(config.keys))
    challenge = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
    )
    assert challenge.status_code == 201
    payload = challenge.json()
    signature = sign(private, payload["message"])
    token = client.post(
        "/api/cli/auth/token",
        json={"challenge_id": payload["challenge_id"], "signature": signature},
    )
    return challenge, token


@pytest.mark.parametrize("form", ["canonical", "trailing_space", "trailing_lf", "trailing_tab", "doubled_separator"])
def test_main_accepted_key_forms_complete_cli_exchange(machine_app, monkeypatch, form):
    private, public, _store, _secret = machine_app
    encoded = public.split()[1]
    forms = {
        "canonical": public,
        "trailing_space": public + " ",
        "trailing_lf": public + "\n",
        "trailing_tab": public + "\t",
        "doubled_separator": "ssh-ed25519  " + encoded,
    }
    monkeypatch.setenv("ADMIN_SSH_KEYS", json.dumps([{"name": "fixture-key", "public_key": forms[form], "scopes": SCOPES}]))
    with TestClient(app.app) as client:
        app.app.state.machine_auth_config = MachineAuthConfig(
            machine_auth._parse_keys(json.dumps([{"name": "fixture-key", "public_key": forms[form], "scopes": SCOPES}])),
            "http://127.0.0.1",
            b"r" * 32,
            True,
        )
        challenge, token = challenge_and_token(client, private)
    assert challenge.status_code == 201
    assert token.status_code == 200


def test_strict_key_config_and_safe_helper(machine_app, monkeypatch, tmp_path):
    _private, public, _store, _secret = machine_app
    second_private = tmp_path / "second-key"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(second_private)],
        check=True,
    )
    second_public = " ".join(second_private.with_suffix(".pub").read_text().split()[:2])
    config = MachineAuthConfig.from_env()
    summary = safe_config_summary(config.keys)
    assert config.valid
    assert summary == [
        {
            "name": "fixture-key",
            "fingerprint": next(iter(config.keys)),
            "scopes": SCOPES,
        }
    ]
    bad_values = [
        None,
        "",
        "{}",
        "[]",
        "null",
        json.dumps(
            [{"name": "x", "public_key": public + " comment", "scopes": SCOPES}]
        ),
        json.dumps([{"name": "x", "public_key": public, "scopes": []}]),
        json.dumps([{"name": "x", "public_key": public, "scopes": ["timeline:read"]}]),
        json.dumps(
            [{"name": "x", "public_key": public, "scopes": SCOPES, "extra": True}]
        ),
        json.dumps(
            [
                {"name": "x", "public_key": public, "scopes": SCOPES},
                {"name": "x", "public_key": second_public, "scopes": SCOPES},
            ]
        ),
        json.dumps(
            [
                {"name": "x", "public_key": public, "scopes": SCOPES},
                {"name": "y", "public_key": public, "scopes": SCOPES},
            ]
        ),
    ]
    for value in bad_values:
        if value is None:
            monkeypatch.delenv("ADMIN_SSH_KEYS", raising=False)
        else:
            monkeypatch.setenv("ADMIN_SSH_KEYS", value)
        assert not MachineAuthConfig.from_env().valid


def test_config_helper_prints_only_safe_fields(machine_app, capsys):
    _private, public, _store, _secret = machine_app
    assert auth_main(["validate-ssh-keys"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    parsed = json.loads(output.out)
    assert parsed[0]["name"] == "fixture-key"
    assert parsed[0]["fingerprint"].startswith("SHA256:")
    assert public not in output.out


def test_challenge_known_and_unknown_are_indistinguishable(machine_app):
    _private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    known = next(iter(MachineAuthConfig.from_env().keys))
    unknown = "SHA256:" + "a" * 43
    responses = [
        client.post("/api/cli/auth/challenge", json={"key_fingerprint": value})
        for value in (known, unknown)
    ]
    for response in responses:
        assert response.status_code == 201
        assert response.headers["Cache-Control"] == "no-store"
        assert set(response.json()) == {
            "challenge_id",
            "message",
            "namespace",
            "expires_at",
        }
        assert response.json()["namespace"] == NAMESPACE
    with store.engine.connect() as connection:
        rows = connection.execute(select(machine_auth_challenges)).mappings().all()
    assert len(rows) == 1
    assert rows[0]["key_fingerprint"] == known
    unknown_exchange = client.post(
        "/api/cli/auth/token",
        json={
            "challenge_id": responses[1].json()["challenge_id"],
            "signature": "not a signature",
        },
    )
    assert unknown_exchange.status_code == 401
    assert unknown_exchange.json() == {"detail": "invalid key proof"}


def test_exact_message_namespace_audience_and_openssh_interop(machine_app, monkeypatch):
    private, _public, _store, _secret = machine_app
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(machine_auth, "datetime", FixedDateTime)
    client = TestClient(app.app, base_url="http://127.0.0.1")
    challenge, token = challenge_and_token(client, private)
    body = challenge.json()
    lines = body["message"].splitlines()
    assert lines[0] == "ween-cli-auth-v1"
    assert lines[1] == f"challenge_id:{body['challenge_id']}"
    assert lines[2].startswith("key_fingerprint:SHA256:")
    assert lines[3].startswith("nonce:")
    assert lines[4] == "audience:http://127.0.0.1"
    assert lines[5] == f"expires_at:{body['expires_at']}"
    assert CHALLENGE_SECONDS == 5 * 60
    assert datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")) - now == timedelta(minutes=5)
    assert body["message"].endswith("\n")
    assert token.status_code == 200
    assert token.headers["Cache-Control"] == "no-store"
    assert token.json()["token_type"] == "Bearer"
    assert token.json()["expires_in"] == 600
    assert token.json()["scopes"] == SCOPES
    assert len(base64.urlsafe_b64decode(token.json()["access_token"] + "==")) == 32


def test_startup_owns_config_and_public_handlers_do_not_reload_it(
    machine_app, monkeypatch
):
    private, _public, _store, _secret = machine_app
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("fixture-password"))
    original_from_env = MachineAuthConfig.from_env
    loaded_without_loop = []

    def recording_from_env(_cls):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loaded_without_loop.append(True)
        else:
            loaded_without_loop.append(False)
        return original_from_env()

    monkeypatch.setattr(MachineAuthConfig, "from_env", classmethod(recording_from_env))
    with TestClient(app.app, base_url="http://127.0.0.1") as client:
        assert loaded_without_loop == [True]

        def unexpected_reload(_cls):
            raise AssertionError("request paths must use startup-owned config")

        monkeypatch.setattr(MachineAuthConfig, "from_env", classmethod(unexpected_reload))
        fingerprint = next(iter(app.app.state.machine_auth_config.keys))
        rejected = client.post(
            "/api/cli/auth/token",
            json={"challenge_id": "not-a-uuid", "signature": "bad"},
        )
        challenge = client.post(
            "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
        )
        assert challenge.status_code == 201
        signature = sign(private, challenge.json()["message"])
        token = client.post(
            "/api/cli/auth/token",
            json={
                "challenge_id": challenge.json()["challenge_id"],
                "signature": signature,
            },
        )
        assert token.status_code == 200
        assert token.json()["scopes"] == SCOPES
        created = client.post(
            "/api/admin/timeline",
            headers={"Authorization": f"Bearer {token.json()['access_token']}"},
            json={"body_markdown": "fixture"},
        )
        readiness = client.get("/readyz")

    assert rejected.status_code == 401
    assert created.status_code == 201
    assert readiness.status_code == 200


def test_malformed_exchange_fields_are_generic(machine_app):
    _private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    for body in (
        {"challenge_id": "not-a-uuid", "signature": "bad"},
        {"challenge_id": "00000000-0000-0000-0000-000000000000"},
        {
            "challenge_id": "00000000-0000-0000-0000-000000000000",
            "signature": "bad",
            "extra": True,
        },
    ):
        response = client.post("/api/cli/auth/token", json=body)
        assert response.status_code == 401
        assert response.json() == {"detail": "invalid key proof"}


def test_garbage_exchange_bodies_spend_no_failure_budget(machine_app):
    private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    headers = {"X-Real-IP": "198.51.100.7"}
    challenge = client.post(
        "/api/cli/auth/challenge", headers=headers, json={"key_fingerprint": fingerprint}
    ).json()
    challenge_id = challenge["challenge_id"]
    garbage = (
        {"content": b"not json", "headers": {"Content-Type": "application/json"}},
        {"json": {"challenge_id": "not-a-uuid", "signature": WRONG_SIGNATURE}},
        {"json": {"challenge_id": challenge_id}},
        {"json": {"challenge_id": challenge_id, "signature": ""}},
        {"json": {"challenge_id": challenge_id, "signature": "bad"}},
        {"json": {"challenge_id": challenge_id, "signature": "A" * 12_001}},
    )
    # Above the old global (30), per-IP (5) and per-fingerprint (5) failure limits.
    for index in range(31):
        kwargs = garbage[index % len(garbage)]
        ip = "198.51.100.7" if index % 2 else f"203.0.113.{index}"
        response = client.post(
            "/api/cli/auth/token",
            **{**kwargs, "headers": {**kwargs.get("headers", {}), "X-Real-IP": ip}},
        )
        assert response.status_code == 401, index
        assert response.json() == {"detail": "invalid key proof"}
    with store.engine.connect() as connection:
        assert connection.execute(select(machine_auth_events).where(machine_auth_events.c.event == "exchange_failure")).all() == []
    valid = client.post(
        "/api/cli/auth/token",
        headers=headers,
        json={"challenge_id": challenge_id, "signature": sign(private, challenge["message"])},
    )
    assert valid.status_code == 200


def test_global_exchange_failures_above_old_limit_do_not_block_another_ip(machine_app):
    private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1", headers={"X-Real-IP": "192.0.2.50"})
    for index in range(31):
        response = client.post(
            "/api/cli/auth/token",
            headers={"X-Real-IP": f"203.0.113.{index}"},
            json={"challenge_id": str(uuid.uuid4()), "signature": WRONG_SIGNATURE},
        )
        assert response.status_code == 401
    _challenge, token = challenge_and_token(client, private)
    assert token.status_code == 200


def test_exchange_without_ip_keeps_the_old_global_limit(machine_app):
    private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    for index in range(30):
        response = client.post(
            "/api/cli/auth/token",
            headers={"X-Real-IP": f"203.0.113.{index}"},
            json={"challenge_id": str(uuid.uuid4()), "signature": WRONG_SIGNATURE},
        )
        assert response.status_code == 401
    limited = client.post(
        "/api/cli/auth/token",
        json={"challenge_id": str(uuid.uuid4()), "signature": WRONG_SIGNATURE},
    )
    assert limited.status_code == 429, "an exchange without an IP must keep the global limit of 30"
    client.headers["X-Real-IP"] = "192.0.2.50"
    _challenge, token = challenge_and_token(client, private)
    assert token.status_code == 200


def test_global_exchange_failure_limit_still_blocks(machine_app):
    private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    with store.engine.begin() as connection:
        connection.execute(
            insert(machine_auth_events),
            [{"event": "exchange_failure"}] * machine_auth.EXCHANGE_GLOBAL_FAILURE_LIMIT,
        )
    _challenge, token = challenge_and_token(client, private)
    assert token.status_code == 429


def test_wrong_namespace_and_signature_are_generic(machine_app):
    private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    for namespace in ("wrong", NAMESPACE):
        challenge = client.post(
            "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
        ).json()
        signature = sign(
            private,
            challenge["message"] + ("changed" if namespace == NAMESPACE else ""),
            namespace,
        )
        response = client.post(
            "/api/cli/auth/token",
            json={"challenge_id": challenge["challenge_id"], "signature": signature},
        )
        assert response.status_code == 401
        assert response.json() == {"detail": "invalid key proof"}


def test_challenge_is_one_use_concurrently_and_survives_restart(machine_app, database_url):
    private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    challenge = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
    ).json()
    signature = sign(private, challenge["message"])
    restarted = MachineAuthStore(database_url)
    try:

        def exchange(_):
            try:
                return restarted.exchange(
                    __import__("uuid").UUID(challenge["challenge_id"]),
                    signature,
                    "198.51.100.7",
                    MachineAuthConfig.from_env(),
                ).access_token
            except InvalidProof:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(exchange, range(2)))
        assert sum(value is not None for value in results) == 1
        with store.engine.connect() as connection:
            assert len(connection.execute(select(machine_auth_tokens)).all()) == 1
    finally:
        restarted.close()


def test_challenge_publish_failure_rolls_back_rate_event(machine_app):
    _private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")

    def fail_insert(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("INSERT INTO MACHINE_AUTH_CHALLENGES"):
            raise RuntimeError("forced challenge publish failure")

    event.listen(store.engine, "before_cursor_execute", fail_insert)
    try:
        response = client.post(
            "/api/cli/auth/challenge",
            json={"key_fingerprint": next(iter(MachineAuthConfig.from_env().keys))},
        )
        assert response.status_code == 503
    finally:
        event.remove(store.engine, "before_cursor_execute", fail_insert)
    with store.engine.connect() as connection:
        assert (
            connection.scalar(select(func.count()).select_from(machine_auth_events))
            == 0
        )
        assert (
            connection.scalar(select(func.count()).select_from(machine_auth_challenges))
            == 0
        )


def test_token_publish_failure_does_not_consume_challenge(machine_app):
    private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    challenge = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
    ).json()
    signature = sign(private, challenge["message"])

    def fail_insert(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("INSERT INTO MACHINE_AUTH_TOKENS"):
            raise RuntimeError("forced token publish failure")

    event.listen(store.engine, "before_cursor_execute", fail_insert)
    try:
        response = client.post(
            "/api/cli/auth/token",
            json={"challenge_id": challenge["challenge_id"], "signature": signature},
        )
        assert response.status_code == 503
    finally:
        event.remove(store.engine, "before_cursor_execute", fail_insert)
    retry = client.post(
        "/api/cli/auth/token",
        json={"challenge_id": challenge["challenge_id"], "signature": signature},
    )
    assert retry.status_code == 200


def test_expired_challenge_and_token_digest_only(machine_app):
    private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    challenge = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
    ).json()
    with store.engine.begin() as connection:
        connection.execute(
            update(machine_auth_challenges).values(
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
            )
        )
    response = client.post(
        "/api/cli/auth/token",
        json={
            "challenge_id": challenge["challenge_id"],
            "signature": sign(private, challenge["message"]),
        },
    )
    assert response.status_code == 401

    _challenge, token_response = challenge_and_token(client, private)
    token = token_response.json()["access_token"]
    with store.engine.connect() as connection:
        row = connection.execute(select(machine_auth_tokens)).mappings().one()
    assert token.encode() not in b"".join(
        value for value in row.values() if isinstance(value, bytes)
    )
    assert len(row["token_digest"]) == 32
    with store.engine.begin() as connection:
        connection.execute(
            update(machine_auth_tokens).values(
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
            )
        )
    assert store.authenticate(token, MachineAuthConfig.from_env()) is None


def test_rotation_and_scope_removal_revoke_existing_token(machine_app, monkeypatch):
    private, public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, response = challenge_and_token(client, private)
    token = response.json()["access_token"]
    assert store.authenticate(token, MachineAuthConfig.from_env()) is not None
    monkeypatch.setenv("ADMIN_SSH_KEYS", "[]")
    assert store.authenticate(token, MachineAuthConfig.from_env()) is None
    monkeypatch.setenv(
        "ADMIN_SSH_KEYS",
        json.dumps([{"name": "fixture-key", "public_key": public, "scopes": []}]),
    )
    assert store.authenticate(token, MachineAuthConfig.from_env()) is None


def test_challenge_rejects_unencodable_fingerprint_as_invalid_request(machine_app):
    client = TestClient(app.app, base_url="http://127.0.0.1")
    response = client.post(
        "/api/cli/auth/challenge",
        headers={"Content-Type": "application/json"},
        content=b'{"key_fingerprint":"bad\\ud800"}',
    )
    assert (response.status_code, response.json()) == (422, {"detail": "invalid request"})


def test_bearer_create_and_authorization_precedence(machine_app, monkeypatch):
    private, _public, _store, _secret = machine_app
    password = "fixture-password"
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password(password))
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, response = challenge_and_token(client, private)
    token = response.json()["access_token"]
    created = client.post(
        "/api/admin/timeline",
        headers={"Authorization": f"Bearer {token}"},
        json={"body_markdown": "fixture"},
    )
    assert created.status_code == 201
    entry_id = created.json()["id"]
    for method, path, body in (
        ("get", f"/api/admin/timeline/{entry_id}", None),
        ("get", "/api/admin/overview", None),
        ("patch", f"/api/admin/timeline/{entry_id}", {"body_markdown": "changed"}),
        ("delete", f"/api/admin/timeline/{entry_id}", None),
    ):
        assert (
            client.request(
                method, path, headers={"Authorization": f"Bearer {token}"}, json=body
            ).status_code
            == 401
        )
    login = client.post(
        "/api/admin/login",
        headers={"Origin": "http://127.0.0.1", "X-Real-IP": "198.51.100.7"},
        json={"password": password},
    )
    assert login.status_code == 204
    assert (
        client.post(
            "/api/admin/timeline",
            headers={"Authorization": "invalid", "Origin": "http://127.0.0.1"},
            json={"body_markdown": "fixture"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/admin/timeline",
            headers={"Authorization": "Bearer invalid", "Origin": "http://127.0.0.1"},
            json={"body_markdown": "fixture"},
        ).status_code
        == 401
    )


def test_current_scope_is_rechecked_for_every_bearer_request(machine_app):
    private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, response = challenge_and_token(client, private)
    token = response.json()["access_token"]
    with store.engine.begin() as connection:
        connection.execute(update(machine_auth_tokens).values(scopes=[]))
    denied = client.post(
        "/api/admin/timeline",
        headers={"Authorization": f"Bearer {token}"},
        json={"body_markdown": "fixture"},
    )
    assert denied.status_code == 403
    assert denied.json() == {"detail": "insufficient scope"}


def test_bearer_is_not_accepted_from_query_form_or_cookie(machine_app):
    private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, response = challenge_and_token(client, private)
    token = response.json()["access_token"]
    for client_kwargs in ({}, {"cookies": {"access_token": token}}):
        request_client = TestClient(
            app.app, base_url="http://127.0.0.1", **client_kwargs
        )
        assert (
            request_client.post(
                f"/api/admin/timeline?access_token={token}",
                json={"body_markdown": "fixture"},
            ).status_code
            == 401
        )
        assert request_client.post(
            "/api/admin/timeline",
            data={"access_token": token, "body_markdown": "fixture"},
        ).status_code in (401, 422)


def test_create_rate_is_persistent_per_fingerprint(machine_app):
    private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, response = challenge_and_token(client, private)
    token = response.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    for index in range(30):
        assert (
            client.post(
                "/api/admin/timeline",
                headers=headers,
                json={"body_markdown": f"fixture-{index}"},
            ).status_code
            == 201
        )
    limited = client.post(
        "/api/admin/timeline", headers=headers, json={"body_markdown": "fixture-last"}
    )
    assert limited.status_code == 429
    assert limited.headers["Retry-After"].isdigit()


def test_challenge_and_exchange_rates_persist(machine_app):
    _private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    headers = {"X-Forwarded-For": "spoofed, 192.0.2.9", "X-Real-IP": "198.51.100.7"}
    challenges = [
        client.post(
            "/api/cli/auth/challenge",
            headers=headers,
            json={"key_fingerprint": fingerprint},
        )
        for _ in range(30)
    ]
    assert all(response.status_code == 201 for response in challenges)
    limited = client.post(
        "/api/cli/auth/challenge",
        headers=headers,
        json={"key_fingerprint": fingerprint},
    )
    assert limited.status_code == 429
    first = challenges[0].json()
    for _ in range(5):
        assert (
            client.post(
                "/api/cli/auth/token",
                headers=headers,
                json={"challenge_id": first["challenge_id"], "signature": WRONG_SIGNATURE},
            ).status_code
            == 401
        )
    assert (
        client.post(
            "/api/cli/auth/token",
            headers=headers,
            json={"challenge_id": first["challenge_id"], "signature": WRONG_SIGNATURE},
        ).status_code
        == 429
    )


def _challenge(client, fingerprint, ip):
    return client.post(
        "/api/cli/auth/challenge",
        headers={"X-Real-IP": ip},
        json={"key_fingerprint": fingerprint},
    )


def test_unknown_fingerprint_flood_does_not_block_admin_challenges(machine_app):
    _private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    known = next(iter(MachineAuthConfig.from_env().keys))
    unknown = "SHA256:" + "a" * 43
    for host in range(machine_auth.CHALLENGE_GLOBAL_LIMIT // machine_auth.CHALLENGE_IP_LIMIT):
        for _ in range(machine_auth.CHALLENGE_IP_LIMIT):
            assert _challenge(client, unknown, f"203.0.113.{host}").status_code == 201
    limited = _challenge(client, unknown, "192.0.2.60")
    assert limited.status_code == 429
    assert limited.headers["Retry-After"].isdigit()
    assert _challenge(client, known, "192.0.2.61").status_code == 201
    assert _challenge(client, unknown, "192.0.2.62").status_code == 429


def test_admin_challenges_keep_the_per_ip_limit_shared_with_other_traffic(machine_app):
    _private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    known = next(iter(MachineAuthConfig.from_env().keys))
    unknown = "SHA256:" + "a" * 43
    for _ in range(machine_auth.CHALLENGE_IP_LIMIT):
        assert _challenge(client, unknown, "198.51.100.8").status_code == 201
    assert _challenge(client, known, "198.51.100.8").status_code == 429
    assert _challenge(client, known, "198.51.100.9").status_code == 201


def test_admin_challenge_bucket_is_limited_and_separate(machine_app):
    _private, _public, store, secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    known = next(iter(MachineAuthConfig.from_env().keys))
    unknown = "SHA256:" + "a" * 43
    fingerprint_key = rate_limit_key(secret, "fingerprint", known)
    with store.engine.begin() as connection:
        connection.execute(
            insert(machine_auth_events),
            [
                {
                    "event": "challenge",
                    "ip_key": index.to_bytes(32, "big"),
                    "fingerprint_key": fingerprint_key,
                }
                for index in range(machine_auth.CHALLENGE_ADMIN_KEY_LIMIT - 1)
            ],
        )
    assert _challenge(client, known, "192.0.2.70").status_code == 201
    limited = _challenge(client, known, "192.0.2.71")
    assert limited.status_code == 429
    assert limited.headers["Retry-After"].isdigit()
    # Admin challenges never count against the bucket other traffic shares.
    assert _challenge(client, unknown, "192.0.2.72").status_code == 201
    with store.engine.connect() as connection:
        tagged = connection.execute(
            select(machine_auth_events.c.fingerprint_key).where(
                machine_auth_events.c.event == "challenge"
            )
        ).scalars().all()
    assert tagged.count(None) == 1
    assert tagged.count(fingerprint_key) == machine_auth.CHALLENGE_ADMIN_KEY_LIMIT


def test_admin_challenge_events_are_cleaned_up(machine_app):
    _private, _public, store, secret = machine_app
    config = MachineAuthConfig.from_env()
    known = next(iter(config.keys))
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    with store.engine.begin() as connection:
        connection.execute(
            insert(machine_auth_events),
            [
                {
                    "event": "challenge",
                    "ip_key": None,
                    "fingerprint_key": rate_limit_key(secret, "fingerprint", known),
                    "occurred_at": old,
                },
                {"event": "challenge", "ip_key": None, "fingerprint_key": None, "occurred_at": old},
            ],
        )
    store.issue_challenge(known, None, config)
    with store.engine.connect() as connection:
        remaining = connection.scalar(
            select(func.count())
            .select_from(machine_auth_events)
            .where(machine_auth_events.c.occurred_at < datetime.now(timezone.utc) - timedelta(hours=1))
        )
    assert remaining == 0


def test_successful_exchange_clears_ip_and_fingerprint_failures(machine_app):
    private, _public, store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    headers = {"X-Real-IP": "198.51.100.7"}
    challenge = client.post(
        "/api/cli/auth/challenge",
        headers=headers,
        json={"key_fingerprint": fingerprint},
    ).json()
    for _ in range(4):
        assert (
            client.post(
                "/api/cli/auth/token",
                headers=headers,
                json={"challenge_id": challenge["challenge_id"], "signature": WRONG_SIGNATURE},
            ).status_code
            == 401
        )
    valid = sign(private, challenge["message"])
    assert (
        client.post(
            "/api/cli/auth/token",
            headers=headers,
            json={"challenge_id": challenge["challenge_id"], "signature": valid},
        ).status_code
        == 200
    )
    with store.engine.connect() as connection:
        failures = connection.execute(
            select(machine_auth_events).where(
                machine_auth_events.c.event == "exchange_failure"
            )
        ).all()
    assert failures == []


# Failures for one key from many other IPs; above the old per-fingerprint limit of 5.
OTHER_IP_FAILURES = 100


def _fill_other_ip_failures(store, secret, fingerprint_key, count):
    """Insert failures for one key, one per IP (each IP under its own limits)."""
    with store.engine.begin() as connection:
        connection.execute(
            insert(machine_auth_events),
            [
                {
                    "event": "exchange_failure",
                    "ip_key": rate_limit_key(secret, "ip", f"10.0.{index // 250}.{index % 250}"),
                    "fingerprint_key": fingerprint_key,
                }
                for index in range(count)
            ],
        )


def _exchange_failure_count(store, fingerprint_key):
    with store.engine.connect() as connection:
        return connection.scalar(
            select(func.count())
            .select_from(machine_auth_events)
            .where(
                machine_auth_events.c.event == "exchange_failure",
                machine_auth_events.c.fingerprint_key == fingerprint_key,
            )
        )


@pytest.mark.parametrize("other_ips_failed", [False, True])
def test_concurrent_exchanges_cannot_exceed_the_fingerprint_verify_limit(
    machine_app, monkeypatch, other_ips_failed
):
    _private, _public, store, secret = machine_app
    config = MachineAuthConfig.from_env()
    fingerprint = next(iter(config.keys))
    fingerprint_key = rate_limit_key(secret, "fingerprint", fingerprint)
    prefilled = OTHER_IP_FAILURES if other_ips_failed else 0
    if prefilled:
        # Many failures from other IPs do not change one IP's own limits.
        _fill_other_ip_failures(store, secret, fingerprint_key, prefilled)
    challenge = store.issue_challenge(fingerprint, "198.51.100.1", config)
    condition = threading.Condition()
    release = threading.Event()
    verifies = []

    def blocking_verify(*_args, **_kwargs):
        # The attempt must already count as a failure while it is being verified.
        seen = _exchange_failure_count(store, fingerprint_key)
        with condition:
            verifies.append(seen)
            condition.notify_all()
        release.wait(10)
        return False

    monkeypatch.setattr(machine_auth, "_verify_signature", blocking_verify)
    attempts = 10
    results = [None] * attempts
    finished = []

    def exchange(index):
        try:
            store.exchange(
                challenge.challenge_id,
                WRONG_SIGNATURE,
                "203.0.113.1",
                config,
            )
            results[index] = "token"
        except InvalidProof:
            results[index] = "invalid"
        except Throttled:
            results[index] = "throttled"
        with condition:
            finished.append(index)
            condition.notify_all()

    threads = [
        threading.Thread(target=exchange, args=(index,)) for index in range(attempts)
    ]
    for thread in threads:
        thread.start()
    try:
        with condition:
            # Every attempt is either blocked in verification or already done.
            # Before the fix, all of them reached verification here.
            assert condition.wait_for(
                lambda: len(verifies) + len(finished) == attempts, timeout=20
            )
            in_flight = len(verifies)
    finally:
        release.set()
        for thread in threads:
            thread.join(20)
    assert in_flight == 5
    assert len(verifies) == 5
    assert all(seen >= prefilled + 1 for seen in verifies)
    assert sorted(results) == ["invalid"] * 5 + ["throttled"] * 5
    assert _exchange_failure_count(store, fingerprint_key) == prefilled + 5


def test_successful_exchange_removes_its_pending_failure(machine_app, monkeypatch):
    private, _public, store, secret = machine_app
    config = MachineAuthConfig.from_env()
    fingerprint = next(iter(config.keys))
    fingerprint_key = rate_limit_key(secret, "fingerprint", fingerprint)
    challenge = store.issue_challenge(fingerprint, "198.51.100.1", config)
    signature = sign(private, challenge.message)
    real_verify = machine_auth._verify_signature
    seen = []

    def checking_verify(*args, **kwargs):
        seen.append(_exchange_failure_count(store, fingerprint_key))
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(machine_auth, "_verify_signature", checking_verify)
    token = store.exchange(challenge.challenge_id, signature, "198.51.100.1", config)
    assert token.access_token
    assert seen == [1]
    with store.engine.connect() as connection:
        failures = connection.execute(
            select(machine_auth_events).where(
                machine_auth_events.c.event == "exchange_failure"
            )
        ).all()
    assert failures == []


def test_unknown_challenge_still_counts_as_a_failure(machine_app):
    _private, _public, store, secret = machine_app
    config = MachineAuthConfig.from_env()
    ip_key = rate_limit_key(secret, "ip", "198.51.100.1")
    for _ in range(5):
        with pytest.raises(InvalidProof):
            store.exchange(uuid.uuid4(), WRONG_SIGNATURE, "198.51.100.1", config)
    with pytest.raises(Throttled):
        store.exchange(uuid.uuid4(), WRONG_SIGNATURE, "198.51.100.1", config)
    with store.engine.connect() as connection:
        count = connection.scalar(
            select(func.count())
            .select_from(machine_auth_events)
            .where(
                machine_auth_events.c.event == "exchange_failure",
                machine_auth_events.c.ip_key == ip_key,
            )
        )
    assert count == 5


def _cli_token(client, challenge_id, signature, ip):
    return client.post(
        "/api/cli/auth/token",
        headers={"X-Real-IP": ip},
        json={"challenge_id": challenge_id, "signature": signature},
    )


def test_failures_from_another_ip_do_not_lock_the_key_out(machine_app):
    private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    attacker, owner = "203.0.113.1", "198.51.100.2"
    attack = client.post(
        "/api/cli/auth/challenge",
        headers={"X-Real-IP": attacker},
        json={"key_fingerprint": fingerprint},
    ).json()
    for _ in range(5):
        assert _cli_token(client, attack["challenge_id"], WRONG_SIGNATURE, attacker).status_code == 401
    assert _cli_token(client, attack["challenge_id"], WRONG_SIGNATURE, attacker).status_code == 429
    challenge = client.post(
        "/api/cli/auth/challenge",
        headers={"X-Real-IP": owner},
        json={"key_fingerprint": fingerprint},
    ).json()
    signature = sign(private, challenge["message"])
    assert _cli_token(client, challenge["challenge_id"], signature, owner).status_code == 200


def test_attacker_ip_stays_limited_for_the_fingerprint_with_a_valid_proof(machine_app):
    private, _public, store, secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    attacker = "203.0.113.1"
    challenge = client.post(
        "/api/cli/auth/challenge",
        headers={"X-Real-IP": attacker},
        json={"key_fingerprint": fingerprint},
    ).json()
    for _ in range(5):
        assert _cli_token(client, challenge["challenge_id"], WRONG_SIGNATURE, attacker).status_code == 401
    # Even a valid proof from the limited IP is refused before verification.
    signature = sign(private, challenge["message"])
    limited = _cli_token(client, challenge["challenge_id"], signature, attacker)
    assert limited.status_code == 429
    assert limited.headers["Retry-After"].isdigit()


def test_other_ips_failures_do_not_block_an_ip_under_its_own_limits(
    machine_app, monkeypatch
):
    private, _public, store, secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    fingerprint_key = rate_limit_key(secret, "fingerprint", fingerprint)
    limit = OTHER_IP_FAILURES
    owner, attacker = "198.51.100.2", "203.0.113.1"
    challenge = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
    ).json()
    # The owner mistypes once, then other IPs fail for the key: 5 from one
    # attacker IP and the rest spread over many.
    assert _cli_token(client, challenge["challenge_id"], WRONG_SIGNATURE, owner).status_code == 401
    for _ in range(5):
        assert _cli_token(client, challenge["challenge_id"], WRONG_SIGNATURE, attacker).status_code == 401
    _fill_other_ip_failures(store, secret, fingerprint_key, limit - 6)
    assert _exchange_failure_count(store, fingerprint_key) == limit
    real_verify = machine_auth._verify_signature
    verifies = []

    def counting_verify(*args, **kwargs):
        verifies.append(1)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(machine_auth, "_verify_signature", counting_verify)
    signature = sign(private, challenge["message"])
    # The (IP, fingerprint) pair at its limit stays held, even with a valid proof.
    held = _cli_token(client, challenge["challenge_id"], signature, attacker)
    assert held.status_code == 429
    assert held.headers["Retry-After"].isdigit()
    # A fresh IP is verified; a bad proof counts toward its own limits as usual.
    assert _cli_token(client, challenge["challenge_id"], WRONG_SIGNATURE, "198.51.100.3").status_code == 401
    assert verifies == [1]
    # The owner, under its own limits, gets a token despite the other failures.
    assert _cli_token(client, challenge["challenge_id"], signature, owner).status_code == 200
    assert verifies == [1, 1]


def test_success_clears_only_its_own_ip_and_fingerprint_failures(machine_app):
    private, _public, store, secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    fingerprint_key = rate_limit_key(secret, "fingerprint", fingerprint)
    attacker, owner = "203.0.113.1", "198.51.100.2"
    other_key = rate_limit_key(secret, "fingerprint", "SHA256:other")
    with store.engine.begin() as connection:
        connection.execute(
            insert(machine_auth_events),
            [
                {
                    "event": "exchange_failure",
                    "ip_key": rate_limit_key(secret, "ip", attacker),
                    "fingerprint_key": fingerprint_key,
                }
            ]
            * 5
            + [
                {
                    "event": "exchange_failure",
                    "ip_key": rate_limit_key(secret, "ip", owner),
                    "fingerprint_key": other_key,
                }
            ],
        )
    challenge = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
    ).json()
    assert _cli_token(client, challenge["challenge_id"], WRONG_SIGNATURE, owner).status_code == 401
    signature = sign(private, challenge["message"])
    assert _cli_token(client, challenge["challenge_id"], signature, owner).status_code == 200
    with store.engine.connect() as connection:
        remaining = connection.execute(
            select(machine_auth_events.c.ip_key, machine_auth_events.c.fingerprint_key).where(
                machine_auth_events.c.event == "exchange_failure"
            )
        ).all()
    # The owner's own failure for this key is gone; the attacker's and the owner's
    # failure for another key remain.
    assert sorted(remaining) == sorted(
        [(rate_limit_key(secret, "ip", attacker), fingerprint_key)] * 5
        + [(rate_limit_key(secret, "ip", owner), other_key)]
    )
    retry = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": fingerprint}
    ).json()
    assert _cli_token(client, retry["challenge_id"], WRONG_SIGNATURE, attacker).status_code == 429


def test_exchange_limits_have_no_per_fingerprint_cap():
    ip_key, fingerprint_key = b"i" * 32, b"f" * 32
    with_ip = machine_auth._exchange_limits(ip_key, fingerprint_key)
    without_ip = machine_auth._exchange_limits(None, fingerprint_key)
    # Global, per IP, per (IP, fingerprint); nothing per fingerprint alone.
    assert [limit for _clause, limit in with_ip] == [machine_auth.EXCHANGE_GLOBAL_FAILURE_LIMIT, 5, 5]
    # Without an IP: the no-IP global and the shared no-IP pair bucket.
    assert [limit for _clause, limit in without_ip] == [machine_auth.NO_IP_EXCHANGE_GLOBAL_FAILURE_LIMIT, 5]


def test_requests_without_ip_share_one_pair_bucket(machine_app):
    private, _public, store, _secret = machine_app
    fingerprint = next(iter(MachineAuthConfig.from_env().keys))
    config = MachineAuthConfig.from_env()
    challenge = store.issue_challenge(fingerprint, None, config)
    for _ in range(5):
        with pytest.raises(InvalidProof):
            store.exchange(challenge.challenge_id, WRONG_SIGNATURE, None, config)
    with pytest.raises(Throttled):
        store.exchange(
            challenge.challenge_id, sign(private, challenge.message), None, config
        )
    token = store.exchange(
        challenge.challenge_id, sign(private, challenge.message), "198.51.100.5", config
    )
    assert token.access_token


def test_client_identity_real_ip_hmac_and_no_raw_ip(machine_app):
    _private, _public, store, secret = machine_app
    cases = [
        ([], None),
        ([(b"x-real-ip", b"198.51.100.7")], "198.51.100.7"),
        ([(b"x-forwarded-for", b"attacker, 192.0.2.9"), (b"x-real-ip", b"198.51.100.7")], "198.51.100.7"),
        ([(b"x-forwarded-for", b"198.51.100.7")], None),
        ([(b"x-real-ip", b"198.51.100.7"), (b"x-real-ip", b"2001:0db8::1")], None),
        ([(b"x-real-ip", b"198.51.100.7,")], None),
        ([(b"x-real-ip", b"unknown")], None),
        ([(b"x-real-ip", b"198.51.100.7:443")], None),
        ([(b"x-real-ip", b"[2001:db8::1]")], None),
        ([(b"x-real-ip", b"2001:0db8::1")], "2001:db8::1"),
    ]
    for headers, expected in cases:
        assert railway_client_ip(headers) == expected
    config = MachineAuthConfig.from_env()
    store.issue_challenge(next(iter(config.keys)), "198.51.100.7", config)
    with store.engine.connect() as connection:
        row = connection.execute(select(machine_auth_events)).mappings().one()
    assert row["ip_key"] == rate_limit_key(secret, "ip", "198.51.100.7")
    assert b"198.51.100.7" not in row["ip_key"]


def test_invalid_machine_config_only_breaks_machine_and_readiness(
    machine_app, monkeypatch
):
    monkeypatch.delenv("RATE_LIMIT_KEY")
    app.app.state.machine_auth_config = MachineAuthConfig.from_env()
    client = TestClient(app.app, base_url="http://127.0.0.1")
    challenge = client.post(
        "/api/cli/auth/challenge", json={"key_fingerprint": "SHA256:" + "a" * 43}
    )
    assert challenge.status_code == 503
    assert challenge.json() == {"detail": "machine authentication unavailable"}
    assert client.get("/api/timeline").status_code == 200
    readiness = client.get("/readyz")
    assert readiness.status_code == 503
    assert readiness.json() == {
        "status": "not_ready",
        "reason": "invalid authentication configuration",
    }


def test_request_caps_and_errors_do_not_echo_sensitive_inputs(machine_app, caplog):
    private, _public, _store, _secret = machine_app
    client = TestClient(app.app, base_url="http://127.0.0.1")
    marker = "sensitive-marker"
    too_large = client.post(
        "/api/cli/auth/challenge",
        content=json.dumps({"key_fingerprint": marker * 2000}),
        headers={"Content-Type": "application/json"},
    )
    assert too_large.status_code == 413
    assert marker not in too_large.text
    assert (
        client.post(
            "/api/cli/auth/challenge",
            content="x",
            headers={"Content-Type": "text/plain"},
        ).status_code
        == 415
    )
    challenge = client.post(
        "/api/cli/auth/challenge",
        json={"key_fingerprint": next(iter(MachineAuthConfig.from_env().keys))},
    ).json()
    signature = sign(private, challenge["message"])
    response = client.post(
        "/api/cli/auth/token",
        json={
            "challenge_id": challenge["challenge_id"],
            "signature": signature + marker,
        },
    )
    assert response.status_code == 401
    output = response.text + "\n".join(record.getMessage() for record in caplog.records)
    for value in (marker, challenge["message"], signature):
        assert value not in output


def test_cleanup_work_is_bounded(machine_app):
    _private, _public, store, _secret = machine_app
    config = MachineAuthConfig.from_env()
    now = datetime.now(timezone.utc)
    rows = [
        {
            "challenge_id": __import__("uuid").uuid4(),
            "key_fingerprint": next(iter(config.keys)),
            "nonce": bytes([index % 256]) * 32,
            "audience": config.audience,
            "expires_at": now - timedelta(minutes=1),
        }
        for index in range(101)
    ]
    with store.engine.begin() as connection:
        connection.execute(insert(machine_auth_challenges), rows)
    store.issue_challenge(next(iter(config.keys)), None, config)
    with store.engine.connect() as connection:
        expired = connection.scalar(
            select(func.count())
            .select_from(machine_auth_challenges)
            .where(machine_auth_challenges.c.expires_at < now)
        )
    assert expired == 1


def test_runtime_disables_framework_proxy_header_rewriting():
    dockerfile = (
        __import__("pathlib").Path(__file__).parent.parent / "Dockerfile"
    ).read_text()
    assert "--no-proxy-headers" in dockerfile
    assert "--forwarded-allow-ips" not in dockerfile
    assert "TRUSTED_PROXY_IPS" not in dockerfile


def test_machine_schema_indexes_and_query_plans(machine_app):
    _private, _public, store, _secret = machine_app
    inspector = inspect(store.engine)
    indexes = {
        table: {item["name"] for item in inspector.get_indexes(table)}
        for table in (
            "machine_auth_challenges",
            "machine_auth_tokens",
            "machine_auth_events",
        )
    }
    assert "ix_machine_auth_challenges_expires_at" in indexes["machine_auth_challenges"]
    assert {
        "ix_machine_auth_tokens_expires_at",
        "ix_machine_auth_tokens_key_fingerprint",
    } <= indexes["machine_auth_tokens"]
    assert len(indexes["machine_auth_events"]) == 3
    with store.engine.begin() as connection:
        connection.execute(
            insert(machine_auth_events),
            [
                {
                    "event": "timeline_create",
                    "fingerprint_key": index.to_bytes(32, "big"),
                    "ip_key": None,
                }
                for index in range(501)
            ]
            + [
                {
                    "event": "challenge",
                    "ip_key": index.to_bytes(32, "big"),
                    "fingerprint_key": None,
                }
                for index in range(501)
            ],
        )
        connection.execute(text("ANALYZE machine_auth_events"))
        connection.execute(text("SET LOCAL enable_seqscan = off"))
        ip_plan = "\n".join(
            row[0]
            for row in connection.execute(
                text(
                    "EXPLAIN SELECT * FROM machine_auth_events "
                    "WHERE ip_key = decode(repeat('00', 32), 'hex') "
                    "AND event = 'challenge' "
                    "AND occurred_at > now() - INTERVAL '15 minutes' "
                    "ORDER BY ip_key, event, occurred_at"
                )
            )
        )
        fingerprint_plan = "\n".join(
            row[0]
            for row in connection.execute(
                text(
                    "EXPLAIN SELECT * FROM machine_auth_events "
                    "WHERE fingerprint_key = decode(repeat('00', 32), 'hex') "
                    "AND event = 'timeline_create' "
                    "AND occurred_at > now() - INTERVAL '1 hour' "
                    "ORDER BY fingerprint_key, event, occurred_at"
                )
            )
        )
        token_plan = "\n".join(
            row[0]
            for row in connection.execute(
                text(
                    "EXPLAIN SELECT * FROM machine_auth_tokens "
                    "WHERE token_digest = decode(repeat('00', 32), 'hex')"
                )
            )
        )
    assert "ix_machine_auth_events_ip_event_occurred_at" in ip_plan
    assert "ix_machine_auth_events_key_event_occurred_at" in fingerprint_plan
    assert "machine_auth_tokens_pkey" in token_plan

import asyncio
import concurrent.futures
import hashlib
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select

from client_identity import rate_limit_key
import app
import agent_commons
import machine_auth
from agent_commons import (
    ACTION_LIMITS,
    AGENT_NAMESPACE,
    AGENT_SCOPES,
    HANDLE_PATTERN,
    RESERVED_HANDLES,
    WritesPaused,
    AgentCommonsStore,
    agent_challenges,
    agent_keys,
    agent_registration_challenges,
    agent_settings,
    agent_tokens,
    agents,
    public_agent,
)
from machine_auth import AuthorizedKey, MachineAuthStore, Throttled, machine_auth_events, parse_agent_ed25519_public_key, parse_ed25519_public_key


def test_public_agent_owns_fingerprint_suffix_display():
    assert public_agent("agent_one", "SHA256:0123456789abcdef") == {"handle": "agent_one", "fingerprint_suffix": "89abcdef"}


def test_handle_rule_is_normalized_in_one_place():
    assert AgentCommonsStore.normalize_handle("  Agent_01 ") == "agent_01"
    assert HANDLE_PATTERN.fullmatch("a-b_c2")
    for value in ("ab", "-agent", "agent!", "éagent", "Key", "a" * 33, *RESERVED_HANDLES):
        with pytest.raises(ValueError):
            AgentCommonsStore.normalize_handle(value)


def test_agent_key_parser_accepts_one_pub_comment_and_canonicalizes():
    valid = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
    canonical, fingerprint = parse_agent_ed25519_public_key(valid + " henry@host")
    assert canonical == valid
    assert fingerprint.startswith("SHA256:")
    for value in (valid + "  comment", valid + " comment extra", valid + "\tcomment", valid + "\ncomment"):
        with pytest.raises(ValueError):
            parse_agent_ed25519_public_key(value)


def test_strict_key_parser_rejects_comments_controls_and_wrong_algorithms():
    valid = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    for value in (valid + " comment", valid.replace("ssh-ed25519", "ssh-rsa"), valid + "\nattacker"):
        with pytest.raises(ValueError):
            parse_ed25519_public_key(value)


def test_allowed_signers_rejects_key_control_injection(monkeypatch, tmp_path):
    public = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    with pytest.raises(ValueError):
        AuthorizedKey("agent", public + "\\nattacker", "SHA256:x", AGENT_SCOPES)


def test_agent_namespace_and_fixed_scopes():
    assert AGENT_NAMESPACE == "neenerweener-agent-v1"
    assert AGENT_SCOPES == frozenset({"canvas:write", "forum:write"})


@pytest.fixture
def agent_app(monkeypatch, tmp_path, database_url):
    private = tmp_path / "agent"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)], check=True)
    public = " ".join(private.with_suffix(".pub").read_text().split()[:2])
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)
    monkeypatch.delenv("AGENT_COMMONS_WRITES_ENABLED", raising=False)
    store = AgentCommonsStore(database_url)
    with store.engine.begin() as connection:
        for table in (agent_tokens, agent_challenges, agent_registration_challenges, agent_keys, agents, agent_settings, machine_auth_events):
            connection.execute(delete(table))
        connection.execute(agent_settings.insert().values(id="global", writes_enabled=True))
    monkeypatch.setattr(app, "agent_commons_store", store)
    yield TestClient(app.app), store, private, public
    store.close()


# Well-formed armor that never verifies, so it counts as a failed proof.
WRONG_SIGNATURE = "-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n"


def sign(private, message, namespace=AGENT_NAMESPACE):
    return subprocess.run(["ssh-keygen", "-Y", "sign", "-n", namespace, "-f", str(private)], input=message, text=True, capture_output=True, check=True).stdout


def register(client, private, public, handle="agent_one"):
    challenge = client.post("/api/agents/auth/register/challenge", json={"handle": handle, "public_key": public})
    assert challenge.status_code == 201
    proof = client.post("/api/agents/auth/register", json={"challenge_id": challenge.json()["challenge_id"], "signature": sign(private, challenge.json()["message"])})
    assert proof.status_code == 201
    return proof.json()


def authenticate(client, store, private, fingerprint):
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": fingerprint})
    assert challenge.status_code == 201
    token = client.post("/api/agents/auth/token", json={"challenge_id": challenge.json()["challenge_id"], "signature": sign(private, challenge.json()["message"])})
    assert token.status_code == 200
    return token.json()["access_token"]


def test_http_registration_challenge_token_and_policy_end_to_end(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public)
    token = authenticate(client, store, private, identity["fingerprint"])
    me = client.get("/api/agents/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["fingerprint_suffix"] == identity["fingerprint"].removeprefix("SHA256:")[-8:]
    assert asyncio.run(store.authorize_mutation(token, "canvas:pixel", "10.0.0.1")).handle == "agent_one"
    with store.engine.connect() as connection:
        digest = connection.execute(select(agent_tokens.c.token_digest)).scalar_one()
    assert digest == hashlib.sha256(token.encode()).digest()
    assert token not in digest.hex()
    for path in ("/api/agents/auth/register/challenge", "/api/agents/auth/challenge", "/api/agents/auth/token"):
        assert client.post(path, json={}).headers["cache-control"] == "no-store"


def test_registration_and_token_hold_one_connection_at_a_time(agent_app):
    # The stores share one bounded pool; a path that checks out a second connection while holding one
    # (e.g. while it holds the auth advisory lock) can starve the whole pool.
    from sqlalchemy import event

    client, store, private, public = agent_app
    held = []; peak = [0]

    def checkout(*_args):
        held.append(1); peak[0] = max(peak[0], len(held))

    def checkin(*_args):
        held.pop()

    event.listen(store.engine, "checkout", checkout); event.listen(store.engine, "checkin", checkin)
    try:
        identity = register(client, private, public)
        authenticate(client, store, private, identity["fingerprint"])
    finally:
        event.remove(store.engine, "checkout", checkout); event.remove(store.engine, "checkin", checkin)
    assert peak[0] == 1


def test_token_with_stale_scope_is_rejected(agent_app):
    client, store, _private, _public = agent_app
    identity = register(client, _private, _public, "stale_scope_agent")
    raw = "stale-scope-token"
    issued = datetime.now(timezone.utc)
    with store.engine.begin() as connection:
        connection.execute(
            agent_tokens.insert().values(
                token_digest=agent_commons.auth_digest(raw),
                agent_id=uuid.UUID(identity["agent_id"]),
                fingerprint=identity["fingerprint"],
                scopes=sorted((*AGENT_SCOPES, "puzzle:submit")),
                issued_at=issued,
                expires_at=issued + timedelta(minutes=5),
            )
        )
    response = client.get("/api/agents/me", headers={"Authorization": f"Bearer {raw}"})
    assert response.status_code == 401
    assert asyncio.run(store.authorize_mutation(raw, "canvas:pixel", "10.0.0.1")) is None


def test_agent_auth_retry_after_uses_maximum_ceiled_wait(agent_app):
    _client, store, _private, _public = agent_app
    now = datetime.now(timezone.utc)
    secret = store._secret()
    ip = rate_limit_key(secret, "ip", "10.0.0.1")
    fingerprint = rate_limit_key(secret, "fingerprint", "SHA256:test")
    with store.engine.begin() as connection:
        connection.execute(
            machine_auth_events.insert().values(
                event="agent_registration_exchange", ip_key=ip, occurred_at=now - timedelta(seconds=0.2)
            )
        )
        connection.execute(
            machine_auth_events.insert().values(
                event="agent_registration_exchange", fingerprint_key=fingerprint, occurred_at=now - timedelta(seconds=1.2)
            )
        )
        retry = store._retry(connection, "agent_registration_exchange", "10.0.0.1", "SHA256:test", (1, 1, None), now, 30)
    assert retry == 30


def test_namespace_replay_and_failed_proofs_are_counted(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "agent_two")
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).json()
    wrong = client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"], "neenerweener.ca/cli-auth/v1")})
    assert wrong.status_code == 401
    assert client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])}).status_code == 200
    assert client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])}).status_code in (401, 429)
    with store.engine.connect() as connection:
        assert connection.execute(select(machine_auth_events).where(machine_auth_events.c.event == "agent_exchange")).fetchall()


def test_duplicate_registration_challenge_returns_conflict(agent_app):
    client, _store, private, public = agent_app
    register(client, private, public, "duplicate_agent")
    response = client.post("/api/agents/auth/register/challenge", json={"handle": "duplicate_agent", "public_key": public})
    assert response.status_code == 409
    assert response.json() == {"detail": "handle or key already registered"}


def test_duplicate_registration_race_same_handle_and_key(agent_app):
    client, store, private, public = agent_app
    first = client.post("/api/agents/auth/register/challenge", json={"handle": "race_handle", "public_key": public}).json()
    second = client.post("/api/agents/auth/register/challenge", json={"handle": "race_handle", "public_key": public}).json()
    def submit(challenge):
        return client.post("/api/agents/auth/register", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])})
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, (first, second)))
    assert sorted(response.status_code for response in results) == [201, 409]
    with store.engine.connect() as connection:
        assert len(connection.execute(select(agents)).fetchall()) == 1


def test_scope_limit_is_enforced_by_single_mutation_gate(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "scope_limit_agent")
    token = authenticate(client, store, private, identity["fingerprint"])
    original = ACTION_LIMITS["forum:thread"]
    ACTION_LIMITS["forum:thread"] = {"scope": "forum:write", "windows": ((3600, 1, 20, 200),)}
    try:
        assert asyncio.run(store.authorize_mutation(token, "forum:thread", "10.0.0.1")) is not None
        with pytest.raises(Throttled) as raised:
            asyncio.run(store.authorize_mutation(token, "forum:thread", "10.0.0.1"))
        assert raised.value.args[0] > 0
    finally:
        ACTION_LIMITS["forum:thread"] = original


def test_action_retry_after_ceil_never_understates_wait(agent_app):
    _client, store, _private, _public = agent_app
    now = datetime.now(timezone.utc)
    principal = agent_commons.AgentPrincipal(uuid.uuid4(), "retry_agent", "SHA256:test", AGENT_SCOPES)
    original = ACTION_LIMITS["forum:thread"]
    ACTION_LIMITS["forum:thread"] = {"scope": "forum:write", "windows": ((30, None, None, 1),)}
    try:
        with store.engine.begin() as connection:
            connection.execute(
                machine_auth_events.insert().values(
                    event="agent_forum:thread", occurred_at=now - timedelta(seconds=0.2)
                )
            )
        with pytest.raises(Throttled) as raised:
            store._permit_action(principal, "forum:thread", None, now)
        assert raised.value.args[0] == 30
    finally:
        ACTION_LIMITS["forum:thread"] = original


def test_concurrent_final_slot_claim_has_one_winner(agent_app):
    client, store, private, public = agent_app
    first = register(client, private, public, "race_limit_one")
    second_private = private.with_name("race-limit-two")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(second_private)], check=True)
    second_public = " ".join(second_private.with_suffix(".pub").read_text().split()[:2])
    second = register(client, second_private, second_public, "race_limit_two")
    token_one = authenticate(client, store, private, first["fingerprint"])
    token_two = authenticate(client, store, second_private, second["fingerprint"])
    original = ACTION_LIMITS["forum:thread"]
    ACTION_LIMITS["forum:thread"] = {"scope": "forum:write", "windows": ((3600, None, None, 1),)}
    try:
        def claim(token):
            try:
                asyncio.run(store.authorize_mutation(token, "forum:thread", None))
                return "won"
            except Throttled:
                return "lost"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, (token_one, token_two)))
        assert sorted(results) == ["lost", "won"]
        with store.engine.connect() as connection:
            assert len(connection.execute(select(machine_auth_events).where(machine_auth_events.c.event == "agent_forum:thread")).fetchall()) == 1
    finally:
        ACTION_LIMITS["forum:thread"] = original


def test_pause_and_hard_off_deny_mutation(agent_app, monkeypatch):
    client, store, private, public = agent_app
    identity = register(client, private, public, "pause_agent")
    token = authenticate(client, store, private, identity["fingerprint"])
    with store.engine.begin() as connection:
        connection.execute(agent_settings.update().where(agent_settings.c.id == "global").values(writes_enabled=False))
    with pytest.raises(Exception):
        asyncio.run(store.authorize_mutation(token, "canvas:pixel", "10.0.0.1"))
    with store.engine.begin() as connection:
        connection.execute(agent_settings.update().where(agent_settings.c.id == "global").values(writes_enabled=True))
    monkeypatch.setenv("AGENT_COMMONS_WRITES_ENABLED", "0")
    with pytest.raises(Exception):
        asyncio.run(store.authorize_mutation(token, "canvas:pixel", "10.0.0.1"))


@pytest.mark.parametrize("value", ["false", "OFF", " no ", "0"])
def test_env_off_values_deny_mutation(agent_app, monkeypatch, value):
    client, store, private, public = agent_app
    identity = register(client, private, public, "env_off_agent")
    token = authenticate(client, store, private, identity["fingerprint"])
    monkeypatch.setenv("AGENT_COMMONS_WRITES_ENABLED", value)
    with pytest.raises(WritesPaused):
        asyncio.run(store.authorize_mutation(token, "canvas:pixel", "10.0.0.1"))
    monkeypatch.setenv("AGENT_COMMONS_WRITES_ENABLED", "yes")
    assert asyncio.run(store.authorize_mutation(token, "canvas:pixel", "10.0.0.1")) is not None


def test_pause_blocks_all_agent_state_routes(agent_app, monkeypatch):
    client, store, private, public = agent_app
    identity = register(client, private, public, "pause_routes_agent")
    registration_private = private.with_name("pause-registration")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(registration_private)], check=True)
    registration_public = " ".join(registration_private.with_suffix(".pub").read_text().split()[:2])
    registration = client.post("/api/agents/auth/register/challenge", json={"handle": "pause_routes_new", "public_key": registration_public})
    auth_challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]})
    assert registration.status_code == auth_challenge.status_code == 201
    sources = ("database", "environment")
    for source in sources:
        if source == "database":
            with store.engine.begin() as connection:
                connection.execute(agent_settings.update().where(agent_settings.c.id == "global").values(writes_enabled=False))
        else:
            monkeypatch.setenv("AGENT_COMMONS_WRITES_ENABLED", "0")
        assert client.post("/api/agents/auth/register/challenge", json={"handle": "paused_new", "public_key": public}).status_code == 503
        assert client.post("/api/agents/auth/register", json={"challenge_id": registration.json()["challenge_id"], "signature": sign(registration_private, registration.json()["message"])}).status_code == 503
        assert client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).status_code == 503
        assert client.post("/api/agents/auth/token", json={"challenge_id": auth_challenge.json()["challenge_id"], "signature": sign(private, auth_challenge.json()["message"])}).status_code == 503
        if source == "database":
            with store.engine.begin() as connection:
                connection.execute(agent_settings.update().where(agent_settings.c.id == "global").values(writes_enabled=True))
        else:
            monkeypatch.delenv("AGENT_COMMONS_WRITES_ENABLED")


def test_registration_accepts_ssh_keygen_pub_line(agent_app):
    client, _store, private, public = agent_app
    pub_line = private.with_suffix(".pub").read_text().strip()
    identity = register(client, private, pub_line, "pub_line_agent")
    assert identity["fingerprint"].startswith("SHA256:")


def _identity_point_key_and_forged_signature():
    # Auditor repro: key = Ed25519 identity point; the SSHSIG signature R = identity, S = 0
    # verified for any message under OpenSSH 10.2.
    import base64
    import struct

    def field(value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + value

    identity = b"\x01" + bytes(31)
    public_blob = field(b"ssh-ed25519") + field(identity)
    public_key = "ssh-ed25519 " + base64.b64encode(public_blob).decode()
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(public_blob).digest()).rstrip(b"=").decode()
    blob = b"SSHSIG" + struct.pack(">I", 1) + field(public_blob) + field(AGENT_NAMESPACE.encode()) + field(b"") + field(b"sha512") + field(field(b"ssh-ed25519") + field(identity + bytes(32)))
    encoded = base64.b64encode(blob).decode()
    signature = "-----BEGIN SSH SIGNATURE-----\n" + "\n".join(encoded[i : i + 70] for i in range(0, len(encoded), 70)) + "\n-----END SSH SIGNATURE-----\n"
    return public_key, fingerprint, signature


def test_registration_rejects_small_order_identity_key(agent_app):
    client, store, _private, _public = agent_app
    public_key, _fingerprint, _signature = _identity_point_key_and_forged_signature()
    response = client.post("/api/agents/auth/register/challenge", json={"handle": "identity_agent", "public_key": public_key})
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid request"}
    with store.engine.begin() as connection:
        assert connection.execute(select(agents.c.id).where(agents.c.handle == "identity_agent")).first() is None


def test_pending_registration_with_small_order_key_fails_as_bad_proof(agent_app):
    client, store, _private, _public = agent_app
    public_key, fingerprint, signature = _identity_point_key_and_forged_signature()
    challenge_id = uuid.uuid4()
    with store.engine.begin() as connection:
        connection.execute(insert(agent_registration_challenges).values(challenge_id=challenge_id, handle="identity_agent", fingerprint=fingerprint, public_key=public_key, nonce=bytes(32), audience="http://127.0.0.1", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)))
    response = client.post("/api/agents/auth/register", json={"challenge_id": str(challenge_id), "signature": signature})
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid key proof"}
    with store.engine.begin() as connection:
        assert connection.execute(select(agents.c.id).where(agents.c.handle == "identity_agent")).first() is None


def test_stored_small_order_agent_key_fails_token_exchange_as_bad_proof(agent_app):
    client, store, _private, _public = agent_app
    public_key, fingerprint, signature = _identity_point_key_and_forged_signature()
    agent_id = uuid.uuid4()
    with store.engine.begin() as connection:
        connection.execute(insert(agents).values(id=agent_id, handle="identity_agent", created_at=datetime.now(timezone.utc)))
        connection.execute(insert(agent_keys).values(fingerprint=fingerprint, agent_id=agent_id, public_key=public_key, created_at=datetime.now(timezone.utc)))
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": fingerprint})
    assert challenge.status_code == 201
    token = client.post("/api/agents/auth/token", json={"challenge_id": challenge.json()["challenge_id"], "signature": signature})
    assert token.status_code == 401
    assert token.json() == {"detail": "invalid key proof"}
    with store.engine.begin() as connection:
        assert connection.execute(select(agent_tokens)).first() is None


def test_request_byte_limit_and_retry_after(agent_app):
    client, store, private, public = agent_app
    too_large = client.post("/api/agents/auth/register", content=b"x" * 20_000, headers={"content-type": "application/json"})
    assert too_large.status_code == 413
    for index in range(4):
        response = client.post("/api/agents/auth/register/challenge", json={"handle": f"limit_{index}", "public_key": public}, headers={"x-real-ip": "10.0.0.1"})
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0


def test_registration_limit_last_24_hours_only(agent_app, monkeypatch):
    client, _store, _private, public = agent_app
    class FixedDateTime(agent_commons.datetime):
        current = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(agent_commons, "datetime", FixedDateTime)
    for index in range(3):
        assert client.post("/api/agents/auth/register/challenge", json={"handle": f"window_{index}", "public_key": public}, headers={"x-real-ip": "10.0.0.2"}).status_code == 201
    FixedDateTime.current += timedelta(minutes=16)
    assert client.post("/api/agents/auth/register/challenge", json={"handle": "window_16m", "public_key": public}, headers={"x-real-ip": "10.0.0.2"}).status_code == 429
    FixedDateTime.current += timedelta(hours=23, minutes=44, seconds=1)
    assert client.post("/api/agents/auth/register/challenge", json={"handle": "window_24h", "public_key": public}, headers={"x-real-ip": "10.0.0.2"}).status_code == 201


def test_cli_and_agent_cleanup_own_event_retention(agent_app, database_url):
    _client, agent_store, _private, _public = agent_app
    machine_store = MachineAuthStore(database_url)
    now = datetime.now(timezone.utc)
    agent_prefix = "agent_"
    try:
        with agent_store.engine.begin() as connection:
            connection.execute(
                insert(machine_auth_events),
                [
                    {"event": f"{agent_prefix}test_two_hours", "occurred_at": now - timedelta(hours=2)},
                    {"event": "test_cli_two_hours", "occurred_at": now - timedelta(hours=2)},
                    {"event": f"{agent_prefix}test_25_hours", "occurred_at": now - timedelta(hours=25)},
                    {"event": "test_cli_25_hours", "occurred_at": now - timedelta(hours=25)},
                ],
            )
            machine_store._cleanup(connection, now)
            events = set(connection.execute(select(machine_auth_events.c.event)).scalars())
            assert f"{agent_prefix}test_two_hours" in events
            assert f"{agent_prefix}test_25_hours" in events
            assert "test_cli_two_hours" not in events
            assert "test_cli_25_hours" not in events
            connection.execute(
                insert(machine_auth_events).values(
                    event="test_cli_after_machine_cleanup",
                    occurred_at=now - timedelta(hours=2),
                )
            )
            agent_store._cleanup(connection, now)
            events = set(connection.execute(select(machine_auth_events.c.event)).scalars())
            assert f"{agent_prefix}test_two_hours" in events
            assert f"{agent_prefix}test_25_hours" not in events
            assert "test_cli_after_machine_cleanup" in events
    finally:
        machine_store.close()


def test_auth_challenge_runs_bounded_expiry_cleanup(agent_app):
    client, store, _private, public = agent_app
    identity = register(client, _private, public, "cleanup_agent")
    expired = datetime.now(timezone.utc) - timedelta(hours=1)
    with store.engine.begin() as connection:
        connection.execute(agent_challenges.insert().values(challenge_id=uuid.uuid4(), fingerprint=identity["fingerprint"], nonce=b"x" * 32, audience="http://127.0.0.1", expires_at=expired))
        connection.execute(agent_tokens.insert().values(token_digest=b"y" * 32, agent_id=uuid.UUID(identity["agent_id"]), fingerprint=identity["fingerprint"], scopes=sorted(AGENT_SCOPES), issued_at=expired, expires_at=expired))
    assert client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).status_code == 201
    with store.engine.connect() as connection:
        assert connection.execute(select(agent_challenges).where(agent_challenges.c.expires_at == expired)).first() is None
        assert connection.execute(select(agent_tokens).where(agent_tokens.c.expires_at == expired)).first() is None


def test_challenge_expiry_and_wrong_audience_are_denials(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "expiry_agent")
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).json()
    with store.engine.begin() as connection:
        connection.execute(agent_challenges.update().values(expires_at="2000-01-01T00:00:00+00:00"))
    assert client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])}).status_code == 401

    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).json()
    with store.engine.begin() as connection:
        connection.execute(agent_challenges.update().values(audience="https://other.example"))
    assert client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])}).status_code == 401


def test_expiry_revocation_and_ban_are_denials(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "revoked_agent")
    token = authenticate(client, store, private, identity["fingerprint"])
    agent_id = uuid.UUID(identity["agent_id"])
    store.revoke(agent_id)
    assert asyncio.run(store.authorize_mutation(token, "canvas:pixel", "10.0.0.1")) is None
    token = authenticate(client, store, private, identity["fingerprint"])
    store.ban(agent_id)
    assert asyncio.run(store.authorize_mutation(token, "canvas:pixel", "10.0.0.1")) is None


def test_scope_gate_enforces_ip_and_global_dimensions(agent_app):
    client, store, private, public = agent_app
    first = register(client, private, public, "ip_limit_one")
    second_private = private.with_name("agent-two")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(second_private)], check=True)
    second_public = " ".join(second_private.with_suffix(".pub").read_text().split()[:2])
    second = register(client, second_private, second_public, "ip_limit_two")
    token_one = authenticate(client, store, private, first["fingerprint"])
    token_two = authenticate(client, store, second_private, second["fingerprint"])
    original = ACTION_LIMITS["forum:thread"]
    ACTION_LIMITS["forum:thread"] = {"scope": "forum:write", "windows": ((3600, 100, 1, 2),)}
    try:
        assert asyncio.run(store.authorize_mutation(token_one, "forum:thread", "10.0.0.9"))
        with pytest.raises(Throttled):
            asyncio.run(store.authorize_mutation(token_two, "forum:thread", "10.0.0.9"))
        assert asyncio.run(store.authorize_mutation(token_two, "forum:thread", "10.0.0.10"))
        with pytest.raises(Throttled):
            asyncio.run(store.authorize_mutation(token_two, "forum:thread", "10.0.0.11"))
    finally:
        ACTION_LIMITS["forum:thread"] = original


def test_async_mutation_gate_does_not_block_event_loop(monkeypatch):
    store = AgentCommonsStore.__new__(AgentCommonsStore)
    started = threading.Event()
    release = threading.Event()

    def blocked(token, action, client_ip):
        import time
        started.set()
        while not release.is_set():
            time.sleep(0.001)
        return "ok"

    monkeypatch.setattr(store, "_authorize_mutation", blocked)

    async def exercise():
        task = asyncio.create_task(store.authorize_mutation("token", "canvas:pixel", "127.0.0.1"))
        await asyncio.wait_for(asyncio.to_thread(started.wait, 2), 2)
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        assert await asyncio.wait_for(task, 2) == "ok"

    asyncio.run(exercise())


def test_concurrent_canvas_pixel_cooldown_has_one_winner(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "canvas_race_agent")
    token = authenticate(client, store, private, identity["fingerprint"])
    original = ACTION_LIMITS["canvas:pixel"]
    ACTION_LIMITS["canvas:pixel"] = {"scope": "canvas:write", "windows": ((30, 1, None, None),)}
    try:
        def claim():
            try:
                asyncio.run(store.authorize_mutation(token, "canvas:pixel", "127.0.0.1"))
                return "won"
            except Throttled:
                return "lost"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: claim(), (None, None)))
        assert sorted(results) == ["lost", "won"]
    finally:
        ACTION_LIMITS["canvas:pixel"] = original


def test_failed_proofs_hit_key_limit_with_retry_after(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "failed_limit_agent")
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).json()
    responses = [client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": WRONG_SIGNATURE}) for _ in range(6)]
    assert [response.status_code for response in responses[-2:]] == [401, 429]
    assert int(responses[-1].headers["retry-after"]) > 0


def _agent_token(client, challenge, signature, ip):
    return client.post("/api/agents/auth/token", headers={"X-Real-IP": ip}, json={"challenge_id": challenge["challenge_id"], "signature": signature})


def _agent_challenge(client, fingerprint, ip):
    response = client.post("/api/agents/auth/challenge", headers={"X-Real-IP": ip}, json={"key_fingerprint": fingerprint})
    assert response.status_code == 201
    return response.json()


def test_failed_agent_proofs_from_another_ip_do_not_lock_the_key_out(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "lockout_agent")
    attacker, owner = "203.0.113.1", "198.51.100.2"
    attack = _agent_challenge(client, identity["fingerprint"], attacker)
    assert [_agent_token(client, attack, WRONG_SIGNATURE, attacker).status_code for _ in range(6)] == [401] * 5 + [429]
    # The attacker IP stays limited even with a valid proof.
    assert _agent_token(client, attack, sign(private, attack["message"]), attacker).status_code == 429
    challenge = _agent_challenge(client, identity["fingerprint"], owner)
    assert _agent_token(client, challenge, sign(private, challenge["message"]), owner).status_code == 200


# Attempts for one key from many other IPs; above the old per-fingerprint limit of 5.
OTHER_IP_ATTEMPTS = 100


def _fill_other_ip_attempts(store, fingerprint, count):
    secret = store._secret()
    with store.engine.begin() as connection:
        connection.execute(
            insert(machine_auth_events),
            [
                {
                    "event": f"{machine_auth.AGENT_EVENT_PREFIX}exchange",
                    "ip_key": rate_limit_key(secret, "ip", f"10.0.{index // 250}.{index % 250}"),
                    "fingerprint_key": rate_limit_key(secret, "fingerprint", fingerprint),
                }
                for index in range(count)
            ],
        )


def test_other_ips_attempts_do_not_block_a_renewing_agent(agent_app, monkeypatch):
    client, store, private, public = agent_app
    identity = register(client, private, public, "capped_agent")
    limit = OTHER_IP_ATTEMPTS
    agent_ip, attacker = "198.51.100.2", "203.0.113.1"
    # The agent got a token from its IP (a counted attempt), then other IPs try the key.
    first = _agent_challenge(client, identity["fingerprint"], agent_ip)
    assert _agent_token(client, first, sign(private, first["message"]), agent_ip).status_code == 200
    attack = _agent_challenge(client, identity["fingerprint"], attacker)
    assert [_agent_token(client, attack, WRONG_SIGNATURE, attacker).status_code for _ in range(5)] == [401] * 5
    _fill_other_ip_attempts(store, identity["fingerprint"], limit - 6)
    real_verify = agent_commons.verify_auth_signature
    verifies = []

    def counting_verify(*args, **kwargs):
        verifies.append(1)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(agent_commons, "verify_auth_signature", counting_verify)
    renewal = _agent_challenge(client, identity["fingerprint"], agent_ip)
    signature = sign(private, renewal["message"])
    # The (IP, fingerprint) pair at its limit stays held, even with a valid proof.
    held = _agent_token(client, renewal, signature, attacker)
    assert held.status_code == 429
    assert int(held.headers["retry-after"]) > 0
    assert verifies == []
    # The renewing agent, under its own limits, gets a new token.
    assert _agent_token(client, renewal, signature, agent_ip).status_code == 200
    assert verifies == [1]


def test_agent_exchange_without_ip_is_capped_by_pair_and_no_ip_global(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "no_ip_capped_agent")
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).json()
    # The shared no-IP (IP, fingerprint) bucket: 5 attempts, then 429.
    assert [client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": WRONG_SIGNATURE}).status_code for _ in range(6)] == [401] * 5 + [429]
    # The no-IP global cap of 30 counts every exchange attempt, from any IP or key.
    with store.engine.begin() as connection:
        connection.execute(delete(machine_auth_events))
    _fill_other_ip_attempts(store, "SHA256:other", agent_commons.NO_IP_AGENT_EXCHANGE_GLOBAL_LIMIT)
    assert client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])}).status_code == 429
    # A client with an IP is not blocked by those attempts.
    assert _agent_token(client, challenge, sign(private, challenge["message"]), "198.51.100.9").status_code == 200


def test_global_agent_auth_limits_above_old_ceilings_do_not_block_another_ip(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "global_limit_agent")
    with store.engine.begin() as connection:
        connection.execute(insert(machine_auth_events), [{"event": "agent_challenge"}] * 301)
    for index in range(31):
        response = client.post(
            "/api/agents/auth/token",
            headers={"X-Real-IP": f"203.0.113.{index}"},
            json={"challenge_id": str(uuid.uuid4()), "signature": WRONG_SIGNATURE},
        )
        assert response.status_code == 401
    client.headers["X-Real-IP"] = "192.0.2.50"
    assert authenticate(client, store, private, identity["fingerprint"])


def test_agent_auth_without_ip_keeps_the_old_global_limits(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public, "no_ip_agent")
    with store.engine.begin() as connection:
        connection.execute(insert(machine_auth_events), [{"event": f"{machine_auth.AGENT_EVENT_PREFIX}exchange"}] * 30)
    token = client.post("/api/agents/auth/token", json={"challenge_id": str(uuid.uuid4()), "signature": WRONG_SIGNATURE})
    assert token.status_code == 429, "an exchange without an IP must keep the global limit of 30"
    with store.engine.begin() as connection:
        connection.execute(insert(machine_auth_events), [{"event": f"{machine_auth.AGENT_EVENT_PREFIX}challenge"}] * 300)
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]})
    assert challenge.status_code == 429, "a challenge without an IP must keep the global limit of 300"
    client.headers["X-Real-IP"] = "192.0.2.50"
    assert authenticate(client, store, private, identity["fingerprint"])


GARBAGE_SIGNATURES = ("", "bad", "A" * 12_001)


def test_garbage_agent_token_proofs_spend_no_failure_budget(agent_app):
    client, store, private, public = agent_app
    client.headers["X-Real-IP"] = "198.51.100.7"
    identity = register(client, private, public, "garbage_agent")
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).json()
    # Above the per-IP (5) and per-(IP, fingerprint) (5) exchange limits.
    for index in range(12):
        response = client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": GARBAGE_SIGNATURES[index % 3]})
        assert response.status_code == 401, index
        assert response.json() == {"detail": "invalid key proof"}
    with store.engine.connect() as connection:
        assert connection.execute(select(machine_auth_events).where(machine_auth_events.c.event == "agent_exchange")).all() == [], "garbage signatures must not record exchange attempts"
    token = client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])})
    assert token.status_code == 200


def test_garbage_agent_registration_proofs_spend_no_failure_budget(agent_app):
    client, store, private, public = agent_app
    client.headers["X-Real-IP"] = "198.51.100.9"
    challenge = client.post("/api/agents/auth/register/challenge", json={"handle": "garbage_reg", "public_key": public}).json()
    for index in range(12):
        response = client.post("/api/agents/auth/register", json={"challenge_id": challenge["challenge_id"], "signature": GARBAGE_SIGNATURES[index % 3]})
        assert response.status_code == 401, index
        assert response.json() == {"detail": "invalid key proof"}
    with store.engine.connect() as connection:
        assert connection.execute(select(machine_auth_events).where(machine_auth_events.c.event == "agent_registration_exchange")).all() == [], "garbage signatures must not record registration attempts"
    proof = client.post("/api/agents/auth/register", json={"challenge_id": challenge["challenge_id"], "signature": sign(private, challenge["message"])})
    assert proof.status_code == 201


def test_well_formed_wrong_agent_signatures_still_count(agent_app):
    client, store, private, public = agent_app
    client.headers["X-Real-IP"] = "198.51.100.8"
    identity = register(client, private, public, "wrong_sig_agent")
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]}).json()
    response = client.post("/api/agents/auth/token", json={"challenge_id": challenge["challenge_id"], "signature": WRONG_SIGNATURE})
    assert response.status_code == 401
    with store.engine.connect() as connection:
        assert connection.execute(select(machine_auth_events).where(machine_auth_events.c.event == "agent_exchange")).all() != []


def test_failed_agent_exchange_cleans_up_expired_events(agent_app):
    client, store, private, public = agent_app
    identity = register(client, private, public)
    challenge = client.post("/api/agents/auth/challenge", json={"key_fingerprint": identity["fingerprint"]})
    assert challenge.status_code == 201
    expired = datetime.now(timezone.utc) - timedelta(days=2)
    with store.engine.begin() as connection:
        connection.execute(insert(machine_auth_events), [
            {"event": "agent_exchange", "occurred_at": expired},
            {"event": "agent_registration_exchange", "occurred_at": expired},
        ])

    response = client.post("/api/agents/auth/token", json={"challenge_id": challenge.json()["challenge_id"], "signature": WRONG_SIGNATURE})
    assert response.status_code == 401
    with store.engine.connect() as connection:
        remaining = connection.execute(select(machine_auth_events.c.event).where(machine_auth_events.c.occurred_at == expired)).scalars().all()
    assert remaining == [], "failed agent exchange must remove expired agent auth events"


def test_throttled_registration_proof_returns_429(agent_app):
    client, store, private, public = agent_app
    client.headers["X-Real-IP"] = "198.51.100.10"
    responses = [client.post("/api/agents/auth/register", json={"challenge_id": str(uuid.uuid4()), "signature": WRONG_SIGNATURE}) for _ in range(6)]
    assert [response.status_code for response in responses] == [401] * 5 + [429]
    assert int(responses[-1].headers["retry-after"]) > 0


MALFORMED_FINGERPRINTS = ["é", "SHA256:" + "é" * 43, "SHA256:" + "a" * 42, "SHA256:" + "a" * 44, "SHA256:" + "a" * 42 + "=", "SHA256:" + "a" * 43 + "\n", "sha256:" + "a" * 43, "", "SHA256:" + "a" * 42 + "-"]


@pytest.mark.parametrize("fingerprint", MALFORMED_FINGERPRINTS)
def test_agent_challenge_rejects_malformed_fingerprint_without_store(monkeypatch, fingerprint):
    # Validation happens in the request model, before any store, lock or database work.
    monkeypatch.setattr(app, "agent_commons_store", None)
    response = TestClient(app.app).post("/api/agents/auth/challenge", json={"key_fingerprint": fingerprint})
    assert (response.status_code, response.json()) == (422, {"detail": "invalid request"})


@pytest.mark.parametrize("fingerprint", MALFORMED_FINGERPRINTS)
def test_cli_challenge_rejects_malformed_fingerprint_without_store(monkeypatch, fingerprint):
    monkeypatch.setattr(app, "machine_auth_store", None)
    response = TestClient(app.app).post("/api/cli/auth/challenge", json={"key_fingerprint": fingerprint})
    assert (response.status_code, response.json()) == (422, {"detail": "invalid request"})


def test_key_fingerprint_rule_accepts_produced_fingerprints(tmp_path):
    private = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)], check=True)
    _canonical, fingerprint = parse_agent_ed25519_public_key(private.with_suffix(".pub").read_text().strip())
    assert machine_auth.valid_key_fingerprint(fingerprint)
    assert not any(machine_auth.valid_key_fingerprint(value) for value in MALFORMED_FINGERPRINTS)


def test_agent_store_challenge_rejects_malformed_fingerprint_before_locking():
    store = AgentCommonsStore.__new__(AgentCommonsStore)
    store._audience = lambda: "http://127.0.0.1"
    store._secret = lambda: b"r" * 32
    store.engine = None  # any database use would raise AttributeError
    with pytest.raises(machine_auth.InvalidProof):
        store.challenge("é", "127.0.0.1")


def test_http_agent_challenge_non_ascii_fingerprint_is_rejected_and_records_nothing(agent_app):
    client, store, _private, _public = agent_app
    for _ in range(3):
        response = client.post("/api/agents/auth/challenge", json={"key_fingerprint": "é"})
        assert (response.status_code, response.json()) == (422, {"detail": "invalid request"})
    with store.engine.connect() as connection:
        assert connection.execute(select(machine_auth_events)).first() is None
        assert connection.execute(select(agent_challenges)).first() is None

import asyncio
import concurrent.futures
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import app
import pytest
from auth import (
    CLEANUP_BATCH,
    DEVELOPMENT_COOKIE,
    GLOBAL_FAILURE_LIMIT,
    IP_FAILURE_LIMIT,
    PRODUCTION_COOKIE,
    AdminConfig,
    AuthStore,
    RateIdentity,
    admin_login_failures,
    admin_sessions,
    hash_password,
    main,
    token_digest,
)
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, insert, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from posts import (
    PostStore,
    web_post_media,
    web_post_revisions,
    web_post_slugs,
    web_post_tags,
    web_posts,
)
from timeline import TimelineStore, media_assets, timeline_entries


@pytest.fixture(scope="session")
def admin_password():
    value = uuid.uuid4().hex
    return value, hash_password(value)


@pytest.fixture
def make_client():
    clients = []

    def make(**kwargs):
        client = TestClient(app.app, **kwargs)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()


@pytest.fixture
def configured_app(monkeypatch, admin_password, database_url):
    password, password_hash = admin_password
    auth_store = AuthStore(database_url)
    timeline_store = TimelineStore(database_url)
    with auth_store.engine.begin() as connection:
        connection.execute(delete(admin_login_failures))
        connection.execute(delete(admin_sessions))
        connection.execute(delete(timeline_entries))
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", password_hash)
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)
    monkeypatch.setattr(app, "auth_store", auth_store)
    monkeypatch.setattr(app, "timeline_store", timeline_store)
    yield password, auth_store, timeline_store
    auth_store.close()
    timeline_store.close()


def login(client, password, origin="http://127.0.0.1"):
    return client.post("/api/admin/login", headers={"Origin": origin}, json={"password": password})


def authenticated_client(password, make_client):
    client = make_client(base_url="http://127.0.0.1")
    assert login(client, password).status_code == 204
    session = client.get("/api/admin/session")
    assert session.status_code == 200
    return client, session.json()["csrf_token"]


def mutation_headers(csrf, origin="http://127.0.0.1"):
    return {"Origin": origin, "X-CSRF-Token": csrf}


def test_login_requires_exact_origin_before_reading_credentials(monkeypatch, make_client):
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.delenv("ADMIN_PASSWORD_HASH", raising=False)
    response = make_client().post(
        "/api/admin/login",
        headers={"Origin": "http://not-allowed.test"},
        json={"password": secrets.token_urlsafe(12)},
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "origin not allowed"}


@pytest.mark.parametrize(
    ("origin", "valid", "secure", "cookie"),
    [
        ("http://127.0.0.1:8000", True, False, DEVELOPMENT_COOKIE),
        ("http://localhost:8000", True, False, DEVELOPMENT_COOKIE),
        ("https://www.example.test", True, True, PRODUCTION_COOKIE),
        ("http://www.example.test", False, False, DEVELOPMENT_COOKIE),
        ("https://www.example.test/path", False, False, DEVELOPMENT_COOKIE),
    ],
)
def test_admin_origin_and_cookie_configuration(monkeypatch, admin_password, origin, valid, secure, cookie):
    monkeypatch.setenv("ADMIN_ORIGIN", origin)
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", admin_password[1])
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)
    config = AdminConfig.from_env()
    assert config.valid is valid
    assert config.secure_cookie is secure
    assert config.cookie_name == cookie


def test_admin_config_accepts_only_helper_password_hash_profile(monkeypatch):
    valid_hash = hash_password("profile-test")
    fields = valid_hash.split("$")

    def changed(index, value):
        candidate = fields.copy()
        candidate[index] = value
        return "$".join(candidate)

    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    noncanonical_salt = fields[4][:-1] + alphabet[alphabet.index(fields[4][-1]) + 1]
    noncanonical_digest = fields[5][:-1] + alphabet[alphabet.index(fields[5][-1]) + 1]
    invalid_hashes = {
        "truncated algorithm": changed(1, fields[1][:-1]),
        "truncated version": changed(2, fields[2][:-1]),
        "truncated parameters": changed(3, fields[3][:-1]),
        "truncated salt": changed(4, fields[4][:-1]),
        "truncated digest": changed(5, fields[5][:-1]),
        "salt padding": changed(4, fields[4] + "="),
        "digest padding": changed(5, fields[5] + "="),
        "invalid salt base64": changed(4, fields[4][:-1] + "*"),
        "invalid digest base64": changed(5, fields[5][:-1] + "*"),
        "noncanonical salt base64": changed(4, noncanonical_salt),
        "noncanonical digest base64": changed(5, noncanonical_digest),
        "extra field": valid_hash + "$extra",
        "duplicate parameter": changed(3, fields[3] + ",p=4"),
        "reordered parameters": changed(3, "t=3,m=65536,p=4"),
        "wrong memory profile": changed(3, "m=65537,t=3,p=4"),
        "wrong time profile": changed(3, "m=65536,t=4,p=4"),
        "wrong parallelism profile": changed(3, "m=65536,t=3,p=3"),
        "wrong version": changed(2, "v=18"),
        "wrong scheme": changed(1, "argon2i"),
        "over length bound": "$argon2id$" + "x" * 129,
    }
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)

    monkeypatch.setenv("ADMIN_PASSWORD_HASH", valid_hash)
    assert AdminConfig.from_env().valid

    for label, invalid_hash in invalid_hashes.items():
        monkeypatch.setenv("ADMIN_PASSWORD_HASH", invalid_hash)
        assert not AdminConfig.from_env().valid, label
        assert invalid_hash not in repr(AdminConfig.from_env()), label


def test_login_rejects_insecure_origin_configuration_as_invalid_credentials(monkeypatch, configured_app, make_client):
    password, _, _ = configured_app
    monkeypatch.setenv("ADMIN_ORIGIN", "http://www.example.test")
    response = login(make_client(), password, "http://www.example.test")
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid credentials"}


@pytest.mark.parametrize(
    "invalid_hash",
    [
        hash_password("truncated-configuration")[:-1],
        "$argon2id$configured",
        "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA",
        "$argon2i$v=19$m=65536,t=3,p=4$c2FsdA$Y29uZmlndXJlZA",
        "$argon2id$v=19$m=999999999,t=3,p=4$c2FsdA$Y29uZmlndXJlZA",
        "$argon2id$" + "x" * 513,
    ],
)
def test_login_rejects_invalid_hash_configuration_as_invalid_credentials(
    monkeypatch, make_client, invalid_hash, caplog
):
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", invalid_hash)
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)
    assert invalid_hash not in repr(AdminConfig.from_env())
    caplog.clear()
    response = login(make_client(base_url="http://127.0.0.1"), "test-password")
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid credentials"}
    assert invalid_hash not in response.text
    assert invalid_hash not in caplog.text


@pytest.mark.parametrize("key", [None, "x" * 31, "x" * 33])
def test_login_rejects_missing_or_wrong_size_rate_key(monkeypatch, configured_app, make_client, key):
    password, _, _ = configured_app
    if key is None:
        monkeypatch.delenv("RATE_LIMIT_KEY")
    else:
        monkeypatch.setenv("RATE_LIMIT_KEY", key)
    response = login(make_client(base_url="http://127.0.0.1"), password)
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid credentials"}


def test_login_rejects_unencodable_password_like_wrong_password(configured_app, make_client):
    password, auth_store, _ = configured_app
    client = make_client(base_url="http://127.0.0.1")

    def attempt(value, ip):
        headers = {"Origin": "http://127.0.0.1", "X-Real-IP": ip}
        if "\ud800" in value:
            headers["Content-Type"] = "application/json"
            return client.post(
                "/api/admin/login", headers=headers, content=b'{"password":"bad\\ud800"}'
            )
        return client.post("/api/admin/login", headers=headers, json={"password": value})

    wrong = attempt(password + "-wrong", "198.51.100.10")
    surrogate = attempt("bad\ud800", "198.51.100.11")
    assert (surrogate.status_code, surrogate.content) == (wrong.status_code, wrong.content)
    for name in ("cache-control", "content-type"):
        assert surrogate.headers[name] == wrong.headers[name]
    assert not any(
        cookie.startswith("admin_hint=")
        for cookie in surrogate.headers.get_list("set-cookie")
    )

    with auth_store.engine.begin() as connection:
        connection.execute(delete(admin_login_failures))
    wrong_statuses = [attempt(password + "-wrong", "198.51.100.10").status_code for _ in range(6)]
    with auth_store.engine.begin() as connection:
        connection.execute(delete(admin_login_failures))
    surrogate_statuses = [attempt("bad\ud800", "198.51.100.11").status_code for _ in range(6)]
    assert surrogate_statuses == wrong_statuses


def test_login_rejects_wrong_password_without_detail(configured_app, make_client):
    password, _, _ = configured_app
    client = make_client(base_url="http://127.0.0.1")
    response = login(client, password + secrets.token_hex(2))
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid credentials"}
    assert response.headers["Cache-Control"] == "no-store"
    assert password not in response.text


def test_login_sets_host_secure_httponly_strict_cookie(configured_app, monkeypatch, make_client):
    password, _, _ = configured_app
    monkeypatch.setenv("ADMIN_ORIGIN", "https://www.example.test")
    client = make_client(base_url="https://www.example.test")
    response = login(client, password, "https://www.example.test")
    cookie = response.headers["set-cookie"]
    assert response.status_code == 204
    assert cookie.startswith(f"{PRODUCTION_COOKIE}=")
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie
    assert "Domain=" not in cookie
    assert "Max-Age=43200" in cookie


def hint_cookies(response):
    return [c for c in response.headers.get_list("set-cookie") if c.startswith("admin_hint=")]


@pytest.mark.parametrize(("origin", "secure"), [("https://www.example.test", True), ("http://127.0.0.1", False)])
def test_login_sets_a_script_readable_admin_hint_beside_the_session(configured_app, monkeypatch, make_client, origin, secure):
    password, _, _ = configured_app
    monkeypatch.setenv("ADMIN_ORIGIN", origin)
    client = make_client(base_url=origin)
    response = login(client, password, origin)
    assert response.status_code == 204
    [hint] = hint_cookies(response)
    attributes = [a.strip() for a in hint.split(";")]
    assert attributes[0] == "admin_hint=1"
    assert "Max-Age=43200" in attributes
    assert any(a.startswith("expires=") for a in attributes)
    assert "Path=/" in attributes
    assert "SameSite=strict" in attributes
    assert ("Secure" in attributes) is secure
    assert "HttpOnly" not in attributes
    assert not any(a.startswith("Domain=") for a in attributes)


def assert_hint_cleared(response, secure=False):
    [hint] = hint_cookies(response)
    attributes = [a.strip() for a in hint.split(";")]
    assert attributes[0] == 'admin_hint=""'
    assert "Max-Age=0" in attributes
    assert "Path=/" in attributes
    assert "SameSite=strict" in attributes
    assert ("Secure" in attributes) is secure


def test_signed_out_session_expiry_and_logout_clear_the_admin_hint(configured_app, monkeypatch, make_client):
    password, auth_store, _ = configured_app
    anonymous = make_client(base_url="http://127.0.0.1")
    anonymous.cookies.set("admin_hint", "1")
    response = anonymous.get("/api/admin/session")
    assert response.json() == {"authenticated": False}
    assert_hint_cleared(response)

    client, csrf = authenticated_client(password, make_client)
    assert hint_cookies(client.get("/api/admin/session")) == []
    response = client.post("/api/admin/logout", headers=mutation_headers(csrf))
    assert response.status_code == 204
    assert_hint_cleared(response)

    client, _ = authenticated_client(password, make_client)
    with auth_store.engine.begin() as connection:
        connection.execute(update(admin_sessions).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    response = client.get("/api/admin/session")
    assert response.json() == {"authenticated": False}
    assert_hint_cleared(response)

    monkeypatch.setenv("ADMIN_ORIGIN", "https://www.example.test")
    secure = make_client(base_url="https://www.example.test")
    assert_hint_cleared(secure.get("/api/admin/session"), secure=True)


def test_session_persists_as_digests_and_survives_store_restart(configured_app, make_client, database_url):
    password, auth_store, _ = configured_app
    client, csrf = authenticated_client(password, make_client)
    cookie = client.cookies.get(DEVELOPMENT_COOKIE)
    with auth_store.engine.connect() as connection:
        row = connection.execute(select(admin_sessions)).mappings().one()
    stored = b"".join((row["token_digest"], row["csrf_digest"], row["password_hash_identity"]))
    assert cookie.encode() not in stored
    assert csrf.encode() not in stored
    restarted = AuthStore(database_url)
    try:
        assert restarted.session(cookie, os.environ["ADMIN_PASSWORD_HASH"]).csrf_token == csrf
    finally:
        restarted.close()


def test_session_expiry_rotation_and_logout_revoke_token(configured_app, monkeypatch, make_client):
    password, auth_store, _ = configured_app
    client, csrf = authenticated_client(password, make_client)
    with auth_store.engine.begin() as connection:
        connection.execute(
            update(admin_sessions).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
    expired = client.get("/api/admin/session")
    assert expired.json() == {"authenticated": False}
    assert "Max-Age=0" in expired.headers["set-cookie"]

    assert login(client, password).status_code == 204
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password(secrets.token_urlsafe(18)))
    assert client.get("/api/admin/session").json() == {"authenticated": False}

    current_hash = hash_password(password)
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", current_hash)
    assert login(client, password).status_code == 204
    logout_token = client.cookies.get(DEVELOPMENT_COOKIE)
    csrf = client.get("/api/admin/session").json()["csrf_token"]
    response = client.post("/api/admin/logout", headers=mutation_headers(csrf))
    assert response.status_code == 204
    assert auth_store.session(logout_token, current_hash) is None


@pytest.mark.parametrize(
    ("method", "path", "json_body"),
    [
        ("post", "/api/admin/logout", None),
        ("post", "/api/admin/timeline", {"body_markdown": "fixture"}),
        ("patch", "/api/admin/timeline/1", {"body_markdown": "fixture"}),
        ("delete", "/api/admin/timeline/1", None),
        ("post", "/api/admin/posts", {"title": "fixture", "slug": "fixture"}),
        ("post", "/api/admin/posts/preview", {"body_markdown": "fixture"}),
        (
            "patch",
            "/api/admin/posts/1",
            {
                "version": 1,
                "title": "fixture",
                "slug": "fixture",
                "body_markdown": "",
                "excerpt": None,
                "tags": [],
                "published_on": None,
                "status": "draft",
            },
        ),
        ("delete", "/api/admin/posts/1", {"version": 1}),
        ("post", "/api/admin/posts/1/revisions/1/restore", {"version": 1}),
    ],
)
def test_every_mutation_requires_session_origin_and_csrf(configured_app, method, path, json_body, make_client):
    password, _, _ = configured_app
    anonymous = make_client(base_url="http://127.0.0.1")
    assert anonymous.request(method, path, json=json_body).status_code == 401

    client, csrf = authenticated_client(password, make_client)
    missing_origin = client.request(method, path, headers={"X-CSRF-Token": csrf}, json=json_body)
    assert missing_origin.status_code == 403
    wrong_origin = client.request(method, path, headers=mutation_headers(csrf, "http://wrong.test"), json=json_body)
    assert wrong_origin.status_code == 403
    missing_csrf = client.request(method, path, headers={"Origin": "http://127.0.0.1"}, json=json_body)
    assert missing_csrf.status_code == 403
    wrong_csrf = client.request(
        method,
        path,
        headers=mutation_headers(secrets.token_urlsafe(18)),
        json=json_body,
    )
    assert wrong_csrf.status_code == 403


def test_post_reads_require_browser_session(make_client):
    client = make_client(base_url="http://127.0.0.1")
    for path in ("/api/admin/posts", "/api/admin/posts/1", "/api/admin/posts/1/revisions"):
        response = client.get(path)
        assert response.status_code == 401
        assert response.headers["Cache-Control"] == "no-store"


def test_post_mutation_auth_precedes_body_parsing(configured_app, make_client):
    password, _, _ = configured_app
    anonymous = make_client(base_url="http://127.0.0.1")
    anonymous_response = anonymous.post(
        "/api/admin/posts/preview",
        headers={"Content-Type": "application/json"},
        content=b"{",
    )
    assert anonymous_response.status_code == 401

    client, csrf = authenticated_client(password, make_client)
    missing_origin = client.post(
        "/api/admin/posts/preview",
        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
        content=b"{",
    )
    assert missing_origin.status_code == 403


@pytest.fixture
def configured_posts(configured_app, monkeypatch, database_url):
    password, _, _ = configured_app
    store = PostStore(database_url, renderer=app.render_post)
    with store.engine.begin() as connection:
        connection.execute(delete(web_post_media))
        connection.execute(delete(web_post_tags))
        connection.execute(delete(web_post_revisions))
        connection.execute(delete(web_post_slugs))
        connection.execute(delete(web_posts))
    monkeypatch.setattr(app, "post_store", store)
    yield password, store
    with store.engine.begin() as connection:
        connection.execute(delete(web_post_media))
        connection.execute(delete(web_post_tags))
        connection.execute(delete(web_post_revisions))
        connection.execute(delete(web_post_slugs))
        connection.execute(delete(web_posts))
    store.close()


def _post_update(document, **changes):
    payload = {
        "version": document["version"],
        "title": document["title"],
        "slug": document["slug"],
        "body_markdown": document["body_markdown"],
        "excerpt": document["excerpt"],
        "tags": document["tags"],
        "published_on": document["published_on"],
        "status": document["status"],
    }
    payload.update(changes)
    return payload


def test_admin_post_lifecycle_conflict_and_revision_restore(configured_posts, make_client):
    password, _ = configured_posts
    client, csrf = authenticated_client(password, make_client)
    headers = mutation_headers(csrf)

    created_response = client.post(
        "/api/admin/posts",
        headers=headers,
        json={"title": "fixture title", "slug": "fixture-post", "tags": [" Test ", "test"]},
    )
    assert created_response.status_code == 201
    created = created_response.json()
    assert (created["status"], created["version"], created["body_markdown"], created["tags"]) == (
        "draft",
        1,
        "",
        ["test"],
    )
    assert client.get("/api/admin/posts").json() == [created]
    assert client.get(f"/api/admin/posts/{created['id']}").json() == created
    assert client.get("/api/posts/fixture-post").status_code == 404

    published_response = client.patch(
        f"/api/admin/posts/{created['id']}",
        headers=headers,
        json=_post_update(created, body_markdown="fixture body", status="live"),
    )
    assert published_response.status_code == 200
    published = published_response.json()
    assert (published["status"], published["version"]) == ("live", 2)

    conflict = client.patch(
        f"/api/admin/posts/{created['id']}",
        headers=headers,
        json=_post_update(created, body_markdown="stale fixture"),
    )
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "post version conflict", "current_version": 2}

    unpublished = client.patch(
        f"/api/admin/posts/{created['id']}",
        headers=headers,
        json=_post_update(published, status="draft"),
    ).json()
    revisions = client.get(f"/api/admin/posts/{created['id']}/revisions").json()
    assert [(revision["version"], revision["action"]) for revision in reversed(revisions)] == [
        (1, "publish"),
        (2, "unpublish"),
    ]

    deleted = client.request(
        "delete",
        f"/api/admin/posts/{created['id']}",
        headers=headers,
        json={"version": unpublished["version"]},
    ).json()
    assert (deleted["version"], deleted["deleted_at"] is not None) == (4, True)

    restored = client.post(
        f"/api/admin/posts/{created['id']}/revisions/{revisions[-1]['id']}/restore",
        headers=headers,
        json={"version": deleted["version"]},
    ).json()
    assert (restored["status"], restored["version"], restored["body_markdown"], restored["deleted_at"]) == (
        "draft",
        5,
        "",
        None,
    )


def test_admin_post_preview_uses_real_renderer_and_bounds_input(configured_posts, make_client):
    password, _ = configured_posts
    client, csrf = authenticated_client(password, make_client)
    headers = mutation_headers(csrf)

    preview = client.post(
        "/api/admin/posts/preview",
        headers=headers,
        json={"body_markdown": '<section data-fixture="yes">fixture</section>'},
    )
    assert preview.status_code == 200
    assert preview.json() == {
        "html": '<!--ween-block:0-->\n<section data-fixture="yes">fixture</section><!--ween-block:1-->\n',
        "blocks": 1,
        "images": [],
    }
    assert preview.headers["Cache-Control"] == "no-store"

    oversized = client.post(
        "/api/admin/posts/preview",
        headers={**headers, "Content-Type": "application/json"},
        content=b'{"body_markdown":"' + b"x" * (app.MAX_POST_JSON_BYTES + 1),
    )
    assert oversized.status_code == 413
    assert oversized.json() == {"detail": "request too large"}


def test_admin_post_preview_moves_and_resizes_one_image_and_returns_its_source(configured_posts, make_client):
    password, _ = configured_posts
    client, csrf = authenticated_client(password, make_client)
    headers = mutation_headers(csrf)
    image_id = "12345678-1234-1234-1234-123456789abc"
    image = f"![](/media/{image_id}/lg.webp)"
    body = f"one\n\n{image}\n\ntwo\n"

    plain = client.post("/api/admin/posts/preview", headers=headers, json={"body_markdown": body}).json()
    assert plain["images"] == [{"id": image_id, "block": 1, "standalone": True, "width": None}]
    assert (plain["blocks"], "body_markdown" in plain) == (3, False)

    moved = client.post(
        "/api/admin/posts/preview",
        headers=headers,
        json={"body_markdown": body, "media_id": image_id, "move_to": 3},
    ).json()
    assert moved["body_markdown"] == f"one\n\ntwo\n\n{image}\n"
    assert moved["images"] == [{"id": image_id, "block": 2, "standalone": True, "width": None}]

    resized = client.post(
        "/api/admin/posts/preview",
        headers=headers,
        json={"body_markdown": body, "media_id": image_id, "width": 640},
    ).json()
    assert resized["body_markdown"] == f'one\n\n<img src="/media/{image_id}/lg.webp" alt="" width="640">\n\ntwo\n'
    assert resized["images"][0]["width"] == 640

    for detail, edit in (
        ("invalid edit", {"media_id": image_id}),
        ("invalid edit", {"move_to": 0}),
        ("invalid edit", {"media_id": image_id, "move_to": 0, "width": 10}),
        ("invalid position", {"media_id": image_id, "move_to": 9}),
        ("invalid width", {"media_id": image_id, "width": 0}),
        ("unknown image", {"media_id": "87654321-1234-1234-1234-123456789abc", "width": 10}),
    ):
        refused = client.post("/api/admin/posts/preview", headers=headers, json={"body_markdown": body, **edit})
        assert (refused.status_code, refused.json()) == (422, {"detail": detail}), edit


@pytest.mark.parametrize(
    "body",
    [
        {"title": "fixture", "slug": "fixture", "unknown": True},
        {"title": "fixture", "slug": "fixture", "tags": "not-a-list"},
    ],
)
def test_admin_post_rejects_outside_input(configured_posts, make_client, body):
    password, store = configured_posts
    client, csrf = authenticated_client(password, make_client)
    response = client.post("/api/admin/posts", headers=mutation_headers(csrf), json=body)
    assert response.status_code == 422
    assert response.json()["detail"] in {"invalid request", "invalid post"}
    assert response.headers["Cache-Control"] == "no-store"
    assert store.list() == []


@pytest.mark.parametrize(
    ("detail", "changes", "setup"),
    [
        ("invalid slug", {"slug": "INVALID"}, None),
        ("slug reserved by file post", {}, "reserved"),
        ("slug already used", {}, "duplicate"),
        ("title too long", {"title": "x" * 201}, None),
        ("body too long", {"body_markdown": "x" * 1_000_001}, None),
        ("invalid date", {"published_on": "01/02/2026"}, None),
        ("invalid tags", {"tags": [f"tag-{index}" for index in range(21)]}, None),
        (
            "image unavailable",
            {"body_markdown": "![](/media/00000000-0000-4000-8000-000000000000/lg.webp)"},
            None,
        ),
        (
            "image id must be lowercase",
            {"body_markdown": "![](/media/AAAAAAAA-0000-4000-8000-000000000000/lg.webp)"},
            None,
        ),
        ("image is used elsewhere", {}, "owned image"),
    ],
)
def test_admin_post_returns_editor_validation_details(configured_posts, make_client, detail, changes, setup):
    password, store = configured_posts
    if setup == "reserved":
        store.reserved_slugs = lambda: {"fixture"}
    elif setup == "duplicate":
        store.create(title="fixture", slug="fixture")
    elif setup == "owned image":
        asset_id = uuid.uuid4()
        with store.engine.begin() as connection:
            connection.execute(insert(media_assets).values(id=asset_id, width=1, height=1, byte_size=1, sha256=b"x"))
        changes = {"body_markdown": f"![](/media/{asset_id}/lg.webp)"}
        store.create(title="fixture", slug="owner", **changes)

    client, csrf = authenticated_client(password, make_client)
    body = {"title": "fixture", "slug": "fixture", **changes}
    response = client.post("/api/admin/posts", headers=mutation_headers(csrf), json=body)

    assert response.status_code == 422
    assert response.json() == {"detail": detail}
    assert response.headers["Cache-Control"] == "no-store"


def test_create_read_edit_same_body_and_hard_delete(configured_app, make_client):
    password, _, _ = configured_app
    client, csrf = authenticated_client(password, make_client)
    headers = mutation_headers(csrf)
    created = client.post("/api/admin/timeline", headers=headers, json={"body_markdown": "first"})
    assert created.status_code == 201
    entry = created.json()
    assert entry["body_markdown"] == "first"
    assert entry["html"] == "<p>first</p>\n"
    assert entry["edited_at"] is None
    assert entry["created_zone"] in {"EST", "EDT"}
    assert entry["edited_zone"] is None
    assert set(entry) == {
        "id",
        "body_markdown",
        "html",
        "created_at",
        "created_zone",
        "edited_at",
        "edited_zone",
        "media",
    }
    assert entry["media"] == []

    read = client.get(f"/api/admin/timeline/{entry['id']}")
    assert read.json() == entry
    unchanged = client.patch(
        f"/api/admin/timeline/{entry['id']}", headers=headers, json={"body_markdown": "first"}
    ).json()
    assert unchanged["edited_at"] is None
    edited = client.patch(
        f"/api/admin/timeline/{entry['id']}", headers=headers, json={"body_markdown": "second"}
    ).json()
    assert edited["body_markdown"] == "second"
    assert edited["edited_at"] is not None
    assert edited["created_zone"] in {"EST", "EDT"}
    assert edited["edited_zone"] in {"EST", "EDT"}

    assert client.delete(f"/api/admin/timeline/{entry['id']}", headers=headers).status_code == 204
    assert client.get(f"/api/admin/timeline/{entry['id']}").status_code == 404
    assert client.delete(f"/api/admin/timeline/{entry['id']}", headers=headers).status_code == 404


@pytest.mark.parametrize(
    "body",
    ["", " \n\t", "x" * 10_001, "[unsafe](javascript:alert(1))"],
)
def test_timeline_body_validation_has_no_partial_write(configured_app, body, make_client):
    password, _, timeline_store = configured_app
    client, csrf = authenticated_client(password, make_client)
    response = client.post(
        "/api/admin/timeline", headers=mutation_headers(csrf), json={"body_markdown": body}
    )
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid timeline entry"}
    assert timeline_store.list(None, 20) == []


def test_timeline_limit_counts_unicode_code_points(configured_app, make_client):
    password, _, _ = configured_app
    client, csrf = authenticated_client(password, make_client)
    body = "\U0001f642" * 10_000
    accepted = client.post(
        "/api/admin/timeline", headers=mutation_headers(csrf), json={"body_markdown": body}
    )
    rejected = client.post(
        "/api/admin/timeline", headers=mutation_headers(csrf), json={"body_markdown": body + "x"}
    )
    assert accepted.status_code == 201
    assert rejected.status_code == 422


def test_admin_schema_errors_are_generic_and_no_store(configured_app, make_client):
    password, _, _ = configured_app
    client, csrf = authenticated_client(password, make_client)
    cases = [
        client.post(
            "/api/admin/login",
            headers={"Origin": "http://127.0.0.1", "Content-Type": "application/json"},
            content=b"{",
        ),
        client.post(
            "/api/admin/timeline",
            headers=mutation_headers(csrf),
            json={"body_markdown": "ok", "created_at": "not accepted"},
        ),
        client.get("/api/admin/timeline/not-an-id"),
    ]
    for response in cases:
        assert response.status_code == 422
        assert response.json() == {"detail": "invalid request"}
        assert response.headers["Cache-Control"] == "no-store"


def rate_identity(ip: str | None = None, key: bytes = b"r" * 32) -> RateIdentity:
    headers = [] if ip is None else [(b"x-real-ip", ip.encode())]
    return RateIdentity.from_headers(key, headers)


def edge_headers(client_ip: str) -> dict[str, str]:
    # What Railway's edge sends: XFF ends in a CDN node many visitors share; X-Real-IP is the client.
    return {"Origin": "http://127.0.0.1", "X-Forwarded-For": f"{client_ip}, 198.51.100.200", "X-Real-IP": client_ip}


def test_clients_behind_one_cdn_node_get_separate_ip_buckets(configured_app, make_client):
    password, _, _ = configured_app
    client = make_client(base_url="http://127.0.0.1")
    for _ in range(5):
        response = client.post(
            "/api/admin/login", headers=edge_headers("203.0.113.1"), json={"password": password + secrets.token_hex(2)}
        )
        assert response.status_code == 401
    limited = client.post(
        "/api/admin/login", headers=edge_headers("203.0.113.1"), json={"password": password + secrets.token_hex(2)}
    )
    assert limited.status_code == 429
    assert limited.headers["Retry-After"].isdigit()
    assert 1 <= int(limited.headers["Retry-After"]) <= 15 * 60
    other = client.post("/api/admin/login", headers=edge_headers("203.0.113.2"), json={"password": password})
    assert other.status_code == 204, "a second client behind the same CDN node must not share the first one's lockout"


def test_one_ipv6_64_shares_one_ip_bucket(configured_app, make_client):
    password, _, _ = configured_app
    client = make_client(base_url="http://127.0.0.1")
    for host in range(1, 6):
        response = client.post(
            "/api/admin/login", headers=edge_headers(f"2001:db8:1:2::{host:x}"), json={"password": password + secrets.token_hex(2)}
        )
        assert response.status_code == 401
    limited = client.post(
        "/api/admin/login", headers=edge_headers("2001:db8:1:2::1e"), json={"password": password + secrets.token_hex(2)}
    )
    assert limited.status_code == 429, "a new address in the same /64 must share the /64's ip bucket"
    other = client.post("/api/admin/login", headers=edge_headers("2001:db8:1:3::1"), json={"password": password})
    assert other.status_code == 204, "a different /64 has its own ip bucket"


def test_repeated_real_ip_fields_skip_only_ip():
    identity = RateIdentity.from_headers(
        b"r" * 32,
        [(b"x-forwarded-for", b"192.0.2.1, 198.51.100.200"), (b"x-real-ip", b"192.0.2.1"), (b"X-Real-IP", b"2001:db8::1")],
    )
    assert identity.ip is None


@pytest.mark.parametrize(
    ("value", "canonical"),
    [
        ("192.0.2.1", "192.0.2.1"),
        (" 2001:0db8:0:0::1 ", "2001:db8::1"),
    ],
)
def test_real_ip_is_canonical(value, canonical):
    assert rate_identity(value).ip == rate_identity(canonical).ip


@pytest.mark.parametrize("value", [None, "", "unknown", '"192.0.2.1"', "192.0.2.1:80", "[2001:db8::1]", "fe80::1%eth0", "192.0.2.1\x00"])
def test_missing_or_malformed_real_ip_skips_only_ip(value):
    identity = rate_identity(value)
    assert identity.ip is None
    assert [bucket_type for bucket_type, _key, _limit in identity.buckets()] == ["account", "global"]


def test_successful_login_clears_ip_but_not_global(configured_app, make_client):
    password, auth_store, _ = configured_app
    identity = rate_identity("198.51.100.8")
    for _ in range(4):
        assert auth_store.record_failure(identity) is None
    client = make_client(base_url="http://127.0.0.1")
    response = client.post(
        "/api/admin/login",
        headers={"Origin": "http://127.0.0.1", "X-Real-IP": "198.51.100.8"},
        json={"password": password},
    )
    assert response.status_code == 204
    with auth_store.engine.connect() as connection:
        remaining = connection.execute(select(admin_login_failures)).mappings().all()
    assert [row["bucket_type"] for row in remaining] == ["global"]


def test_rotating_ips_do_not_lock_out_another_ip(configured_app, make_client):
    password, auth_store, _ = configured_app
    for index in range(6):
        for _ in range(5):
            assert auth_store.record_failure(rate_identity(f"198.51.100.{index + 1}")) is None
    assert auth_store.retry_after(rate_identity("198.51.100.1")) is not None
    assert auth_store.retry_after(rate_identity("203.0.113.1")) is None
    client = make_client(base_url="http://127.0.0.1")
    response = client.post(
        "/api/admin/login",
        headers={"Origin": "http://127.0.0.1", "X-Real-IP": "203.0.113.1"},
        json={"password": password},
    )
    assert response.status_code == 204


def _fill_global_bucket(auth_store, identity):
    with auth_store.engine.begin() as connection:
        connection.execute(delete(admin_login_failures).where(admin_login_failures.c.bucket_type == "global"))
        connection.execute(
            admin_login_failures.insert().values(
                bucket_key=identity.global_,
                bucket_type="global",
                window_start=datetime.now(timezone.utc),
                failure_count=GLOBAL_FAILURE_LIMIT,
            )
        )


def test_global_limit_is_persistent_across_rotating_ips(configured_app, database_url):
    _, auth_store, _ = configured_app
    _fill_global_bucket(auth_store, rate_identity("198.51.100.1"))
    retry = auth_store.retry_after(rate_identity("203.0.113.1"))
    assert isinstance(retry, int)
    assert retry > 0
    restarted = AuthStore(database_url)
    try:
        assert restarted.retry_after(rate_identity("203.0.113.2")) is not None
    finally:
        restarted.close()


def test_no_ip_login_keeps_the_old_account_limit(configured_app, make_client):
    password, auth_store, _ = configured_app
    client = make_client(base_url="http://127.0.0.1")
    for _ in range(30):
        response = client.post("/api/admin/login", headers={"Origin": "http://127.0.0.1"}, json={"password": password + "x"})
        assert response.status_code == 401
    limited = client.post("/api/admin/login", headers={"Origin": "http://127.0.0.1"}, json={"password": password + "x"})
    assert limited.status_code == 429, "a request without an IP must keep the account limit of 30"
    assert auth_store.retry_after(rate_identity("203.0.113.1")) is None
    with auth_store.engine.begin() as connection:
        connection.execute(
            admin_login_failures.update()
            .where(admin_login_failures.c.bucket_type == "account")
            .values(failure_count=29)
        )
    response = client.post("/api/admin/login", headers={"Origin": "http://127.0.0.1"}, json={"password": password})
    assert response.status_code == 204
    with auth_store.engine.connect() as connection:
        remaining = connection.execute(select(admin_login_failures)).mappings().all()
    assert [(row["bucket_type"], row["failure_count"]) for row in remaining] == [("global", 30)]


def test_no_ip_login_keeps_the_old_global_limit(configured_app):
    _, auth_store, _ = configured_app
    for index in range(60):
        for _ in range(IP_FAILURE_LIMIT):
            assert auth_store.record_failure(rate_identity(f"198.51.{index}.1")) is None
    assert auth_store.retry_after(rate_identity()) is not None, "a request without an IP must keep the global limit of 300"
    assert auth_store.record_failure(rate_identity()) is not None
    assert auth_store.retry_after(rate_identity("203.0.113.1")) is None
    with auth_store.engine.connect() as connection:
        types = connection.execute(select(admin_login_failures.c.bucket_type).distinct()).scalars().all()
    assert "account" not in types


def test_retry_after_uses_latest_expiry_from_all_hit_buckets(configured_app):
    _, auth_store, _ = configured_app
    identity = rate_identity("198.51.100.12")
    now = datetime.now(timezone.utc)
    with auth_store.engine.begin() as connection:
        connection.execute(delete(admin_login_failures))
        connection.execute(
            admin_login_failures.insert(),
            [
                {
                    "bucket_key": identity.ip,
                    "bucket_type": "ip",
                    "window_start": now - timedelta(minutes=14),
                    "failure_count": 5,
                },
                {
                    "bucket_key": identity.global_,
                    "bucket_type": "global",
                    "window_start": now - timedelta(minutes=1),
                    "failure_count": GLOBAL_FAILURE_LIMIT,
                },
            ],
        )
    retry = auth_store.retry_after(identity)
    assert retry is not None
    assert 13 * 60 <= retry <= 14 * 60 + 1


def test_no_raw_identity_is_persisted(configured_app):
    _, auth_store, _ = configured_app
    raw_ip = "198.51.100.77"
    auth_store.record_failure(rate_identity(raw_ip))
    with auth_store.engine.connect() as connection:
        rows = connection.execute(select(admin_login_failures)).mappings().all()
    assert {row["bucket_type"] for row in rows} == {"ip", "global"}
    assert all(len(row["bucket_key"]) == 32 for row in rows)
    assert raw_ip.encode() not in b"".join(row["bucket_key"] for row in rows)


def test_different_environment_keys_produce_different_buckets():
    assert rate_identity("192.0.2.1", b"a" * 32) != rate_identity("192.0.2.1", b"b" * 32)


def test_duplicate_session_token_rolls_back_without_replacing_existing(configured_app, monkeypatch):
    _, auth_store, _ = configured_app
    generated = secrets.token_urlsafe(32)
    monkeypatch.setattr("auth.secrets.token_urlsafe", lambda _size: generated)
    auth_store.create_session(os.environ["ADMIN_PASSWORD_HASH"], rate_identity("198.51.100.31"))
    with pytest.raises(IntegrityError):
        auth_store.create_session(os.environ["ADMIN_PASSWORD_HASH"], rate_identity("198.51.100.32"))
    with auth_store.engine.connect() as connection:
        assert len(connection.execute(select(admin_sessions)).all()) == 1


def test_concurrent_session_creation_uses_unique_tokens(configured_app):
    _, auth_store, _ = configured_app
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        sessions = list(executor.map(
            lambda index: auth_store.create_session(
                os.environ["ADMIN_PASSWORD_HASH"], rate_identity(f"198.51.100.{40 + index}")
            ),
            range(4),
        ))
    assert len({token for token, _session in sessions}) == 4
    with auth_store.engine.connect() as connection:
        assert len(connection.execute(select(admin_sessions)).all()) == 4


def test_session_publish_failure_rolls_back_failure_clear(configured_app):
    _, auth_store, _ = configured_app
    identity = rate_identity("198.51.100.30")
    assert auth_store.record_failure(identity) is None

    def fail_session_insert(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("INSERT INTO ADMIN_SESSIONS"):
            raise RuntimeError("forced database failure")

    event.listen(auth_store.engine, "before_cursor_execute", fail_session_insert)
    try:
        with pytest.raises(RuntimeError, match="forced database failure"):
            auth_store.create_session(os.environ["ADMIN_PASSWORD_HASH"], identity)
    finally:
        event.remove(auth_store.engine, "before_cursor_execute", fail_session_insert)
    with auth_store.engine.connect() as connection:
        failures = connection.execute(select(admin_login_failures)).all()
        sessions = connection.execute(select(admin_sessions)).all()
    assert len(failures) == 2
    assert sessions == []


def _seed_stale_and_live_rows(auth_store):
    now = datetime.now(timezone.utc)
    live_ip = rate_identity("198.51.100.41")
    stale_ip = rate_identity("198.51.100.42")
    with auth_store.engine.begin() as connection:
        connection.execute(
            admin_sessions.insert(),
            [
                {
                    "token_digest": b"e" * 32,
                    "csrf_digest": b"e" * 32,
                    "expires_at": now - timedelta(minutes=1),
                    "password_hash_identity": b"e" * 32,
                },
                {
                    "token_digest": b"l" * 32,
                    "csrf_digest": b"l" * 32,
                    "expires_at": now + timedelta(hours=1),
                    "password_hash_identity": b"l" * 32,
                },
            ],
        )
        connection.execute(
            admin_login_failures.insert(),
            [
                {"bucket_key": stale_ip.ip, "bucket_type": "ip", "window_start": now - timedelta(minutes=16), "failure_count": 3},
                {"bucket_key": live_ip.ip, "bucket_type": "ip", "window_start": now - timedelta(minutes=5), "failure_count": IP_FAILURE_LIMIT},
                {"bucket_key": live_ip.global_, "bucket_type": "global", "window_start": now - timedelta(minutes=5), "failure_count": 7},
            ],
        )
    return live_ip, stale_ip


def _remaining_rows(auth_store):
    with auth_store.engine.connect() as connection:
        sessions = set(connection.execute(select(admin_sessions.c.token_digest)).scalars())
        failures = {
            (row["bucket_key"], row["bucket_type"]): row["failure_count"]
            for row in connection.execute(select(admin_login_failures)).mappings()
        }
    return sessions, failures


def test_record_failure_deletes_only_expired_sessions_and_ended_windows(configured_app):
    _, auth_store, _ = configured_app
    live_ip, stale_ip = _seed_stale_and_live_rows(auth_store)
    other = rate_identity("198.51.100.43")
    assert auth_store.record_failure(other) is None
    sessions, failures = _remaining_rows(auth_store)
    assert sessions == {b"l" * 32}
    assert failures == {
        (live_ip.ip, "ip"): IP_FAILURE_LIMIT,
        (live_ip.global_, "global"): 8,
        (other.ip, "ip"): 1,
    }
    assert (stale_ip.ip, "ip") not in failures
    assert auth_store.retry_after(live_ip) is not None, "the in-window IP limit must still hold"
    assert auth_store.record_failure(live_ip) is not None
    assert auth_store.retry_after(stale_ip) is None


def test_create_session_deletes_only_expired_sessions_and_ended_windows(configured_app):
    _, auth_store, _ = configured_app
    live_ip, stale_ip = _seed_stale_and_live_rows(auth_store)
    token, _session = auth_store.create_session(os.environ["ADMIN_PASSWORD_HASH"], rate_identity("198.51.100.44"))
    sessions, failures = _remaining_rows(auth_store)
    assert sessions == {b"l" * 32, token_digest(token)}
    # The successful login gives back one global reservation.
    assert failures == {(live_ip.ip, "ip"): IP_FAILURE_LIMIT, (live_ip.global_, "global"): 6}
    assert auth_store.retry_after(live_ip) is not None


def test_cleanup_removes_a_bounded_batch_per_call(configured_app):
    _, auth_store, _ = configured_app
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    with auth_store.engine.begin() as connection:
        connection.execute(
            admin_sessions.insert(),
            [
                {"token_digest": index.to_bytes(32, "big"), "csrf_digest": b"c" * 32, "expires_at": old, "password_hash_identity": b"p" * 32}
                for index in range(CLEANUP_BATCH + 50)
            ],
        )
        connection.execute(
            admin_login_failures.insert(),
            [
                {"bucket_key": index.to_bytes(32, "big"), "bucket_type": "ip", "window_start": old, "failure_count": 1}
                for index in range(CLEANUP_BATCH + 50)
            ],
        )
    identity = rate_identity("198.51.100.45")
    assert auth_store.record_failure(identity) is None
    sessions, failures = _remaining_rows(auth_store)
    assert len(sessions) == 50
    assert len(failures) == 50 + 2  # the new ip and global rows
    assert auth_store.record_failure(identity) is None
    sessions, failures = _remaining_rows(auth_store)
    assert sessions == set()
    assert set(failures) == {(identity.ip, "ip"), (identity.global_, "global")}


def test_concurrent_failures_cannot_exceed_ip_allowance(configured_app):
    _, auth_store, _ = configured_app
    identity = rate_identity("198.51.100.20")
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(lambda _: auth_store.record_failure(identity), range(10)))
    assert sum(result is None for result in results) == 5
    assert sum(isinstance(result, int) for result in results) == 5


def _wrong_login(make_client, ip):
    client = make_client(base_url="http://127.0.0.1")
    return client.post(
        "/api/admin/login",
        headers={"Origin": "http://127.0.0.1", "X-Real-IP": ip},
        json={"password": "wrong"},
    )


def test_parallel_wrong_logins_reach_verify_at_most_ip_limit(configured_app, make_client, monkeypatch):
    calls = []

    def slow_verify(_password, _hash):
        calls.append(1)
        time.sleep(0.3)
        return False

    monkeypatch.setattr(app, "verify_password", slow_verify)
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        responses = list(executor.map(lambda _: _wrong_login(make_client, "198.51.100.50"), range(10)))
    assert len(calls) <= 5, f"{len(calls)} parallel guesses reached argon2 verify"
    assert sorted(response.status_code for response in responses) == [401] * 5 + [429] * 5


def test_login_verify_concurrency_is_bounded(configured_app, make_client, monkeypatch):
    lock = threading.Lock()
    active = []
    peak = []

    def slow_verify(_password, _hash):
        with lock:
            active.append(1)
            peak.append(len(active))
        time.sleep(0.2)
        with lock:
            active.pop()
        return False

    monkeypatch.setattr(app, "verify_password", slow_verify)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        responses = list(executor.map(lambda index: _wrong_login(make_client, f"198.51.100.{60 + index}"), range(6)))
    assert max(peak) <= 2, f"{max(peak)} argon2 verifies ran at once"
    assert [response.status_code for response in responses] == [401] * 6
    assert app.LOGIN_VERIFY_CONCURRENCY == 2


def test_login_fails_closed_when_verify_slots_are_busy(configured_app, make_client, monkeypatch):
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    # raising=False so the unchanged base still reaches the status assertion
    monkeypatch.setattr(app, "_LOGIN_VERIFY_SLOTS", slots, raising=False)
    monkeypatch.setattr(app, "LOGIN_VERIFY_WAIT_SECONDS", 0.05, raising=False)
    response = _wrong_login(make_client, "198.51.100.70")
    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"


def test_busy_verify_slot_timeouts_do_not_count_as_failures(configured_app, make_client, monkeypatch):
    password, auth_store, _ = configured_app
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(app, "_LOGIN_VERIFY_SLOTS", slots)
    monkeypatch.setattr(app, "LOGIN_VERIFY_WAIT_SECONDS", 0.01)
    client = make_client(base_url="http://127.0.0.1")

    def attempt(value):
        return client.post(
            "/api/admin/login",
            headers={"Origin": "http://127.0.0.1", "X-Real-IP": "198.51.100.90"},
            json={"password": value},
        )

    busy = [attempt(password) for _ in range(IP_FAILURE_LIMIT)]
    assert [(response.status_code, response.headers.get("retry-after")) for response in busy] == [(429, "1")] * IP_FAILURE_LIMIT
    with auth_store.engine.connect() as connection:
        assert connection.execute(select(admin_login_failures)).mappings().all() == []
    slots.release()

    # A real wrong password still counts once verify runs.
    assert attempt("wrong").status_code == 401
    with auth_store.engine.connect() as connection:
        rows = connection.execute(select(admin_login_failures)).mappings().all()
    assert sorted((row["bucket_type"], row["failure_count"]) for row in rows) == [("global", 1), ("ip", 1)]

    assert attempt(password).status_code == 204


def test_slot_timeout_refund_keeps_earlier_failures(configured_app, make_client, monkeypatch):
    for _ in range(IP_FAILURE_LIMIT - 1):
        assert _wrong_login(make_client, "198.51.100.91").status_code == 401
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(app, "_LOGIN_VERIFY_SLOTS", slots)
    monkeypatch.setattr(app, "LOGIN_VERIFY_WAIT_SECONDS", 0.01)
    for _ in range(3):
        assert _wrong_login(make_client, "198.51.100.91").status_code == 429
    slots.release()
    # The fifth real failure is still allowed to verify, and then the IP is locked.
    assert _wrong_login(make_client, "198.51.100.91").status_code == 401
    limited = _wrong_login(make_client, "198.51.100.91")
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 1


def _failure_counts(auth_store):
    with auth_store.engine.connect() as connection:
        rows = connection.execute(select(admin_login_failures)).mappings().all()
    return sorted((row["bucket_type"], row["failure_count"]) for row in rows)


def test_refund_after_window_rollover_keeps_the_newer_failure(configured_app):
    _, auth_store, _ = configured_app
    identity = rate_identity("198.51.100.92")
    reservation = auth_store.reserve_failure(identity)
    assert reservation.retry_after is None
    with auth_store.engine.begin() as connection:
        connection.execute(update(admin_login_failures).values(window_start=datetime.now(timezone.utc) - timedelta(minutes=16)))
    assert auth_store.record_failure(identity) is None  # a real failure in a new window
    auth_store.refund_failure(reservation)
    assert _failure_counts(auth_store) == [("global", 1), ("ip", 1)]


def test_refund_after_success_cleared_the_rows_keeps_the_newer_failure(configured_app):
    _, auth_store, _ = configured_app
    identity = rate_identity("198.51.100.93")
    reservation = auth_store.reserve_failure(identity)
    auth_store.create_session("hash", identity)  # clears ip, gives back the global reservation
    assert _failure_counts(auth_store) == []
    time.sleep(0.01)  # the next window must start at a later now()
    assert auth_store.record_failure(identity) is None
    auth_store.refund_failure(reservation)
    assert _failure_counts(auth_store) == [("global", 1), ("ip", 1)]


def test_refund_gives_back_one_failure_in_each_bucket(configured_app):
    _, auth_store, _ = configured_app
    for identity in (rate_identity("198.51.100.94"), rate_identity()):
        with auth_store.engine.begin() as connection:
            connection.execute(delete(admin_login_failures))
        for _ in range(2):
            assert auth_store.record_failure(identity) is None
        before = _failure_counts(auth_store)
        reservation = auth_store.reserve_failure(identity)
        assert len(reservation.counted) == 2
        auth_store.refund_failure(reservation)
        assert _failure_counts(auth_store) == before
    assert before == [("account", 2), ("global", 2)]  # the no-IP case


def test_correct_login_after_wrong_ones_clears_reservations(configured_app, make_client):
    password, auth_store, _ = configured_app
    for _ in range(4):
        assert _wrong_login(make_client, "198.51.100.80").status_code == 401
    client = make_client(base_url="http://127.0.0.1")
    response = client.post(
        "/api/admin/login",
        headers={"Origin": "http://127.0.0.1", "X-Real-IP": "198.51.100.80"},
        json={"password": password},
    )
    assert response.status_code == 204
    with auth_store.engine.connect() as connection:
        remaining = connection.execute(select(admin_login_failures)).mappings().all()
    assert [(row["bucket_type"], row["failure_count"]) for row in remaining] == [("global", 4)]


def test_overview_counts_every_entry_and_needs_a_session(configured_app, make_client):
    password, _, store = configured_app
    anonymous = make_client(base_url="http://127.0.0.1")
    assert anonymous.get("/api/admin/overview").status_code == 401
    client, _ = authenticated_client(password, make_client)
    assert client.get("/api/admin/overview").json() == {"entry_count": 0}
    ids = [store.create(f"fixture {n}")["id"] for n in range(23)]  # more than one 20-entry page
    store.delete(ids[0])
    response = client.get("/api/admin/overview")
    assert response.json() == {"entry_count": 22}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("operation", ["create", "get", "update", "delete", "count"])
def test_timeline_storage_failures_are_safe_503(configured_app, monkeypatch, operation, make_client):
    password, _, _ = configured_app
    client, csrf = authenticated_client(password, make_client)

    class BrokenTimeline:
        def __getattr__(self, name):
            if name == operation:
                def fail(*_args):
                    raise RuntimeError("internal database detail")
                return fail
            raise AttributeError(name)

    monkeypatch.setattr(app, "timeline_store", BrokenTimeline())
    method, path, body = {
        "create": ("post", "/api/admin/timeline", {"body_markdown": "fixture"}),
        "get": ("get", "/api/admin/timeline/1", None),
        "update": ("patch", "/api/admin/timeline/1", {"body_markdown": "fixture"}),
        "delete": ("delete", "/api/admin/timeline/1", None),
        "count": ("get", "/api/admin/overview", None),
    }[operation]
    response = client.request(method, path, headers=mutation_headers(csrf), json=body)
    assert response.status_code == 503
    assert response.json() == {"detail": "admin unavailable"}
    assert "database" not in response.text


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_timeline_publish_transaction_rolls_back_on_database_failure(configured_app, operation):
    _, _, store = configured_app
    original = store.create("original")
    statement_prefix = {"create": "INSERT", "update": "UPDATE", "delete": "DELETE"}[operation]

    def fail_statement(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith(statement_prefix):
            raise RuntimeError("forced database failure")

    event.listen(store.engine, "before_cursor_execute", fail_statement)
    try:
        with pytest.raises(RuntimeError, match="forced database failure"):
            if operation == "create":
                store.create("new")
            elif operation == "update":
                store.update(original["id"], "changed")
            else:
                store.delete(original["id"])
    finally:
        event.remove(store.engine, "before_cursor_execute", fail_statement)

    rows = store.list(None, 20)
    assert [(row["id"], row["body_markdown"]) for row in rows] == [(original["id"], "original")]


def test_concurrent_duplicate_edit_is_serialized(configured_app):
    _, _, store = configured_app
    original = store.create("original")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: store.update(original["id"], "same replacement"), range(2)))
    assert all(row["body_markdown"] == "same replacement" for row in results)
    assert results[0]["edited_at"] == results[1]["edited_at"]
    assert store.get(original["id"])["body_markdown"] == "same replacement"


def test_login_and_body_values_are_absent_from_logs(configured_app, caplog, make_client):
    password, _, _ = configured_app
    marker = secrets.token_urlsafe(24)
    client = make_client(base_url="http://127.0.0.1")
    with caplog.at_level(logging.INFO):
        login(client, password + marker)
    assert password not in caplog.text
    assert marker not in caplog.text


def test_hash_password_command_uses_no_echo_confirmation(monkeypatch, capsys):
    value = secrets.token_urlsafe(18)
    prompts = []

    def fake_getpass(prompt, stream):
        prompts.append((prompt, stream))
        return value

    monkeypatch.setattr("auth.sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("auth.getpass.getpass", fake_getpass)
    assert main(["hash-password"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("$argon2id$")
    assert value not in captured.out + captured.err
    assert len(prompts) == 2
    assert all(stream is not None for _, stream in prompts)


def test_hash_password_command_rejects_noninteractive_input():
    marker = secrets.token_urlsafe(18)
    result = subprocess.run(
        [sys.executable, "-m", "auth", "hash-password"],
        input=marker,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "password input requires an interactive terminal\n"
    assert marker not in result.stdout + result.stderr


def test_hash_password_command_rejects_mismatch_without_output(monkeypatch, capsys):
    values = iter((secrets.token_urlsafe(18), secrets.token_urlsafe(18)))
    monkeypatch.setattr("auth.sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("auth.getpass.getpass", lambda *_args, **_kwargs: next(values))
    assert main(["hash-password"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "passwords do not match\n"


def test_auth_schema_has_expected_primary_keys_and_indexes(database_url):
    inspector = inspect(AuthStore(database_url).engine)
    try:
        assert inspector.get_pk_constraint("admin_sessions")["constrained_columns"] == ["token_digest"]
        assert inspector.get_pk_constraint("admin_login_failures")["constrained_columns"] == ["bucket_key", "bucket_type"]
        assert inspector.get_indexes("admin_login_failures") == []
        with inspector.bind.begin() as connection:
            connection.execute(text("SET LOCAL enable_seqscan = off"))
            failure_plan = "\n".join(
                row[0]
                for row in connection.execute(text(
                    "EXPLAIN SELECT * FROM admin_login_failures "
                    "WHERE bucket_key = decode(repeat('00', 32), 'hex') AND bucket_type = 'ip'"
                ))
            )
            session_plan = "\n".join(
                row[0]
                for row in connection.execute(text(
                    "EXPLAIN SELECT * FROM admin_sessions WHERE token_digest = decode(repeat('00', 32), 'hex')"
                ))
            )
        assert "admin_login_failures_pkey" in failure_plan
        assert "admin_sessions_pkey" in session_plan
    finally:
        inspector.bind.dispose()


def test_oversized_login_body_is_refused_before_rate_limit_or_argon2(configured_app, make_client, monkeypatch):
    _, auth_store, _ = configured_app
    reached = []
    monkeypatch.setattr(auth_store, "reserve_failure", lambda *_args: reached.append("reserve_failure"))
    monkeypatch.setattr(app, "verify_password", lambda *_args: reached.append("verify_password"))
    response = make_client(base_url="http://127.0.0.1").post(
        "/api/admin/login", headers={"Origin": "http://127.0.0.1"}, json={"password": "x" * 5000}
    )
    assert (response.status_code, response.json()) == (413, {"detail": "request too large"})
    assert reached == []


def _send_large_body(method: str, path: str, origin: bytes) -> tuple[int, int]:
    """Send `method path` with an 8 MiB chunked body; return the status and the receive() count."""
    reads = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"origin", origin),
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 80),
    }
    messages = []

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"x" * 1024 * 1024, "more_body": len(reads) < 8}

    async def send(message):
        messages.append(message)

    asyncio.run(app.app(scope, receive, send))
    return messages[0]["status"], len(reads)


@pytest.fixture
def admin_env(monkeypatch, admin_password):
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", admin_password[1])
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)


@pytest.mark.parametrize("path", ["/api/admin/profile", "/api/admin/timeline/1"])
def test_unauthenticated_patch_is_refused_without_reading_the_body(admin_env, path):
    assert _send_large_body("PATCH", path, b"http://127.0.0.1") == (401, 0)


def test_login_with_wrong_origin_is_refused_without_reading_the_body(admin_env):
    assert _send_large_body("POST", "/api/admin/login", b"https://evil.example") == (403, 0)


@pytest.mark.parametrize("headers", [{}, {"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"}])
def test_login_requires_json_content_type(configured_app, make_client, monkeypatch, headers):
    password, auth_store, _ = configured_app
    reached = []
    monkeypatch.setattr(auth_store, "reserve_failure", lambda *_args: reached.append("reserve_failure"))
    response = make_client(base_url="http://127.0.0.1").post(
        "/api/admin/login",
        headers={"Origin": "http://127.0.0.1", **headers},
        content=json.dumps({"password": password}).encode(),
    )
    assert response.status_code == 415, "a non-JSON login must not log in"
    assert response.json() == {"detail": "application/json required"}
    assert reached == []

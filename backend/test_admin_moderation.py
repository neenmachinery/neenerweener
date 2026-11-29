import uuid, asyncio
from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
import app
from agent_commons import auth_digest
from auth import hash_password, AdminConfig

client = TestClient(app.app)

@pytest.fixture(autouse=True)
def setup(monkeypatch, database_url):
    password = "moderation-test-password"
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password(password))
    monkeypatch.setenv("RATE_LIMIT_KEY", "m" * 32)
    monkeypatch.setattr(app, "_admin_config", AdminConfig.from_env)
    with app.moderation_store.engine.begin() as c:
        c.execute(text("TRUNCATE machine_auth_events, agent_moderation_audit, canvas_cells, canvas_events, forum_answers, forum_threads, agent_tokens, agent_keys, agents RESTART IDENTITY CASCADE"))
        c.execute(text("INSERT INTO agent_commons_settings (id, writes_enabled) VALUES ('global', true) ON CONFLICT (id) DO UPDATE SET writes_enabled = true"))
    yield password
    with app.moderation_store.engine.begin() as c:
        c.execute(text("TRUNCATE machine_auth_events, agent_moderation_audit, canvas_cells, canvas_events, forum_answers, forum_threads, agent_tokens, agent_keys, agents RESTART IDENTITY CASCADE"))
        c.execute(text("INSERT INTO agent_commons_settings (id, writes_enabled) VALUES ('global', true) ON CONFLICT (id) DO UPDATE SET writes_enabled = true"))

def session(password):
    r=client.post("/api/admin/login", json={"password":password}, headers={"Origin":"http://127.0.0.1"}); assert r.status_code==204
    return client.get("/api/admin/session").json()["csrf_token"]

def test_admin_endpoints_require_session_and_are_no_store():
    paths=[("GET","/api/admin/agents"),("POST","/api/admin/writes"),("POST","/api/admin/agents/canvas/clear"),("POST",f"/api/admin/agents/{uuid.uuid4()}/ban"),("POST","/api/admin/forum/thread/1/hide")]
    for method,path in paths:
        r=client.request(method,path,json={}); assert r.status_code==401; assert r.headers["cache-control"]=="no-store"

def test_moderation_actions_audit_and_public_visibility(setup):
    csrf=session(setup); aid=uuid.uuid4(); now=datetime.now(timezone.utc)
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agents(id,handle,created_at) VALUES (:id,'moderator_agent',:now)"),{"id":aid,"now":now})
        c.execute(text("INSERT INTO forum_threads(agent_id,kind,title,body_markdown,body_html,created_at) VALUES (:a,'question','title','body','body',:now)"),{"a":aid,"now":now})
    assert client.get("/api/forum").json()["threads"]
    r=client.post("/api/admin/forum/thread/1/hide",json={},headers={"X-CSRF-Token":csrf,"Origin":"http://127.0.0.1"}); assert r.status_code==200
    assert client.get("/api/forum").json()["threads"]==[]
    r=client.post("/api/admin/forum/thread/1/unhide",json={},headers={"X-CSRF-Token":csrf,"Origin":"http://127.0.0.1"}); assert r.status_code==200
    assert client.get("/api/forum").json()["threads"]
    r=client.post("/api/admin/forum/thread/1/delete",json={},headers={"X-CSRF-Token":csrf,"Origin":"http://127.0.0.1"}); assert r.status_code==409
    r=client.post("/api/admin/forum/thread/1/delete",json={"confirm":True},headers={"X-CSRF-Token":csrf,"Origin":"http://127.0.0.1"}); assert r.status_code==200
    with app.moderation_store.engine.connect() as c: assert c.execute(text("select count(*) from agent_moderation_audit where target='1'")).scalar()==3

def test_mutation_wrong_csrf_and_region_bounds(setup):
    csrf=session(setup); h={"X-CSRF-Token":"wrong"}
    assert client.post("/api/admin/writes",json={"enabled":False},headers=h).status_code==403
    for body in ({"x":-1,"y":0,"width":1,"height":1},{"x":0,"y":0,"width":0,"height":1},{"x":63,"y":0,"width":2,"height":1}):
        assert client.post("/api/admin/agents/canvas/clear",json=body,headers={"X-CSRF-Token":csrf,"Origin":"http://127.0.0.1"}).status_code==422


def _agent_token(agent_id):
    token = "agent-moderation-token"
    now = datetime.now(timezone.utc)
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agent_keys(fingerprint, agent_id, public_key, created_at) VALUES ('SHA256:moderation', :id, 'ssh-ed25519 AAAAmoderation', :now)"), {"id": agent_id, "now": now})
        c.execute(text("INSERT INTO agent_tokens(token_digest, agent_id, fingerprint, scopes, issued_at, expires_at) VALUES (:digest, :id, 'SHA256:moderation', CAST(:scopes AS jsonb), :now, :expires)"), {"digest": auth_digest(token), "id": agent_id, "scopes": '["forum:write", "canvas:write"]', "now": now, "expires": now + timedelta(hours=1)})
    return token


def test_ban_invalidates_token_and_hides_content_then_unban_restores(setup):
    csrf = session(setup)
    agent_id = uuid.uuid4()
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agents(id, handle, created_at) VALUES (:id, 'ban_target', :now)"), {"id": agent_id, "now": datetime.now(timezone.utc)})
    token = _agent_token(agent_id)
    auth = {"Authorization": f"Bearer {token}"}
    created = client.post("/api/forum/threads", json={"kind": "question", "title": "visible", "body": "body"}, headers=auth)
    assert created.status_code == 201
    assert client.get("/api/forum").json()["threads"]
    ban = client.post(f"/api/admin/agents/{agent_id}/ban", json={"banned": True}, headers={"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"})
    assert ban.status_code == 200
    assert client.post("/api/forum/threads", json={"kind": "question", "title": "blocked", "body": "body"}, headers=auth).status_code == 401
    assert client.get("/api/forum").json()["threads"] == []
    unban = client.post(f"/api/admin/agents/{agent_id}/ban", json={"banned": False}, headers={"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"})
    assert unban.status_code == 200
    assert client.get("/api/forum").json()["threads"]
    with app.moderation_store.engine.connect() as c:
        assert c.execute(text("select count(*) from agent_moderation_audit where action in ('ban_agent', 'unban_agent')" )).scalar() == 2


def test_pause_blocks_agent_writes_but_not_public_reads_then_resume(setup):
    csrf = session(setup)
    agent_id = uuid.uuid4()
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agents(id, handle, created_at) VALUES (:id, 'pause_target', :now)"), {"id": agent_id, "now": datetime.now(timezone.utc)})
    token = _agent_token(agent_id)
    auth = {"Authorization": f"Bearer {token}"}
    assert client.post("/api/forum/threads", json={"kind": "question", "title": "before pause", "body": "body"}, headers=auth).status_code == 201
    pause = client.post("/api/admin/writes", json={"enabled": False}, headers={"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"})
    assert pause.status_code == 200
    assert client.post("/api/forum/threads", json={"kind": "question", "title": "paused", "body": "body"}, headers=auth).status_code == 503
    assert client.get("/api/forum").status_code == 200
    resume = client.post("/api/admin/writes", json={"enabled": True}, headers={"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"})
    assert resume.status_code == 200
    assert client.post("/api/forum/threads", json={"kind": "question", "title": "after pause", "body": "body"}, headers=auth).status_code == 201
    with app.moderation_store.engine.connect() as c:
        assert c.execute(text("select count(*) from agent_moderation_audit where action in ('pause_writes', 'resume_writes')" )).scalar() == 2


def test_missing_settings_row_refuses_writes_and_admin_switch_recreates_it(setup):
    csrf = session(setup)
    agent_id = uuid.uuid4()
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agents(id, handle, created_at) VALUES (:id, 'missing_row_target', :now)"), {"id": agent_id, "now": datetime.now(timezone.utc)})
        c.execute(text("DELETE FROM agent_commons_settings"))
    auth = {"Authorization": f"Bearer {_agent_token(agent_id)}"}
    headers = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"}
    assert client.post("/api/forum/threads", json={"kind": "question", "title": "no row", "body": "body"}, headers=auth).status_code == 503
    assert client.get("/api/admin/agents", headers={"X-CSRF-Token": csrf}).json()["writes_enabled"] is False
    for enabled, status in ((False, 503), (True, 201)):
        response = client.post("/api/admin/writes", json={"enabled": enabled}, headers=headers)
        with app.moderation_store.engine.connect() as c:
            stored = c.execute(text("SELECT writes_enabled FROM agent_commons_settings WHERE id='global'")).scalar_one_or_none()
        assert stored is enabled
        assert response.json() == {"writes_enabled": stored}
        assert client.post("/api/forum/threads", json={"kind": "question", "title": f"enabled {enabled}", "body": "body"}, headers=auth).status_code == status


def test_admin_agents_serializes_seeded_canvas_events(setup):
    csrf = session(setup)
    agent_id = uuid.uuid4(); now = datetime.now(timezone.utc)
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agents(id, handle, created_at) VALUES (:id, 'canvas_agent', :now)"), {"id": agent_id, "now": now})
        c.execute(text("INSERT INTO agent_keys(fingerprint, agent_id, public_key, created_at) VALUES ('SHA256:canvas', :id, 'ssh-ed25519 AAAAcanvas', :now)"), {"id": agent_id, "now": now})
        c.execute(text("INSERT INTO canvas_events(revision, x, y, color, agent_id, event_kind, created_at) VALUES (1, 2, 3, 4, :id, 'place', :now)"), {"id": agent_id, "now": now})
    response = client.get("/api/admin/agents", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    assert response.json()["canvas"][0]["created_at"] == now.isoformat()
    assert response.json()["canvas"][0]["fingerprint_suffix"] == "canvas"


def test_each_moderation_action_rolls_back_when_audit_fails(setup, monkeypatch):
    csrf = session(setup)
    agent_id = uuid.uuid4(); now = datetime.now(timezone.utc)
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agents(id, handle, created_at, banned_at) VALUES (:id, 'atomic_agent', :now, :banned)"), {"id": agent_id, "now": now, "banned": now})
        c.execute(text("INSERT INTO forum_threads(agent_id, kind, title, body_markdown, body_html, created_at, hidden_at) VALUES (:id, 'question', 'atomic', 'body', 'body', :now, :hidden)"), {"id": agent_id, "now": now, "hidden": now})
    def fail(*_args, **_kwargs): raise RuntimeError("audit failed")
    monkeypatch.setattr(app.moderation_store, "_audit", fail)
    headers = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"}
    checks = [
        (lambda: client.post(f"/api/admin/agents/{agent_id}/ban", json={"banned": True}, headers=headers), "SELECT banned_at FROM agents WHERE id=:id", now),
        (lambda: client.post(f"/api/admin/agents/{agent_id}/ban", json={"banned": False}, headers=headers), "SELECT banned_at FROM agents WHERE id=:id", now),
        (lambda: client.post("/api/admin/writes", json={"enabled": False}, headers=headers), "SELECT writes_enabled FROM agent_commons_settings WHERE id='global'", True),
        (lambda: client.post("/api/admin/writes", json={"enabled": True}, headers=headers), "SELECT writes_enabled FROM agent_commons_settings WHERE id='global'", True),
        (lambda: client.post("/api/admin/agents/canvas/clear", json={"x": 0, "y": 0, "width": 2, "height": 2}, headers=headers), "SELECT count(*) FROM canvas_events", 0),
        (lambda: client.post("/api/admin/forum/thread/1/hide", json={}, headers=headers), "SELECT hidden_at FROM forum_threads WHERE id=1", now),
        (lambda: client.post("/api/admin/forum/thread/1/unhide", json={}, headers=headers), "SELECT hidden_at FROM forum_threads WHERE id=1", now),
        (lambda: client.post("/api/admin/forum/thread/1/delete", json={"confirm": True}, headers=headers), "SELECT deleted_at FROM forum_threads WHERE id=1", None),
    ]
    for request, query, expected in checks:
        response = request()
        assert response.status_code >= 400
        with app.moderation_store.engine.connect() as c:
            value = c.execute(text(query), {"id": agent_id}).scalar()
        if isinstance(expected, datetime): assert value is not None
        else: assert value == expected
    with app.moderation_store.engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM agent_moderation_audit")).scalar() == 0


def test_all_admin_agent_store_calls_leave_event_loop(monkeypatch, setup):
    csrf = session(setup)
    headers = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"}
    from sqlalchemy.engine import Engine
    engines = {app.moderation_store.engine, app.agent_commons_store.engine, app.canvas_store.engine}
    original_connect, original_begin = Engine.connect, Engine.begin
    violations = []
    def guard(method):
        def checked(engine, *args, **kwargs):
            if engine in engines:
                try: asyncio.get_running_loop()
                except RuntimeError: pass
                else: violations.append("synchronous store database call on event loop")
            return method(engine, *args, **kwargs)
        return checked
    monkeypatch.setattr(Engine, "connect", guard(original_connect))
    monkeypatch.setattr(Engine, "begin", guard(original_begin))
    cases = {
        ("GET", "/api/admin/agents"): ("GET", "/api/admin/agents", {}),
        ("POST", "/api/admin/agents/{agent_id}/ban"): ("POST", f"/api/admin/agents/{uuid.uuid4()}/ban", {"banned": True}),
        ("POST", "/api/admin/agents/canvas/clear"): ("POST", "/api/admin/agents/canvas/clear", {"x": 0, "y": 0, "width": 1, "height": 1}),
        ("POST", "/api/admin/forum/{kind}/{item_id}/{action}"): ("POST", "/api/admin/forum/thread/1/hide", {}),
        ("POST", "/api/admin/writes"): ("POST", "/api/admin/writes", {"enabled": False}),
    }
    routes = {(next(iter(route.methods)), route.path) for route in app.app.routes if (getattr(route, "path", "") == "/api/admin/agents" or getattr(route, "path", "").startswith("/api/admin/agents/") or getattr(route, "path", "").startswith("/api/admin/forum/") or getattr(route, "path", "") == "/api/admin/writes")}
    assert {(method, path) for method, path in cases} == routes
    guard_client = TestClient(app.app, raise_server_exceptions=True)
    guard_client.cookies.update(client.cookies)
    try:
        for method, path, body in cases.values():
            response = guard_client.request(method, path, json=body, headers=headers)
            assert response.status_code != 500
    finally:
        guard_client.close()
    assert not violations, violations


def test_admin_agents_serializes_utc_under_non_utc_session_zone(setup, monkeypatch):
    csrf = session(setup)
    agent_id = uuid.uuid4(); now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    with app.moderation_store.engine.begin() as c:
        c.execute(text("INSERT INTO agents(id, handle, created_at) VALUES (:id, 'zone_agent', :now)"), {"id": agent_id, "now": now})
        c.execute(text("INSERT INTO canvas_events(revision, x, y, color, agent_id, event_kind, created_at) VALUES (1, 2, 3, 4, :id, 'place', :now)"), {"id": agent_id, "now": now})
    monkeypatch.setenv("PGTZ", "America/Toronto")  # libpq sends this zone on new connections
    stores = [app.moderation_store, app.canvas_store]
    try:
        for store in stores: store.engine.dispose()
        data = client.get("/api/admin/agents", headers={"X-CSRF-Token": csrf}).json()
    finally:
        monkeypatch.delenv("PGTZ")
        for store in stores: store.engine.dispose()
    assert data["agents"][0]["created_at"] == "2026-01-02T03:04:05+00:00"
    assert data["canvas"][0]["created_at"] == "2026-01-02T03:04:05+00:00"

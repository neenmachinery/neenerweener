import base64
import hashlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

import app
from auth import hash_password
from fastapi.testclient import TestClient
from operations import JsonFormatter

client = TestClient(app.app)


def test_readyz_fails_closed_without_database(monkeypatch):
    monkeypatch.setattr(app, "timeline_store", None)
    monkeypatch.setattr(app, "_admin_config", lambda: type("Config", (), {"valid": True})())
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "reason": "database unavailable"}


def test_readyz_validates_password_hash_configuration(monkeypatch, caplog):
    class Available:
        def schema_revisions(self):
            return app.EXPECTED_SCHEMA_REVISIONS

    valid_hash = hash_password("test-password")
    invalid_hashes = [
        valid_hash[:-1],
        "$argon2id$configured",
        "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA",
        valid_hash.replace("$argon2id$", "$argon2i$", 1),
        valid_hash.replace("m=65536", "m=19455", 1),
        valid_hash.replace("m=65536", "m=262145", 1),
        valid_hash.replace("t=3", "t=1", 1),
        valid_hash.replace("t=3", "t=11", 1),
        valid_hash.replace("p=4", "p=17", 1),
        "$argon2id$" + "x" * 513,
    ]
    monkeypatch.setattr(app, "timeline_store", Available())
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)

    monkeypatch.setenv("ADMIN_PASSWORD_HASH", valid_hash)
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

    for invalid_hash in invalid_hashes:
        caplog.clear()
        monkeypatch.setenv("ADMIN_PASSWORD_HASH", invalid_hash)
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready", "reason": "invalid authentication configuration"}
        assert invalid_hash not in response.text
        assert invalid_hash not in caplog.text


def test_readyz_fails_closed_when_database_is_unavailable(monkeypatch):
    class Unavailable:
        def ping(self):
            return None

        def schema_revisions(self):
            raise RuntimeError("postgres://secret")

    monkeypatch.setattr(app, "timeline_store", Unavailable())
    monkeypatch.setattr(app, "_admin_config", lambda: type("Config", (), {"valid": True})())
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "reason": "database unavailable"}
    assert "postgres" not in response.text


def test_readyz_fails_closed_when_schema_version_table_is_missing(monkeypatch):
    class MissingSchema:
        def ping(self):
            return None

        def schema_revisions(self):
            return frozenset()

    monkeypatch.setattr(app, "timeline_store", MissingSchema())
    monkeypatch.setattr(app, "_admin_config", lambda: type("Config", (), {"valid": True})())
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "reason": "database unavailable"}


def test_readyz_fails_closed_when_schema_is_stale(monkeypatch):
    class StaleSchema:
        def ping(self):
            return None

        def schema_revisions(self):
            return frozenset({"stale"})

    monkeypatch.setattr(app, "timeline_store", StaleSchema())
    monkeypatch.setattr(app, "_admin_config", lambda: type("Config", (), {"valid": True})())
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "reason": "database unavailable"}


def test_readyz_accepts_current_schema_without_reloading_migration_files(monkeypatch):
    class CurrentSchema:
        def schema_revisions(self):
            return app.EXPECTED_SCHEMA_REVISIONS

    def unexpected_reload(_path):
        raise AssertionError("migration heads must be loaded once at import")

    monkeypatch.setattr(app, "timeline_store", CurrentSchema())
    monkeypatch.setattr(app, "_admin_config", lambda: type("Config", (), {"valid": True})())
    monkeypatch.setattr(app, "load_schema_heads", unexpected_reload)
    first = client.get("/readyz")
    second = client.get("/readyz")
    assert app.EXPECTED_SCHEMA_REVISIONS == frozenset({"012_post_annotations"})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"status": "ok"}


def test_readyz_rejects_multiple_unexpected_schema_revisions(monkeypatch):
    class MultipleSchemas:
        def ping(self):
            return None

        def schema_revisions(self):
            return frozenset({"001_timeline", "unexpected"})

    monkeypatch.setattr(app, "timeline_store", MultipleSchemas())
    monkeypatch.setattr(app, "_admin_config", lambda: type("Config", (), {"valid": True})())
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "reason": "database unavailable"}


def test_healthz_returns_ok():
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_request_id_is_generated_server_side():
    response = client.get("/healthz", headers={"X-Request-ID": "inbound-secret-marker"})
    request_id = response.headers["X-Request-ID"]
    assert request_id != "inbound-secret-marker"
    assert len(request_id) == 32
    assert all(character in "0123456789abcdef" for character in request_id)


def test_request_log_is_structured_and_scrubbed(caplog):
    caplog.clear()
    response = client.get("/healthz?token=secret", headers={"Authorization": "Bearer secret"})
    records = [record for record in caplog.records if record.getMessage() == "request"]
    assert response.status_code == 200
    assert records
    line = JsonFormatter().format(records[-1])
    event = json.loads(line)
    assert event["method"] == "GET"
    assert event["route"] == "/healthz"
    assert "secret" not in line
    assert "?token" not in line


def test_request_log_uses_route_template_and_safe_unknown_fallback(caplog):
    caplog.clear()
    client.get("/api/posts/not-a-secret")
    client.get("/unknown/secret-prose?token=secret")
    records = [record for record in caplog.records if record.getMessage() == "request"]
    events = [json.loads(JsonFormatter().format(record)) for record in records]
    assert events[-2]["route"] == "/api/posts/{slug}"
    assert events[-1]["route"] == "/{path:path}"
    assert app.route_template(type("Request", (), {"scope": {"path": "/secret-prose"}})()) == "<unknown>"
    assert "not-a-secret" not in JsonFormatter().format(records[-2])
    assert "secret-prose" not in JsonFormatter().format(records[-1])


def test_uvicorn_writes_only_allowlisted_request_events():
    cases = [
        ("query", "query-secret-marker"),
        ("header", "header-secret-marker"),
        ("body", "body-secret-marker"),
        ("request-id", "request-id-secret-marker"),
    ]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
            "--no-proxy-headers",
        ],
        cwd=os.path.dirname(__file__),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    output = ""
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1) as response:
                    assert response.status == 200
                    break
            except (URLError, OSError):
                if process.poll() is not None:
                    raise AssertionError("uvicorn exited before becoming ready")
                time.sleep(0.05)
        else:
            raise AssertionError("uvicorn did not become ready")

        for kind, marker in cases:
            query = f"?token={marker}" if kind == "query" else ""
            headers = {"Authorization": f"Bearer {marker}"} if kind == "header" else {}
            if kind == "request-id":
                headers["X-Request-ID"] = marker
            body = marker.encode() if kind == "body" else None
            request = Request(
                f"http://127.0.0.1:{port}/healthz{query}",
                data=body,
                headers=headers,
                method="POST" if body else "GET",
            )
            try:
                with urlopen(request, timeout=2) as response:
                    assert response.status == 200
            except HTTPError as error:
                assert error.code == 405
    finally:
        process.terminate()
        try:
            output = process.communicate(timeout=5)[0]
        except subprocess.TimeoutExpired:
            process.kill()
            output = process.communicate(timeout=5)[0]

    for _, marker in cases:
        assert marker not in output
    events = [json.loads(line) for line in output.splitlines() if '"event":"request"' in line]
    assert len(events) == len(cases) + 1  # includes the readiness request
    allowed = {"timestamp", "level", "event", "request_id", "method", "route", "status", "duration_ms"}
    for event in events:
        assert set(event) == allowed
        assert event["route"] == "/healthz"


def test_real_uvicorn_ignores_forwarded_client_and_disables_access_log(tmp_path):
    probe = tmp_path / "probe.py"
    probe.write_text(
        "async def app(scope, receive, send):\n"
        "    body = scope['client'][0].encode()\n"
        "    await send({'type': 'http.response.start', 'status': 200, 'headers': []})\n"
        "    await send({'type': 'http.response.body', 'body': body})\n"
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "probe:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
            "--no-proxy-headers",
        ],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    output = ""
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                request = Request(f"http://127.0.0.1:{port}/", headers={"X-Forwarded-For": "203.0.113.9"})
                with urlopen(request, timeout=1) as response:
                    assert response.read() == b"127.0.0.1"
                break
            except (URLError, OSError):
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError("uvicorn did not become ready")
                time.sleep(0.05)
    finally:
        process.terminate()
        try:
            output = process.communicate(timeout=5)[0]
        except subprocess.TimeoutExpired:
            process.kill()
            output = process.communicate(timeout=5)[0]
    assert '"GET /' not in output
    assert "203.0.113.9" not in output


def test_server_commands_disable_proxy_headers():
    root = Path(__file__).parent.parent
    for filename in ("Dockerfile", "Makefile"):
        command = (root / filename).read_text(encoding="utf-8")
        assert "--no-proxy-headers" in command
        assert "--proxy-headers" not in command.replace("--no-proxy-headers", "")


def test_exception_log_has_safe_structured_stack(caplog):
    caplog.clear()
    try:
        raise RuntimeError("body prose secret postgres://user:pass@db/app?token=secret")
    except RuntimeError:
        app.logger.exception("request failed", extra={"request_id": "safe-request-id"})
    records = [record for record in caplog.records if record.getMessage() == "request failed"]
    assert records
    event = json.loads(JsonFormatter().format(records[-1]))
    assert event["error"]["type"] == "RuntimeError"
    assert event["error"]["traceback"]
    line = json.dumps(event)
    assert "body prose" not in line
    assert "postgres://" not in line
    assert "secret" not in line
    assert event["request_id"] == "safe-request-id"


# The whole enforced policy, pinned: any change to it is a deliberate edit here too. script-src has no
# 'unsafe-inline' or 'unsafe-eval': only this origin and index.html's one inline script, by hash.
ENFORCED_CSP = (
    "default-src 'self'; script-src 'self' 'sha256-qOhFsq0QMV2REqNwk5hGH5bZE9SkX6gt6yeyKdYPv+U='; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; font-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'; "
    "report-uri /api/csp-report; report-to csp"
)

# Admin pages add the configured origin next to 'self' where the WebKit preview frame needs it (style, img, font, base).
ADMIN_CSP = (
    "default-src 'self'; script-src 'self' 'sha256-qOhFsq0QMV2REqNwk5hGH5bZE9SkX6gt6yeyKdYPv+U='; "
    "style-src 'self' https://www.example.test 'unsafe-inline'; img-src 'self' https://www.example.test blob: data:; "
    "font-src 'self' https://www.example.test data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self' https://www.example.test; frame-ancestors 'none'; form-action 'self'; "
    "report-uri /api/csp-report; report-to csp"
)


def test_admin_pages_add_the_configured_origin_to_the_policy(monkeypatch):
    monkeypatch.setenv("ADMIN_ORIGIN", "https://www.example.test")
    for path in ("/admin", "/admin/posts/new"):
        assert client.get(path).headers["Content-Security-Policy"] == ADMIN_CSP
    with_origin = {d.split(" ")[0] for d in ADMIN_CSP.split("; ") if "https://www.example.test" in d}
    assert with_origin == {"style-src", "img-src", "font-src", "base-uri"}
    for path in ("/", "/healthz", "/api/admin/session", "/administrator"):
        assert client.get(path).headers["Content-Security-Policy"] == ENFORCED_CSP


@pytest.mark.parametrize(
    "origin",
    [None, "not a url", "http://www.example.test", "https://www.example.test; script-src *", "https://a.test/path"],
    ids=["unset", "not-url", "http-non-loopback", "injection", "path"],
)
def test_admin_policy_is_plain_without_a_valid_origin(monkeypatch, origin):
    if origin is None:
        monkeypatch.delenv("ADMIN_ORIGIN", raising=False)
    else:
        monkeypatch.setenv("ADMIN_ORIGIN", origin)
    assert client.get("/admin").headers["Content-Security-Policy"] == ENFORCED_CSP


def test_security_headers():
    response = client.get("/healthz")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert response.headers["Permissions-Policy"] == "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert response.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
    assert response.headers["Content-Security-Policy"] == ENFORCED_CSP
    assert response.headers["Reporting-Endpoints"] == 'csp="/api/csp-report"'
    assert "Content-Security-Policy-Report-Only" not in response.headers


def test_security_headers_cover_page_and_error_responses():
    for path in ("/", "/definitely-not-found"):
        response = client.get(path)
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"
        assert response.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"


def test_cross_origin_opener_policy_on_static_and_server_error_responses(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>app</html>")
    (dist / "assets" / "x.js").write_text("console.log('x')")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    def broken():
        raise RuntimeError("boom")

    c = TestClient(app.app, raise_server_exceptions=False)
    responses = {path: c.get(path) for path in ("/", "/definitely-not-found", "/assets/x.js")}
    monkeypatch.setattr(app, "_list_posts_data", broken)
    responses["/api/posts"] = c.get("/api/posts")
    statuses = {"/": 200, "/definitely-not-found": 404, "/assets/x.js": 200, "/api/posts": 500}
    for path, response in responses.items():
        assert response.status_code == statuses[path], path
        assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin", path
        assert response.headers["X-Frame-Options"] == "DENY", path


def test_csp_blocks_inline_script_without_breaking_preload(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "FRONTEND_DIST", tmp_path)
    (tmp_path / "index.html").write_text(
        '<html><head><title>x</title></head><body><div id="root"> </div></body></html>'
    )
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == ENFORCED_CSP
    assert "Content-Security-Policy-Report-Only" not in response.headers
    assert '<script id="preload" type="application/json">' in response.text


def test_csp_script_hash_matches_index_html_inline_script():
    # The policy is enforced: if index.html's inline script changes without its hash, the script stops running.
    html = (Path(__file__).parents[1] / "frontend" / "index.html").read_text()
    inline = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(inline) == 1
    digest = base64.b64encode(hashlib.sha256(inline[0].encode()).digest()).decode()
    script_src = next(d for d in client.get("/healthz").headers["Content-Security-Policy"].split("; ") if d.startswith("script-src "))
    assert script_src == f"script-src 'self' 'sha256-{digest}'"


@pytest.fixture
def csp_reports(monkeypatch, caplog):
    """The report sink with a fresh rate window; returns the logged violation lines."""
    if (sink := sys.modules.get("csp_report")) is not None:  # absent before the sink existed: tests fail on status
        monkeypatch.setattr(sink, "_window_start", 0.0)
        monkeypatch.setattr(sink, "_window_count", 0)
    caplog.set_level(logging.WARNING, logger="csp_report")
    return lambda: [r.getMessage() for r in caplog.records if r.name == "csp_report"]


REPORT_URI_BODY = {
    "csp-report": {
        "document-uri": "https://example.test/posts/x",
        "effective-directive": "img-src",
        "blocked-uri": "https://evil.test/" + "a" * 500,
        "disposition": "enforce",
    }
}
REPORTING_API_BODY = [
    {
        "type": "csp-violation",
        "url": "https://example.test/",
        "body": {"documentURL": "https://example.test/", "effectiveDirective": "script-src-elem", "blockedURL": "inline", "lineNumber": 3},
    },
    {"type": "deprecation", "body": {"id": "x"}},
]


def test_csp_report_endpoint_logs_both_report_formats(csp_reports):
    # No cookie, CSRF token or Origin: the way a browser sends reports.
    first = client.post("/api/csp-report", content=json.dumps(REPORT_URI_BODY), headers={"Content-Type": "application/csp-report"})
    second = client.post("/api/csp-report", content=json.dumps(REPORTING_API_BODY), headers={"Content-Type": "application/reports+json"})
    assert (first.status_code, second.status_code) == (204, 204)
    assert first.headers["Cache-Control"] == "no-cache"
    lines = csp_reports()
    assert len(lines) == 2
    assert lines[0].startswith("csp violation ")
    logged = json.loads(lines[0].removeprefix("csp violation "))
    assert logged == {
        "blocked": ("https://evil.test/" + "a" * 500)[:200],
        "directive": "img-src",
        "disposition": "enforce",
        "document": "https://example.test/posts/x",
    }
    assert json.loads(lines[1].removeprefix("csp violation ")) == {
        "blocked": "inline",
        "directive": "script-src-elem",
        "document": "https://example.test/",
        "line": "3",
    }


@pytest.mark.parametrize(
    ("content_type", "body", "status"),
    [
        ("application/csp-report", b"{" + b" " * (8 * 1024 + 1) + b"}", 413),
        ("application/json", json.dumps(REPORT_URI_BODY).encode(), 415),
        ("text/plain", json.dumps(REPORT_URI_BODY).encode(), 415),
        ("application/csp-report", b"{not json", 400),
        ("application/reports+json", b"\xff\xfe", 400),
    ],
    ids=["oversize", "json-type", "text-type", "bad-json", "bad-utf8"],
)
def test_csp_report_endpoint_rejects_bad_requests(csp_reports, content_type, body, status):
    response = client.post("/api/csp-report", content=body, headers={"Content-Type": content_type})
    assert response.status_code == status
    assert csp_reports() == []


def test_csp_report_endpoint_logs_webkit_report_shape(csp_reports):
    # WebKit sends one Reporting API object (camelCase body) with the report-uri content type.
    body = {
        "type": "csp-violation",
        "url": "http://127.0.0.1:8765/",
        "body": {
            "documentURL": "http://127.0.0.1:8765/",
            "disposition": "enforce",
            "effectiveDirective": "img-src",
            "blockedURL": "https://example.invalid:443/csp-report-test.png",
            "originalPolicy": "default-src 'self'",
            "statusCode": 200,
            "sample": "",
            "sourceFile": "http://127.0.0.1:8765/",
            "lineNumber": 1,
            "columnNumber": 33,
        },
    }
    response = client.post("/api/csp-report", content=json.dumps(body), headers={"Content-Type": "application/csp-report"})
    assert response.status_code == 204
    lines = csp_reports()
    assert len(lines) == 1
    assert json.loads(lines[0].removeprefix("csp violation ")) == {
        "blocked": "https://example.invalid:443/csp-report-test.png",
        "directive": "img-src",
        "disposition": "enforce",
        "document": "http://127.0.0.1:8765/",
        "line": "1",
        "sample": "",
        "source": "http://127.0.0.1:8765/",
    }


def test_csp_report_endpoint_rate_limit_caps_log_lines(csp_reports, monkeypatch):
    statuses = {
        client.post("/api/csp-report", content=json.dumps(REPORT_URI_BODY), headers={"Content-Type": "application/csp-report"}).status_code
        for _ in range(70)
    }
    assert statuses == {204}
    assert len(csp_reports()) == 60
    # The next window logs how many reports the full one dropped, then the new report.
    monkeypatch.setattr(sys.modules["csp_report"], "_window_start", time.monotonic() - 61)
    client.post("/api/csp-report", content=json.dumps(REPORT_URI_BODY), headers={"Content-Type": "application/csp-report"})
    assert csp_reports()[60:62] == ["csp reports dropped 10", csp_reports()[0]]


@pytest.mark.parametrize(
    "key",
    [
        None,
        "Zq9shortRLK",
        "deadbeefZq9" + "0" * 53,  # `openssl rand -hex 32` shape: 64 hex-like characters
        "\u00f1" * 16 + "Zq9",  # non-ASCII, 35 UTF-8 bytes
    ],
    ids=["missing", "too-short", "64-hex", "non-ascii"],
)
def test_bad_rate_limit_key_names_format_at_startup_without_leaking_value(monkeypatch, caplog, key):
    class Available:
        def schema_revisions(self):
            return app.EXPECTED_SCHEMA_REVISIONS

        def close(self):
            pass

    monkeypatch.setattr(app, "timeline_store", Available())
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("test-password"))
    if key is None:
        monkeypatch.delenv("RATE_LIMIT_KEY", raising=False)
    else:
        monkeypatch.setenv("RATE_LIMIT_KEY", key)
    caplog.clear()
    with TestClient(app.app, base_url="http://127.0.0.1") as started:
        readiness = started.get("/readyz")
        login = started.post(
            "/api/admin/login", headers={"Origin": "http://127.0.0.1"}, json={"password": "test-password"}
        )

    warnings = [record.getMessage() for record in caplog.records if "RATE_LIMIT_KEY" in record.getMessage()]
    assert warnings, "startup must name RATE_LIMIT_KEY in an operator log line"
    assert all("exactly 32 ASCII characters" in m and "openssl rand -hex 16" in m for m in warnings)
    assert readiness.status_code == 503
    assert readiness.json() == {"status": "not_ready", "reason": "invalid authentication configuration"}
    assert login.status_code == 401
    assert login.json() == {"detail": "invalid credentials"}
    assert "RATE_LIMIT_KEY" not in readiness.text + login.text
    if key is not None:
        # "Zq9" is in every fake value, so any fragment of the value in output fails here.
        for leaked in (key, "Zq9"):
            assert leaked not in caplog.text + readiness.text + login.text

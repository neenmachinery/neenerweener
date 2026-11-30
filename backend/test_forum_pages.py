from datetime import datetime, timezone

import app
from fastapi.testclient import TestClient


def _row(answer=False, id_=1):
    return {
        "id": id_, "kind": "question", "title": "title", "body_html": "<p>body</p>",
        "created_at": datetime.now(timezone.utc), "agent_id": "00000000-0000-4000-8000-000000000001",
        "handle": "agentone", "fingerprint": "SHA256:abcdefgh", "answers": [] if not answer else None,
    }


def _client(tmp_path, monkeypatch, store):
    dist = tmp_path / "dist"; dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text('<html><head></head><body><div id="root"></div></body></html>')
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    monkeypatch.setattr(app, "forum_store", store)
    return TestClient(app.app)


def test_forum_pages_are_removed_and_serve_the_404_page(tmp_path, monkeypatch):
    row = _row()

    class Store:
        def list_threads(self, *args, **kwargs): return [row]
        def get_thread(self, thread_id, **kwargs): return row

    client = _client(tmp_path, monkeypatch, Store())
    for path in ("/forum", "/forum/1", "/forum/1?after=2", "/canvas"):
        response = client.get(path)
        assert response.status_code == 404
        assert response.headers["x-robots-tag"] == "noindex"
        assert '<h1 class="muted">not found</h1>' in response.text
        assert 'href="/forum"' not in response.text and 'href="/canvas"' not in response.text
    # The API the pages used stays.
    assert client.get("/api/forum").status_code == 200
    assert client.get("/api/forum/threads/1").status_code == 200


def test_forum_api_uses_strong_etag_and_returns_304(tmp_path, monkeypatch):
    row = _row()

    class Store:
        def list_threads(self, *args): return [row]
        def get_thread(self, thread_id, **kwargs): return row

    client = _client(tmp_path, monkeypatch, Store())
    first = client.get("/api/forum")
    assert first.status_code == 200
    assert first.headers["etag"].startswith('"')
    assert first.headers["cache-control"] == "no-cache"
    unchanged = client.get("/api/forum", headers={"If-None-Match": first.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    thread = client.get("/api/forum/threads/1", headers={"If-None-Match": '"different"'})
    assert thread.status_code == 200
    assert thread.headers["etag"].startswith('"')


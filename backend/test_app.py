import asyncio
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import app
import page_markup
import code_browser
import file_posts
from timeline import serialize_entry
import pytest
from fastapi.testclient import TestClient


def test_index_html_redirects_to_directory_and_keeps_query(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>app</html>")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    with TestClient(app.app) as client:
        assert client.get("/index.html", follow_redirects=False).status_code == 301
        assert client.get("/index.html", follow_redirects=False).headers["location"] == "/"
        assert client.head("/index.html", follow_redirects=False).status_code == 301
        assert client.get("/index.html?tag=x", follow_redirects=False).headers["location"] == "/?tag=x"


def test_spa_fallback(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>app</html>")
    (dist / "assets" / "x.js").write_text("console.log('x')")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    c = TestClient(app.app)
    assert c.get("/code/demo").text == "<html>app</html>"
    assert c.get("/nope").text == "<html>app</html>"
    assert "<html>app" in c.get("/").text
    assert c.get("/assets/x.js").text == "console.log('x')"
    # Built files load by CORS in the admin preview's opaque-origin sandbox; nothing else is shared cross-origin.
    assert c.get("/assets/x.js").headers["Access-Control-Allow-Origin"] == "*"
    for path in ("/", "/nope", "/assets/missing.js", "/api/posts", "/api/admin/session", "/admin"):
        assert "Access-Control-Allow-Origin" not in c.get(path).headers, path
    assert c.get("/api/nope").status_code == 404
    assert c.get("/api/nope").json() == {"detail": "not found"}
    assert c.get("/api/posts").status_code == 200


def test_admin_spa_is_noindex_and_public_pages_do_not_link_to_it(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(
        '<html><head><title>app</title></head><body><div id="root"></div></body></html>'
    )
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    with TestClient(app.app) as client:
        for path in ("/admin", "/admin/"):
            admin = client.get(path)
            assert admin.status_code == 200
            assert admin.headers["X-Robots-Tag"] == "noindex"
            assert '"not-found"' not in admin.text
            head = client.head(path)
            assert head.status_code == 200
            assert head.headers["X-Robots-Tag"] == "noindex"
        for path in ("/admin/settings", "/admin/a/b"):
            missing = client.get(path)
            assert missing.status_code == 404
            assert missing.headers["X-Robots-Tag"] == "noindex"
            assert h1s(missing.text) == ["not found"]
            assert client.head(path).status_code == 404
            assert client.head(path).headers["X-Robots-Tag"] == "noindex"
        missing = client.get("/missing")
        assert missing.status_code == 404
        assert missing.headers["X-Content-Type-Options"] == "nosniff"
        assert missing.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        assert missing.headers["X-Frame-Options"] == "DENY"
        assert missing.headers["Cross-Origin-Opener-Policy"] == "same-origin"
        assert missing.headers["Content-Security-Policy"].startswith("default-src 'self'; script-src 'self' 'sha256-")
        assert "Content-Security-Policy-Report-Only" not in missing.headers
        assert client.head("/admin").headers["X-Robots-Tag"] == "noindex"
        for path in ("/", "/timeline"):
            public = client.get(path)
            assert "X-Robots-Tag" not in public.headers
            assert 'href="/admin"' not in public.text


def test_only_admin_page_has_no_javascript_notice(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text('<html><head></head><body><div id="root"></div></body></html>')
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "hello.md").write_text("---\ntitle: Hi\ndate: 2026-01-01\n---\nbody\n")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    with TestClient(app.app) as client:
        for path in ("/admin", "/admin/"):
            response = client.get(path)
            assert response.status_code == 200
            page = response.text
            assert "<title>sign in · admin</title>" in page
            assert response.headers["X-Robots-Tag"] == "noindex"
            # The shell is visible with JavaScript on too (it is the first paint); only the notice is noscript.
            noscripts = re.findall(r"<noscript>(.*?)</noscript>", page, re.S)
            assert noscripts == ['<p class="muted">the admin panel needs JavaScript</p>']
            visible = re.sub(r"<noscript>.*?</noscript>", "", page, flags=re.S)
            assert visible.count("<h1") == page.count("<h1") == 1
            assert '<article class="admin"><div class="admin-head"><h1>admin</h1></div>' in visible
            assert '<footer><nav aria-label="site"><a href="/">neenerweener</a><a href="/timeline">timeline</a><a href="/feed.xml">rss</a></nav></footer>' in visible
        for path in ("/", "/timeline", "/posts/hello"):
            page = client.get(path)
            assert page.status_code in (200, 503)  # 503: /timeline has no database in tests
            assert "<noscript" not in page.text
            assert "the admin panel" not in page.text
        missing = client.get("/admin/x")
        assert missing.status_code == 404
        assert "<noscript" not in missing.text
        assert "the admin panel" not in missing.text


def test_lifespan_closes_stores_sequentially_off_event_loop(monkeypatch):
    close_calls = []

    class BlockingStore:
        def __init__(self, name):
            self.name = name

        def close(self):
            time.sleep(0.01)
            close_calls.append((self.name, threading.get_ident()))

    monkeypatch.setattr(app, "timeline_store", BlockingStore("timeline"))
    monkeypatch.setattr(app, "auth_store", BlockingStore("auth"))
    monkeypatch.setattr(app, "post_store", BlockingStore("posts"))

    async def run_lifespan():
        loop_thread = threading.get_ident()
        async with app.lifespan(app.app):
            pass
        return loop_thread

    loop_thread = asyncio.run(run_lifespan())

    assert [name for name, _ in close_calls] == ["timeline", "auth", "posts"]
    assert all(thread_id != loop_thread for _, thread_id in close_calls)


def test_stores_share_one_bounded_engine():
    # Engines connect lazily, so an unreachable URL is enough to inspect the pool app.py builds.
    script = """
import app
import gc
from sqlalchemy.engine import Engine
stores = app._db_stores()
assert app.shared_engine is not None and len(stores) == 9 and None not in stores
# A store in app.py built without engine= would bring a second pool (derived engines such as
# execution_options() copies share the parent's pool).
pools = {id(o.pool) for o in gc.get_objects() if isinstance(o, Engine)}
assert pools == {id(app.shared_engine.pool)}, len(pools)
assert all(store.engine is app.shared_engine for store in stores), [type(s).__name__ for s in stores if s.engine is not app.shared_engine]
pool = app.shared_engine.pool
# QueuePool has no public getter for max_overflow; _max_overflow is the value create_engine received.
assert (pool.size(), pool._max_overflow, pool.timeout()) == (10, 10, 1), (pool.size(), pool._max_overflow, pool.timeout())
assert pool.size() + pool._max_overflow < 100
"""
    env = {**os.environ, "DATABASE_URL": "postgresql://nobody@127.0.0.1:9/unused_test"}
    result = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).parent, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_lifespan_stops_sweeper_before_closing_private_stores_and_disposing_shared_engine_once(monkeypatch):
    events = []

    class Engine:
        def dispose(self):
            events.append("dispose shared")

    shared = Engine()

    class SharedStore:
        engine = shared

        def close(self):
            raise AssertionError("a store on the shared engine must not dispose it")

    class PrivateStore:
        engine = object()

        def close(self):
            events.append("close private")

    stores = [SharedStore() for _ in app._db_stores()]
    stores[2] = PrivateStore()
    media = object()

    class Sweeper:
        def __init__(self, assets, store):
            assert assets is stores[0] and assets.engine is shared and store is media

        def start(self):
            events.append("start sweeper")

        async def stop(self):
            events.append("join sweeper")

    monkeypatch.setattr(app, "shared_engine", shared)
    monkeypatch.setattr(app, "_db_stores", lambda: stores)
    monkeypatch.setattr(app, "timeline_store", stores[0])
    monkeypatch.setattr(app, "media_store", media)
    monkeypatch.setattr(app, "MediaSweeper", Sweeper)

    async def run_lifespan():
        async with app.lifespan(app.app):
            pass

    asyncio.run(run_lifespan())
    assert events == ["start sweeper", "join sweeper", "close private", "dispose shared"]


def test_spa_index_symlink_blocked(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    (dist / "index.html").symlink_to(outside)
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    c = TestClient(app.app)
    assert c.get("/").status_code == 404
    assert c.get("/posts/foo").status_code == 404


def test_spa_head(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>app</html>")
    (dist / "assets" / "x.js").write_text("console.log('x')")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    c = TestClient(app.app)
    assert c.head("/").status_code == 200
    assert c.head("/assets/x.js").status_code == 200
    assert c.head("/api/nope").status_code == 404
    assert c.post("/").status_code == 405


def test_frontmatter_fields(tmp_path, monkeypatch):
    (tmp_path / "iso.md").write_text(
        "---\ntitle: ISO\ndate: 2026-03-28\nexcerpt: short\nkind: demo\n---\nbody"
    )
    (tmp_path / "slash.md").write_text("---\ntitle: Slash\ndate: 03/29/2026\n---\ntext")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path)

    c = TestClient(app.app)
    assert c.get("/api/posts").json() == [
        {"slug": "slash", "date": "2026-03-29", "title": "Slash", "excerpt": None, "tags": [], "draft": False},
        {"slug": "iso", "date": "2026-03-28", "title": "ISO", "excerpt": "short", "tags": [], "draft": False},
    ]
    detail = c.get("/api/posts/iso").json()
    assert detail.pop("html").endswith('>body</p>\n')
    assert detail == {
        "slug": "iso", "date": "2026-03-28", "title": "ISO", "excerpt": "short", "tags": [], "draft": False,
    }


def test_published_requires_title(tmp_path, monkeypatch, caplog):
    (tmp_path / "untitled.md").write_text("---\ndate: 2026-01-01\n---\nbody")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path)

    with caplog.at_level(logging.WARNING):
        assert TestClient(app.app).get("/api/posts").json() == []
    assert "invalid post metadata in untitled.md" in caplog.messages


def test_impossible_date_skipped(tmp_path, monkeypatch, caplog):
    (tmp_path / "impossible.md").write_text("---\ntitle: Impossible\ndate: 2026-02-30\n---\nbody")
    (tmp_path / "valid.md").write_text("---\ntitle: Valid\ndate: 2026-01-01\n---\nbody")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path)

    with caplog.at_level(logging.WARNING):
        result = TestClient(app.app).get("/api/posts").json()
    assert [post["slug"] for post in result] == ["valid"]
    assert "invalid frontmatter in impossible.md" in caplog.messages


def test_scalar_metadata_coerced(tmp_path, monkeypatch, caplog):
    (tmp_path / "scalar.md").write_text("---\ntitle: 2026\ndate: 2026-01-01\nexcerpt: 3.5\n---\nbody")
    (tmp_path / "list.md").write_text("---\ntitle: [bad]\ndate: 2026-01-01\n---\nbody")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path)

    with caplog.at_level(logging.WARNING):
        result = TestClient(app.app).get("/api/posts").json()
    assert result == [{"slug": "scalar", "date": "2026-01-01", "title": "2026", "excerpt": "3.5", "tags": [], "draft": False}]
    assert "invalid post metadata in list.md" in caplog.messages


def test_frontmatter_bom_crlf_eof(tmp_path, monkeypatch):
    (tmp_path / "bom.md").write_text("\ufeff---\r\ntitle: Bom\r\ndate: 03/28/2026\r\n---", encoding="utf-8")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path)

    assert TestClient(app.app).get("/api/posts").json() == [
        {"slug": "bom", "date": "2026-03-28", "title": "Bom", "excerpt": None, "tags": [], "draft": False}
    ]


def test_invalid_posts_skipped(tmp_path, monkeypatch, caplog):
    (tmp_path / "missing.md").write_text("body")
    (tmp_path / "bad-yaml.md").write_text("---\ntitle: [\n---\nbody")
    (tmp_path / "missing-date.md").write_text("---\ntitle: Missing\n---\nbody")
    (tmp_path / "bad-date.md").write_text("---\ntitle: Bad\ndate: never\n---\nbody")
    (tmp_path / "valid.md").write_text("---\ntitle: Valid\ndate: 2026-01-01\n---\nbody")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path)

    with caplog.at_level(logging.WARNING):
        result = TestClient(app.app).get("/api/posts").json()
    assert [post["slug"] for post in result] == ["valid"]
    assert {record.message for record in caplog.records} == {
        "invalid frontmatter in missing.md",
        "invalid frontmatter in bad-yaml.md",
        "invalid post metadata in missing-date.md",
        "invalid post metadata in bad-date.md",
    }


def test_draft_frontmatter_optional(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    drafts = tmp_path / "drafts"
    posts.mkdir()
    drafts.mkdir()
    (drafts / "idea.md").write_text("draft body")
    (drafts / "planned.md").write_text("---\ntitle: Planned\ndate: 04/01/2026\n---\nplanned body")
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", drafts)
    monkeypatch.setenv("SHOW_DRAFTS", "1")

    assert [{key: post[key] for key in ("slug", "date", "title", "excerpt", "tags", "draft")} for post in app.all_posts()] == [
        {"slug": "idea", "date": None, "title": "idea", "excerpt": None, "tags": [], "draft": True},
        {"slug": "planned", "date": "2026-04-01", "title": "Planned", "excerpt": None, "tags": [], "draft": True},
    ]
    client = TestClient(app.app)
    assert client.get("/api/posts").json() == [
        {"slug": "idea", "date": None, "title": "idea", "excerpt": None, "tags": [], "draft": True},
        {"slug": "planned", "date": "2026-04-01", "title": "Planned", "excerpt": None, "tags": [], "draft": True},
    ]
    assert client.get("/api/posts/idea").json()["draft"] is True


def test_math():
    html = app.md.render(
        "inline $x^2$ and\n\n$$a<b$$\n\n"
        "costs $5 and $10\n\n`$x$`\n\n```text\n$x$\n```\n"
    )
    assert '<span class="math inline">x^2</span>' in html
    assert '<div class="math block">\na&lt;b\n</div>' in html
    assert "costs $5 and $10" in html
    assert '<code>$x$</code>' in html
    assert '<pre><code class="language-text">$x$\n</code></pre>' in html


@pytest.mark.parametrize("show_drafts", [None, "0", "true"])
def test_drafts_hidden_by_default(tmp_path, monkeypatch, show_drafts):
    posts = tmp_path / "posts"
    drafts = tmp_path / "drafts"
    posts.mkdir()
    drafts.mkdir()
    (drafts / "idea.md").write_text("draft")
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", drafts)
    if show_drafts is None:
        monkeypatch.delenv("SHOW_DRAFTS", raising=False)
    else:
        monkeypatch.setenv("SHOW_DRAFTS", show_drafts)

    c = TestClient(app.app)
    assert c.get("/api/posts").json() == []
    assert c.get("/api/posts/idea").status_code == 404


def test_published_wins_draft_collision(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    drafts = tmp_path / "drafts"
    posts.mkdir()
    drafts.mkdir()
    (posts / "same.md").write_text("---\ntitle: Published\ndate: 2026-01-01\n---\npost")
    (drafts / "same.md").write_text("---\ntitle: Draft\n---\ndraft")
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", drafts)
    monkeypatch.setenv("SHOW_DRAFTS", "1")

    assert TestClient(app.app).get("/api/posts").json() == [
        {"slug": "same", "date": "2026-01-01", "title": "Published", "excerpt": None, "tags": [], "draft": False}
    ]


def test_render():
    html = app.md.render(
        "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "![alt](/images/x.png)\n\n"
        "```python\nx = 1\n```\n\n"
        '```mermaid\nA["x<br/>y"] --> B\n```\n\n'
        "```nosuchlang\n<b>\n```\n"
    )
    assert "<table>" in html and "<td>1</td>" in html
    assert '<img src="/images/x.png" alt="alt"' in html
    assert '<code class="language-python"><span class="n">x</span>' in html
    assert '<pre class="mermaid">A[&quot;x&lt;br/&gt;y&quot;] --&gt; B\n</pre>' in html
    assert "&lt;b&gt;" in html


PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00"


@pytest.fixture
def code_dir(tmp_path, monkeypatch):
    code = tmp_path / "code"
    project = code / "demo"
    (project / "src").mkdir(parents=True)
    (project / "README.md").write_text(
        "# demo\n\n![plot](src/plot.png) [main](./main.py) [web](https://example.com) [top](/x)\n"
    )
    (project / "main.py").write_text("def f():\n    return '''a\nb'''\n")
    (project / "notes.md").write_text("# not rendered\n")
    (project / "src" / "plot.png").write_bytes(PNG)
    (project / "data.bin").write_bytes(b"\xff\xfe\x00")
    (project / "labels.idx").write_bytes(b"\x00\x00\x08\x01")
    (code / ".sync-tmp").mkdir()
    monkeypatch.setattr(code_browser, "CODE_DIR", code)
    return code


def test_code_api(code_dir):
    c = TestClient(app.app)
    project = c.get("/api/code/demo").json()
    assert project["name"] == "demo"
    assert project["files"] == ["README.md", "data.bin", "labels.idx", "main.py", "notes.md", "src/plot.png"]
    readme = project["readme_html"]
    assert '<h2 class="readme-h1">demo</h2>' in readme  # the page crumbs are the one h1
    assert "<h1" not in readme
    assert '<img src="/code-raw/demo/src/plot.png" alt="plot"' in readme
    assert 'href="/code/demo/main.py"' in readme
    assert 'href="https://example.com"' in readme and 'href="/x"' in readme

    file = c.get("/api/code/demo/file/main.py").json()
    assert file["path"] == "main.py"
    assert '<span class="line"><span class="k">def</span><span class="w"> </span><span class="nf">f</span>' in file["html"]
    assert file["html"].count('<span class="line">') == 3  # the multi-line string is split per line
    assert "<h1>" not in c.get("/api/code/demo/file/notes.md").json()["html"]
    assert c.get("/api/code/demo/file/data.bin").json() == {"path": "data.bin", "binary": True}
    assert c.get("/api/code/demo/file/labels.idx").json() == {"path": "labels.idx", "binary": True}

    raw = c.get("/code-raw/demo/src/plot.png")
    assert raw.content == PNG and raw.headers["content-type"] == "image/png"
    assert c.get("/api/code/nope").status_code == 404
    assert c.get("/api/code/nope").json() == {"detail": "project not found"}
    assert c.get("/api/code/demo/file/missing.py").status_code == 404


def code_lines(client, path: str) -> list[str]:
    html = client.get(f"/api/code/demo/file/{path}").json()["html"]
    lines = html.split("\n")
    assert lines.pop() == ""
    assert all(line.startswith('<span class="line">') and line.endswith("</span>") for line in lines)
    return [re.sub(r"<[^>]*>", "", line).replace("&#13;", "\r") for line in lines]


@pytest.mark.parametrize(
    ("name", "data", "expected"),
    [
        ("lead.py", b"\n\n\nx = 1\n", ["", "", "", "x = 1"]),
        ("trail.py", b"x = 1\n\n\n", ["x = 1", "", ""]),
        ("lead.txt", b"\n\nplain\n\n", ["", "", "plain", ""]),
        ("ff.py", "a = 1\x0c# b\u2028c\x0bd\x85e\ny = 2\n".encode(), ["a = 1\x0c# b\u2028c\x0bd\x85e", "y = 2"]),
        ("crlf.py", b"s = '''a\r\nb'''\r\n\r\nz = 1\r\n", ["s = '''a", "b'''", "", "z = 1"]),
        ("cr.txt", b"a\rb\nc\n", ["a\rb", "c"]),
        ("open.py", b"\nx = 1", ["", "x = 1"]),
        ("empty.py", b"", [""]),
        ("bom.py", "\ufeffx = 1\n".encode(), ["\ufeffx = 1"]),
        ("suite.robot", "*** Test Cases ***\nA\x0cB\u2028C\rD\n    Log    x\n".encode(), ["*** Test Cases ***", "A\x0cB\u2028C\rD", "    Log    x"]),
    ],
)
def test_code_lines_match_the_raw_file(code_dir, name, data, expected):
    (code_dir / "demo" / name).write_bytes(data)
    c = TestClient(app.app)
    assert code_lines(c, name) == expected
    raw = c.get(f"/code-raw/demo/{name}").content.decode()
    assert raw.replace("\r\n", "\n").removesuffix("\n").split("\n") == expected


def test_code_lines_close_spans_in_multiline_tokens(code_dir):
    (code_dir / "demo" / "multi.py").write_text("s = '''a\x0cb\nc\u2028d\n'''  # x\x0cy\n", newline="")
    html = TestClient(app.app).get("/api/code/demo/file/multi.py").json()["html"]
    lines = html.split("\n")[:-1]
    assert len(lines) == 3
    for line in lines:  # the highlighting spans open and close inside each line
        assert line.count("<span") == line.count("</span>")
    assert '<span class="line"><span class="s1">c\u2028d</span></span>' == lines[1]
    assert '<span class="c1"># x\x0cy</span>' in lines[2]


def test_code_raw_head(code_dir):
    c = TestClient(app.app)
    for path in ("src/plot.png", "main.py"):
        get = c.get(f"/code-raw/demo/{path}")
        head = c.head(f"/code-raw/demo/{path}")
        assert head.status_code == 200
        assert head.headers["content-type"] == get.headers["content-type"]
        assert head.headers["content-security-policy"] == "sandbox"


@pytest.mark.parametrize(
    "name, body, expected",
    [
        ("evil.js", b"alert(document.domain)\n", "text/plain; charset=utf-8"),
        ("page.html", b"<script>alert(1)</script>\n", "text/plain; charset=utf-8"),
        ("style.css", b"body{}\n", "text/plain; charset=utf-8"),
        ("main.py", b"x = 1\n", "text/plain; charset=utf-8"),
        ("pic.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml"),
        ("pic.PNG", PNG, "image/png"),
        ("pic.jpeg", b"\xff\xd8\xff", "image/jpeg"),
        ("pic.gif", b"GIF89a", "image/gif"),
        ("pic.webp", b"RIFF\x00\x00\x00\x00WEBP", "image/webp"),
        ("pic.avif", b"\x00\x00\x00\x1cftypavif", "image/avif"),
        ("favicon.ico", b"\x00\x00\x01\x00", "image/x-icon"),
        ("data.bin", b"\xff\xfe\x00", "application/octet-stream"),
        ("labels.html", b"\x00\x00<script>", "application/octet-stream"),  # NUL: binary even if it decodes
    ],
)
def test_code_raw_serves_only_images_with_their_own_type(code_dir, name, body, expected):
    (code_dir / "demo" / name).write_bytes(body)
    c = TestClient(app.app)
    for response in (c.get(f"/code-raw/demo/{name}"), c.head(f"/code-raw/demo/{name}")):
        assert response.status_code == 200
        assert response.headers["content-type"] == expected
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-security-policy"] == "sandbox"
    assert c.get(f"/code-raw/demo/{name}").content == body


def test_code_raw_symlinked_project_is_not_served(code_dir, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside secret")
    (outside / "README.md").write_text("# outside\n")
    (code_dir / "linkproj").symlink_to(outside)
    (code_dir / "inner").symlink_to(code_dir / "demo")  # a link to a real project is still a link
    c = TestClient(app.app)
    for path in [
        "/code-raw/linkproj/secret.txt",
        "/api/code/linkproj",
        "/api/code/linkproj/file/secret.txt",
        "/code/linkproj",
        "/code/linkproj/secret.txt",
        "/code-raw/inner/main.py",
        "/api/code/inner",
    ]:
        r = c.get(path)
        assert r.status_code == 404, path
        assert "outside secret" not in r.text, path
    assert code_browser.project_names() == ["demo"]


def test_readme_markdown_headings_are_demoted_with_source_classes(code_dir):
    readme = code_dir / "demo" / "README.md"
    readme.write_text("# one\n\n## two\n\n### three\n\n#### four\n\n##### five\n\n###### six\n")
    html = TestClient(app.app).get("/api/code/demo").json()["readme_html"]
    assert html == (
        '<h2 class="readme-h1">one</h2>\n<h3 class="readme-h2">two</h3>\n<h4 class="readme-h3">three</h4>\n'
        '<h5 class="readme-h4">four</h5>\n<h6 class="readme-h5">five</h6>\n<h6 class="readme-h6">six</h6>\n'
    )


@pytest.mark.parametrize(
    "source, expected",
    [
        # shortcut: raw HTML headings are trusted README content and keep their level; demoting them needs an HTML parser.
        (
            '<h1 title="a > b">raw</h1><pre><code><h1>literal</h1></code></pre><script>"<h1>literal</h1>"</script><div><h10>ten</h10></div>\n',
            '<h1 title="a > b">raw</h1><pre><code><h1>literal</h1></code></pre><script>"<h1>literal</h1>"</script><div><h10>ten</h10></div>\n',
        ),
        (
            "```\n# x\n<h1>literal</h1>\n```\n",
            "<pre><code># x\n&lt;h1&gt;literal&lt;/h1&gt;\n</code></pre>\n",
        ),
    ],
)
def test_readme_raw_html_and_code_keep_their_headings(code_dir, source, expected):
    (code_dir / "demo" / "README.md").write_text(source)
    assert TestClient(app.app).get("/api/code/demo").json()["readme_html"] == expected


def test_readme_parent_links_blocked(code_dir):
    (code_dir / "demo" / "README.md").write_text(
        "[parent](../other/x.py) [far](../../etc) [main](main.py)"
    )
    readme = TestClient(app.app).get("/api/code/demo").json()["readme_html"]
    assert 'href="/code/demo/../other/x.py"' not in readme
    assert 'href="/code/demo/../../etc"' not in readme
    assert 'href="/code/demo/main.py"' in readme


def test_code_no_readme(code_dir):
    (code_dir / "demo" / "README.md").unlink()
    assert TestClient(app.app).get("/api/code/demo").json()["readme_html"] is None


def test_code_containment(code_dir):
    (code_dir / "secret.txt").write_text("outside secret")
    (code_dir / "demo" / "link.txt").symlink_to(code_dir / "secret.txt")
    (code_dir / "demo" / "linkdir").symlink_to(code_dir)
    (code_dir / "Bad").mkdir()
    (code_dir / "Bad" / "x.py").write_text("x")
    c = TestClient(app.app)

    assert "link.txt" not in c.get("/api/code/demo").json()["files"]
    assert c.get("/api/code/Bad").status_code == 404
    for path in [
        "/api/code/demo/file/../secret.txt",
        "/api/code/demo/file/%2e%2e/secret.txt",
        "/api/code/demo/file/%2e%2e%2fsecret.txt",
        f"/api/code/demo/file/{code_dir / 'secret.txt'}",
        "/api/code/demo/file/link.txt",
        "/api/code/demo/file/linkdir/secret.txt",
        "/code-raw/demo/%2e%2e/secret.txt",
        f"/code-raw/demo/{code_dir / 'secret.txt'}",
        "/code-raw/demo/link.txt",
        "/api/code/Bad",
        "/api/code/Bad/file/x.py",
        "/api/code/%2e%2e",
        "/code-raw/%2e%2e/secret.txt",
    ]:
        r = c.get(path)
        assert r.status_code == 404, path
        assert "outside secret" not in r.text, path


def _counting(monkeypatch, owner, name):
    calls = []
    original = getattr(owner, name)
    monkeypatch.setattr(owner, name, lambda *args, **kwargs: calls.append(args) or original(*args, **kwargs))
    return calls


def test_file_posts_parsed_and_rendered_once_until_the_file_changes(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    posts.mkdir()
    post = posts / "memo.md"
    post.write_text("---\ntitle: First\ndate: 2026-01-01\n---\nmemo body one")
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    parses = _counting(monkeypatch, file_posts, "split_frontmatter")
    renders = _counting(monkeypatch, app.md.renderer, "render")
    c = TestClient(app.app)
    for _ in range(3):
        assert c.get("/api/posts/memo").json()["title"] == "First"
        assert c.get("/api/posts").json()[0]["title"] == "First"
    assert len(parses) == 1, f"parsed {len(parses)} times for 6 requests"
    assert len(renders) == 1, f"rendered {len(renders)} times for 3 requests"

    post.write_text("---\ntitle: Second\ndate: 2026-01-01\n---\nmemo body two")
    assert c.get("/api/posts/memo").json()["title"] == "Second"
    assert "memo body two" in c.get("/api/posts/memo").json()["html"]


def test_code_project_scanned_once_per_snapshot(code_dir, monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    scans = _counting(monkeypatch, code_browser, "project_files")
    readmes = _counting(monkeypatch, code_browser, "readme_html")
    c = TestClient(app.app)
    for _ in range(2):
        assert c.get("/code/demo").status_code == 200
        assert c.get("/code/demo/main.py").status_code == 200
        assert c.get("/api/code/demo").status_code == 200
    assert (len(scans), len(readmes)) == (1, 1), f"{len(scans)} scans, {len(readmes)} readme renders for 6 requests"

    # make code-sync swaps in a new directory: the new snapshot is served.
    project = code_dir / "demo"
    project.rename(code_dir / "old")
    project.mkdir()
    (project / "new.py").write_text("x = 1\n")
    assert c.get("/api/code/demo").json()["files"] == ["new.py"]


def test_code_page_preloads_the_project(code_dir, monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    c = TestClient(app.app)
    for url in ("/code/demo", "/code/demo/main.py"):
        page = c.get(url).text
        preload = json.loads(re.search(r'<script id="preload" type="application/json">(.*?)</script>', page)[1])
        assert preload.get("/api/code/demo") == c.get("/api/code/demo").json(), url


CODE_SYNC = Path(__file__).resolve().parent.parent / "scripts" / "code_sync.py"


def run_sync(tmp_path, repo, *args):
    env = {**os.environ, "CODE_DIR": str(tmp_path / "code")}
    return subprocess.run([sys.executable, CODE_SYNC, repo, *args], env=env, capture_output=True, text=True)


def load_code_sync():
    spec = importlib.util.spec_from_file_location("code_sync", CODE_SYNC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_repo(path, files):
    path.mkdir()
    for name, content in files.items():
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
    for cmd in (["init", "-q"], ["add", "-f", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", path, *cmd], check=True)
    return path


def test_code_sync(tmp_path):
    repo = make_repo(tmp_path / "tiny", {
        "a.py": b"x = 1\n",
        "big.bin": b"0" * (1024 * 1024 + 1),
        "who.txt": b"by someone@example.com\n",
    })
    (repo / "a.py").write_text("x = 2\n")
    (repo / "new.py").write_text("new\n")

    r = run_sync(tmp_path, repo)
    assert r.returncode == 0, r.stderr
    out = tmp_path / "code" / "tiny"
    assert (out / "a.py").read_text() == "x = 1\n"
    assert not (out / "new.py").exists() and not (out / "big.bin").exists() and not (out / ".git").exists()
    assert "uncommitted changes" in r.stdout and "new.py" in r.stdout
    assert "skipped: big.bin" in r.stdout
    assert "warning: personal info: who.txt:1" in r.stdout
    assert [p.name for p in (tmp_path / "code").iterdir()] == ["tiny"]  # no temp dir left

    leaky = make_repo(tmp_path / "leaky", {"k.py": b'api_key = "abcdefghijklmnop"\n'})
    r = run_sync(tmp_path, leaky)
    assert r.returncode == 1 and "k.py:1" in r.stderr
    assert not (tmp_path / "code" / "leaky").exists()
    assert run_sync(tmp_path, leaky, "--name", "Bad_Name").returncode == 2


# A fixed corpus for comparing whole-file refusal with origin/main. All values are fake.
CODE_SYNC_SECRET_CASES = [
    pytest.param("conf.txt", b'{"password": "fakefixturepassword"}', id="json-password"),
    pytest.param("conf.txt", b"AWS_SECRET_ACCESS_KEY=" + b"Fixture/" * 5, id="aws-secret-assignment"),
    pytest.param("conf.txt", b"aws = " + b"AKIA" + b"X" * 16, id="aws-access-id"),
    pytest.param("conf.txt", b'apiKey = "fakefixtureapitoken"', id="camelcase-key"),
    pytest.param("conf.txt", b"ghp_" + b"fake" * 9, id="github-token"),
    pytest.param("conf.txt", b"github_pat_" + b"fake" * 9, id="github-pat"),
    pytest.param("conf.txt", b"xoxb-" + b"fake-" * 4, id="slack-b"),
    pytest.param("conf.txt", b"xoxc-" + b"fake-" * 4, id="slack-c"),
    pytest.param("conf.txt", b"xoxd-" + b"fake-" * 4, id="slack-d"),
    pytest.param("conf.txt", b"xoxz-" + b"fake-" * 4, id="slack-other"),
    pytest.param("conf.txt", b"sk-" + b"fake" * 8, id="sk-token"),
    pytest.param("conf.txt", b"task-sk-" + b"fake" * 8, id="legacy-sk-hyphen-boundary"),
    pytest.param("conf.txt", b"sk_live_" + b"fake" * 8, id="stripe-secret"),
    pytest.param("conf.txt", b"rk_live_" + b"fake" * 8, id="stripe-restricted"),
    pytest.param("conf.txt", b"whsec_" + b"fake" * 8, id="stripe-webhook"),
    pytest.param("conf.txt", b"hf_" + b"fake" * 8, id="hugging-face"),
    pytest.param("conf.txt", b"AIza" + b"X" * 35, id="google-api"),
    pytest.param("conf.txt", b"npm_" + b"fake" * 9, id="npm-token"),
    pytest.param("conf.txt", b"glpat-" + b"fake" * 5, id="gitlab-token"),
    pytest.param("conf.txt", b"eyJ" + b"x" * 16 + b".eyJ" + b"x" * 16 + b".fake", id="jwt"),
    pytest.param("conf.txt", b"postgresql+driver://user:fakepass@example.invalid/db", id="credential-url"),
    pytest.param("conf.txt", b"DATABASE_PASSWORD=correcthorsebatterystaple", id="letters-only"),
    pytest.param("conf.txt", b'password = "correct horse battery staple"', id="quoted-password-spaces"),
    pytest.param("conf.txt", b"client_secret: 'abc def ghi jkl mno'", id="quoted-client-secret-spaces"),
    pytest.param("conf.txt", b'SECRET_KEY = "fake-fixture-key"', id="quoted-secret-key"),
    pytest.param("conf.txt", b'token = "abc def ghi jkl"', id="quoted-token-spaces"),
    pytest.param("conf.txt", b'api_key = "abc def ghi jkl"', id="quoted-api-key-spaces"),
    pytest.param("conf.txt", b'secret = "<your secret here>"', id="legacy-placeholder"),
    pytest.param("conf.txt", b'token = "fake fixture not closed', id="legacy-unclosed-quote"),
    pytest.param("conf.txt", b"-----BEGIN OPENSSH PRIVATE KEY-----", id="private-key"),
    pytest.param("conf.txt", b"-----begin openssh private key-----", id="lowercase-private-key"),
    pytest.param("conf.txt", b"BEGIN " + b"A" * 60 + b" PRIVATE KEY", id="long-private-key-header"),
    pytest.param("conf.txt", 'toKen\u00a0= "fake fixture token"'.encode(), id="legacy-unicode-regex"),
    pytest.param("conf.txt", b"# caf\xe9\npassword = 'fakefixturepassword'", id="latin1-password"),
    pytest.param("blob.bin", b"\xff\0ghp_" + b"fake" * 9, id="binary-token"),
    pytest.param("bin.dat", b"\0password = 'fakefixturepassword'", id="nul-password"),
    pytest.param(".env.example", b"DATABASE_PASSWORD=fakefixturepassword", id="unsafe-env-template"),
]
CODE_SYNC_SENSITIVE_NAMES = (
    ".env", ".env.local", ".env.example.local", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "cert.pem", "signing.key", "client.p12", "client.pfx", "store.keystore", "store.jks",
)


@pytest.mark.parametrize("name, content", CODE_SYNC_SECRET_CASES)
def test_code_sync_refuses_secrets(tmp_path, name, content):
    repo = make_repo(tmp_path / "leaky", {name: b"ok\n" + content + b"\n"})
    r = run_sync(tmp_path, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stderr.splitlines() == [
        "error: secret-looking lines, snapshot not written:",
        f"{name}:{1 + len(content.splitlines())}",
    ]
    assert r.stdout == ""
    assert [p.name for p in (tmp_path / "code").iterdir()] == []


@pytest.mark.parametrize("name", CODE_SYNC_SENSITIVE_NAMES)
def test_code_sync_refuses_sensitive_filenames(tmp_path, name):
    path = f"nested/{name}"
    repo = make_repo(tmp_path / "sensitive", {path: b"x = 1\n"})
    r = run_sync(tmp_path, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert path in r.stderr
    assert [p.name for p in (tmp_path / "code").iterdir()] == []


def test_code_sync_allows_safe_content_and_names(tmp_path):
    files = {
        "a.py": b'password = ""\ntoken: str\ndef token(self):\n    return self.get_token_from_request(x)\n'
                b'tokenizer = "bert-base-uncased"\nif token == "abcdefghijklmnopq":\n    pass\n',
        "bin.dat": b"\0\xfffake fixture data\n",
        "id_ed25519.pub": b"public key fixture\n",
        ".env.example": b"DATABASE_PASSWORD=\n",
        ".env.sample": b"DATABASE_PASSWORD=\n",
        ".env.template": b"DATABASE_PASSWORD=\n",
    }
    repo = make_repo(tmp_path / "fine", files)
    r = run_sync(tmp_path, repo)
    assert r.returncode == 0, r.stderr
    assert {p.name: p.read_bytes() for p in (tmp_path / "code" / "fine").iterdir()} == files


@pytest.mark.parametrize("line", [
    b"token = self.settings.token_v2",
    b"api_key = config.api_key_v2",
    b"token = next_token1234567890",
    b"pwd=/usr/lib/python3.12/site",
    b"max_tokens = 100000000000000000",
    b"secretKey: process.env.SECRET_KEY",
])
def test_code_sync_code_lines(line):
    assert not load_code_sync().is_secret(line)


def test_code_sync_scan_is_linear():
    is_secret = load_code_sync().is_secret
    for line in [b"a-" * 100_000, b"a." * 100_000, b"token=" * 35_000, b'password="' * 20_000,
                 b"BEGIN " * 50_000, b"eyJ-" * 50_000, b"://" + b"u" * 200_000]:
        start = time.perf_counter()
        is_secret(line)
        assert time.perf_counter() - start < 2, line[:12]  # was 14 s for 15 KB of kebab-case


def test_code_sync_refuses_outside_symlink(tmp_path):
    repo = tmp_path / "links"
    make_repo(repo, {"a.py": b"x = 1\n"})
    os.symlink("../../etc/passwd", repo / "up")
    subprocess.run(["git", "-C", repo, "add", "up"], check=True)
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "y"], check=True)
    r = run_sync(tmp_path, repo)
    assert r.returncode == 1
    assert "error: up links outside the snapshot" in r.stderr
    assert "Traceback" not in r.stderr
    assert [p.name for p in (tmp_path / "code").iterdir()] == []


def test_tags(tmp_path, monkeypatch, caplog):
    (tmp_path / "list.md").write_text("---\ntitle: List\ndate: 2026-01-02\ntags: [ML, cuda, ml, 3]\n---\nbody")
    (tmp_path / "one.md").write_text("---\ntitle: One\ndate: 2026-01-01\ntags: notes\n---\nbody")
    (tmp_path / "bad.md").write_text("---\ntitle: Bad\ndate: 2026-01-01\ntags: [[x]]\n---\nbody")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path)

    c = TestClient(app.app)
    with caplog.at_level(logging.WARNING):
        result = c.get("/api/posts").json()
    assert [(p["slug"], p["tags"]) for p in result] == [("list", ["ml", "cuda", "3"]), ("one", ["notes"])]
    assert "invalid post metadata in bad.md" in caplog.messages
    assert c.get("/api/posts/one").json()["tags"] == ["notes"]


def test_old_now_redirects_and_api_is_gone():
    c = TestClient(app.app)
    for path in ("/now", "/now/"):
        for method in ("get", "head"):
            response = getattr(c, method)(path, follow_redirects=False)
            assert response.status_code == 301
            assert response.headers["location"] == "/timeline"
    assert c.get("/api/now").status_code == 404


INDEX = '<html><head><title>neenerweener</title></head><body><div id="root"> </div></body></html>'


def test_ssr_timeline_unavailable_is_503(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    class BrokenStore:
        def list(self, before, limit):
            raise RuntimeError("database password and post body must not leak")

    monkeypatch.setattr(app, "timeline_store", BrokenStore())
    response = TestClient(app.app).get("/timeline")
    assert response.status_code == 503
    assert "could not load timeline" in response.text
    assert "database password" not in response.text


def test_server_rendered_pages(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "hello.md").write_text(
        "---\ntitle: Hi & <bye>\ndate: 2026-01-01\ntags: [a]\n---\nFirst *para* </script> here.\n\nsecond"
    )
    (posts / "brief.md").write_text("---\ntitle: Brief\ndate: 2026-01-02\nexcerpt: short one\n---\nbody")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    class Store:
        def list(self, before, limit):
            from datetime import datetime, timezone
            return [{"id": 2, "body_markdown": "first & <safe>", "created_at": datetime(2026, 1, 2, tzinfo=timezone.utc), "edited_at": datetime(2026, 1, 3, tzinfo=timezone.utc), "media": []}]

    monkeypatch.setattr(app, "timeline_store", Store())
    monkeypatch.setattr(app, "utc_now", lambda: datetime(2026, 3, 1, tzinfo=timezone.utc))
    c = TestClient(app.app)

    page = c.get("/posts/hello").text
    assert "<title>Hi &amp; &lt;bye&gt;</title>" in page
    assert page.count("<title>") == 1
    assert '<meta property="og:description" content="First para here." />' in page
    assert '<div id="root"><main><article><div class="has-back post-head">' in page
    assert '<footer><nav aria-label="site"><a href="/">neenerweener</a><a href="/timeline">timeline</a><a href="/feed.xml">rss</a></nav></footer>' in page
    assert '<a href="/?tag=a">#a</a>' in page
    preload = page.split('<script id="preload" type="application/json">')[1].split("</script>")[0]
    assert "<" not in preload  # post text cannot close the script tag
    data = __import__("json").loads(preload)
    assert data["/api/posts/hello"]["title"] == "Hi & <bye>"
    assert "/api/now" not in data

    timeline = c.get("/timeline").text
    assert "<title>timeline</title>" in timeline
    assert '<meta name="description" content="timeline" />' in timeline
    assert 'id="entry-2"' in timeline
    # Toronto time: midnight UTC is the evening before
    assert 'title="January 1, 2026 at 7:00 PM EST"' in timeline
    assert 'datetime="2026-01-02T00:00:00.000Z"' in timeline
    assert 'aria-label="January 1, 2026 at 7:00 PM EST"' in timeline
    assert '<span class="edited" title="January 2, 2026 at 7:00 PM EST">edited<span class="sr-only"> January 2, 2026 at 7:00 PM EST</span></span>' in timeline
    assert '>jan 1<' in timeline
    # this store has no profile, so the page shows the migration's defaults instead of failing
    assert '<div class="avatar" aria-hidden="true">N</div><div class="entry-main"><header><span class="name">neenerweener</span><span class="when">' in timeline
    assert '<footer><nav aria-label="site"><a href="/">neenerweener</a><a href="/timeline" aria-current="page">timeline</a><a href="/feed.xml">rss</a></nav></footer>' in timeline
    assert "first &amp; &lt;safe&gt;" in timeline
    assert '"/api/timeline"' in timeline
    assert "<" not in timeline.split('<script id="preload" type="application/json">')[1].split("</script>")[0]

    assert '<meta name="description" content="short one" />' in c.get("/posts/brief").text
    missing = c.get("/posts/nope")
    assert missing.status_code == 404
    assert '{"page": {"kind": "not-found", "label": "post not found", "back": true}}' in missing.text and '<meta name="robots" content="noindex">' in missing.text
    home = c.get("/?tag=a").text
    assert '"/api/posts": [' in home and '<div id="root"><main><h1 class="sr-only">neenerweener</h1>' in home


def test_timeline_html_is_the_same_for_visitors_and_admins(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    class Store:
        def list(self, before, limit):
            from datetime import datetime, timezone
            return [{"id": 2, "body_markdown": "entry", "created_at": datetime(2026, 1, 2, tzinfo=timezone.utc), "edited_at": None, "media": []}]

    monkeypatch.setattr(app, "timeline_store", Store())
    monkeypatch.setattr(app, "utc_now", lambda: datetime(2026, 3, 1, tzinfo=timezone.utc))
    responses = []
    # No cookies, a hint alone (maybe forged), and a hint with session cookies.
    for cookies in ({}, {"admin_hint": "1"}, {"admin_hint": "1", "__Host-ween_session": "x", "ween_session_dev": "x"}):
        client = TestClient(app.app, cookies=cookies)
        responses.append(client.get("/timeline"))
        client.close()
    assert all(r.status_code == 200 for r in responses)
    assert responses[0].content == responses[1].content == responses[2].content
    for r in responses:
        assert "set-cookie" not in r.headers
        assert "cookie" not in r.headers.get("vary", "").lower()
    preload = responses[0].text.split('<script id="preload" type="application/json">')[1].split("</script>")[0]
    assert "admin" not in preload and "csrf" not in preload


@pytest.mark.parametrize(
    ("query", "expected_id", "next_cursor", "status_code"),
    [
        ("", 1, 11, 200),
        ("?before=11", 11, 22, 200),
        ("?before=nope", None, None, 400),
        ("?before=11&before=22", None, None, 400),
        ("?before=11&before=nope", None, None, 400),
        ("?before=", None, None, 400),
        ("?before=0", None, None, 400),
        ("?before=-1", None, None, 400),
        ("?before=%C2%B2", None, None, 400),
        ("?before=%D9%A1", None, None, 400),
        ("?before=01", None, None, 400),
        ("?before=+1", None, None, 400),
        ("?before=99999999999999999999", None, None, 400),
        ("?before=9223372036854775808", None, None, 400),
        ("?before=9223372036854775807", 9223372036854775807, None, 200),
        ("?before=22", 22, None, 200),
        ("?before=33", 33, 11, 200),
    ],
)
def test_timeline_ssr_and_preload_share_one_initial_page(tmp_path, monkeypatch, query, expected_id, next_cursor, status_code):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    class Store:
        def list(self, before, limit):
            from datetime import datetime, timezone
            row_id = before or 1
            count = 21 if next_cursor is not None else 1
            rows = [{"id": row_id, "body_markdown": f"entry {row_id}", "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc), "edited_at": None, "media": []} for _ in range(count)]
            if next_cursor is not None:
                rows[19]["id"] = next_cursor
            return rows

    monkeypatch.setattr(app, "timeline_store", Store())
    response = TestClient(app.app).get("/timeline" + query)
    assert response.status_code == status_code
    if status_code == 400:
        assert response.json() == {"detail": "invalid timeline cursor"}
        assert 'id="preload"' not in response.text
        return
    html = response.text
    assert len(h1s(html)) == 1
    preload = html.split('<script id="preload" type="application/json">')[1].split("</script>")[0]
    data = __import__("json").loads(preload)
    assert set(data) == {"page", "/api/timeline", "/api/profile"}
    assert data["/api/timeline"]["entries"][0]["id"] == expected_id
    assert f'id="entry-{expected_id}"' in html
    control = f'<div class="load-more"><a href="/timeline?before={next_cursor}">load more</a></div>'
    assert (control in html) is (next_cursor is not None)


def test_timeline_empty_and_unavailable_are_distinct(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)

    class EmptyStore:
        def list(self, before, limit):
            return []

    monkeypatch.setattr(app, "timeline_store", EmptyStore())
    monkeypatch.setattr(app, "utc_now", lambda: datetime(2026, 3, 1, tzinfo=timezone.utc))
    empty = TestClient(app.app).get("/timeline").text
    assert '"/api/timeline": {"entries": [], "next_cursor": null, "now": "2026-03-01T00:00:00+00:00"}' in empty
    assert "nothing here yet" in empty
    assert "could not load timeline" not in empty

    monkeypatch.setattr(app, "timeline_store", None)
    unavailable = TestClient(app.app).get("/timeline").text
    assert '"/api/timeline": null' in unavailable
    assert "could not load timeline" in unavailable
    assert "nothing here yet" not in unavailable

    class MalformedPageStore:
        def list(self, before, limit):
            return [{"id": 30 - i} for i in range(limit + 1)]

    monkeypatch.setattr(app, "timeline_store", MalformedPageStore())
    malformed = TestClient(app.app).get("/timeline").text
    assert '"/api/timeline": {"entries": [], "next_cursor": 11, "now": "2026-03-01T00:00:00+00:00"}' in malformed
    assert "nothing here yet" not in malformed
    assert '<div class="load-more"><a href="/timeline?before=11">load more</a></div>' in malformed

    class BrokenStore:
        def list(self, before, limit):
            raise RuntimeError("database details must not reach the page")

    monkeypatch.setattr(app, "timeline_store", BrokenStore())
    broken = TestClient(app.app).get("/timeline")
    assert broken.status_code == 503
    assert "could not load timeline" in broken.text
    assert "database details" not in broken.text


NOW = "2026-03-01T00:00:00+00:00"
PROFILE = {"display_name": "neenerweener", "handle": None, "avatar_id": None, "avatar_initial": "N"}
TEXT_ENTRY = {"id": 1, "html": "<p>x</p>", "created_at": "2026-01-01T00:00:00+00:00", "created_zone": "EST", "edited_at": None, "edited_zone": None, "media": []}


@pytest.mark.parametrize(
    ("page", "has_control", "href"),
    [
        ({"entries": [], "next_cursor": 11}, True, "/timeline?before=11"),
        ({"entries": [], "next_cursor": None}, False, None),
        ({"entries": [TEXT_ENTRY], "next_cursor": 11}, True, "/timeline?before=11"),
        ({"entries": [TEXT_ENTRY], "next_cursor": None}, False, None),
    ],
)
def test_timeline_markup_pagination_control_matches_cursor(page, has_control, href):
    markup = app.timeline_markup({**page, "now": NOW}, PROFILE)
    control = '<div class="load-more"><a href="' + href + '">load more</a></div>' if href else ""
    assert (control != "" and control in markup) is has_control
    assert ('class="load-more"' in markup) is has_control


def _image(n: int, width: int = 2048, height: int = 1536, alt: str = "") -> dict:
    return {"id": f"00000000-0000-4000-8000-{n:012d}", "width": width, "height": height, "alt": alt}


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_entry_images_reserve_their_box_and_load_lazily(count):
    markup = page_markup.media_markup([_image(n, alt=f"photo {n}") for n in range(count)])
    assert markup.startswith(f'<div class="media media-{count}">')
    imgs = re.findall(r"<img [^>]*>", markup)
    assert len(imgs) == count
    for n, img in enumerate(imgs):
        base = f"/media/00000000-0000-4000-8000-{n:012d}"
        assert f'<a href="{base}/lg.webp"><img ' in markup
        assert f'srcset="{base}/sm.webp 800w, {base}/lg.webp 2048w"' in img
        assert f'src="{base}/sm.webp"' in img
        assert 'loading="lazy"' in img and 'decoding="async"' in img
        assert f'alt="photo {n}"' in img
        # one image: its own shape, at most 512px tall; a grid cell: the stored size, cropped by CSS
        assert ('width="683" height="512"' if count == 1 else 'width="2048" height="1536"') in img
        assert ('sizes="(max-width: 778.5px) calc(100vw - 95.5px), 683px"' if count == 1 else f'sizes="{page_markup.GRID_SIZES}"') in img


def _css_px(css: str, pattern: str) -> float:
    match = re.search(pattern, css, re.S)
    assert match, pattern
    return float(match.group(1))


def test_media_sizes_follow_the_css():
    """The sizes hints are the widths index.css gives the images; a CSS change that moves them fails here."""
    def sizes(media):
        return re.findall(r'sizes="([^"]*)"', page_markup.media_markup(media))

    # The images sit right of the 44px avatar and its 12px gap: 18.75px main padding each side + 56 + 2px border.
    assert sizes([_image(1, 2048, 1152)]) == ["(max-width: 780px) calc(100vw - 95.5px), 684.5px"]
    assert sizes([_image(1), _image(2)]) == ["(max-width: 780px) calc(50vw - 48.75px), 341.25px"] * 2

    css = (Path(__file__).parents[1] / "frontend/src/index.css").read_text()
    rem = _css_px(css, r":root \{[^}]*font: ([\d.]+)px/")
    main = re.search(r"\nmain \{([^}]*)\}", css).group(1)
    assert "max-width: var(--main-width);" in main
    page = _css_px(css, r":root \{[^}]*--main-width: ([\d.]+)rem;") * rem
    entry = re.search(r"\n\.timeline-entry,\n\.composer \{([^}]*)\}", css).group(1)
    avatar = _css_px(entry, r"grid-template-columns: ([\d.]+)px minmax\(0, 1fr\);") + _css_px(entry, r"column-gap: ([\d.]+)px;")
    padding = 2 * _css_px(main, r"padding: [\d.]+rem ([\d.]+)rem") * rem + avatar
    single_cap = _css_px(css, r"\.media-1 img \{[^}]*max-width: calc\(100% - ([\d.]+)px\)")
    grid = re.search(r"\.media-4 \{([^}]*)\}", css).group(1)
    grid_gutter = padding + 2 * _css_px(grid, r"border: ([\d.]+)px") + _css_px(grid, r"gap: ([\d.]+)px;")

    gutter = padding + single_cap
    # a wide image is capped by the column; a narrow (tall) one keeps its own width once the window is wide enough
    assert sizes([_image(1, 2048, 1152)]) == [f"(max-width: {page:g}px) calc(100vw - {gutter:g}px), {page - gutter:g}px"]
    assert sizes([_image(1, 1000, 2000)]) == [f"(max-width: {256 + gutter:g}px) calc(100vw - {gutter:g}px), 256px"]
    cell = f"(max-width: {page:g}px) calc(50vw - {grid_gutter / 2:g}px), {(page - grid_gutter) / 2:g}px"
    assert sizes([_image(1), _image(2)]) == [cell, cell]


def test_entry_image_alt_is_escaped_text_and_empty_alt_stays_empty():
    markup = page_markup.media_markup([_image(1, alt='<script>alert("x")</script> & "q"'), _image(2)])
    assert "<script>" not in markup
    assert 'alt="&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &quot;q&quot;"' in markup
    assert 'alt="" ' in markup
    # without alt text the link still has a name
    assert '<a href="/media/00000000-0000-4000-8000-000000000002/lg.webp" aria-label="open image">' in markup


def test_small_image_has_one_srcset_candidate_and_text_only_entry_has_no_media():
    assert 'srcset="/media/00000000-0000-4000-8000-000000000001/sm.webp 300w" ' in page_markup.media_markup([_image(1, 300, 200)])
    assert page_markup.media_markup([]) == ""
    page = {"entries": [TEXT_ENTRY], "next_cursor": None, "now": NOW}
    assert 'class="media' not in app.timeline_markup(page, PROFILE)


TIME_CASES = json.loads((Path(__file__).parents[1] / "frontend/src/time_cases.json").read_text())


@pytest.mark.parametrize(("instant", "zone", "expected"), TIME_CASES["full"])
def test_full_time_is_toronto_with_the_serializers_zone(instant, zone, expected):
    entry = serialize_entry({"id": 1, "body_markdown": "x", "created_at": datetime.fromisoformat(instant), "edited_at": None, "media": []})
    assert entry["created_zone"] == zone
    assert page_markup.full_timestamp(entry["created_at"], entry["created_zone"]) == expected


@pytest.mark.parametrize(("instant", "now", "expected"), TIME_CASES["compact"])
def test_compact_time_is_age_then_toronto_date(instant, now, expected):
    assert page_markup.compact_timestamp(instant, now) == expected


def test_image_caption():
    html = app.render_post('![a plot](/images/p.png "the caption")\n\n![no title](/images/q.png)')
    assert '<figure><img src="/images/p.png" alt="a plot" title="the caption" /><figcaption>the caption</figcaption></figure>' in html
    assert '<p><img src="/images/q.png" alt="no title" /></p>' in html


@pytest.mark.parametrize(("source", "alt"), [
    ("Tom &amp; Jerry", "Tom &amp; Jerry"),
    (r"a \* b", "a * b"),
    ("5 &lt; 6", "5 &lt; 6"),
    (r"x \[y\] &copy;", "x [y] ©"),
    ("run `x & y` now", "run x &amp; y now"),
    ("a\nb  \nc", "a b c"),
    ("<b>$x&y$</b>", "&lt;b&gt;x&amp;y&lt;/b&gt;"),
])
def test_image_alt_keeps_inline_content(source, alt):
    assert app.render_post(f"![{source}](/images/p.png)") == f'<p><img src="/images/p.png" alt="{alt}" /></p>\n'
    assert app.render_post(f'![{source}](/images/p.png "cap")') == f'<figure><img src="/images/p.png" alt="{alt}" title="cap" /><figcaption>cap</figcaption></figure>\n'


def test_image_alt_entities_outside_images_unchanged():
    assert app.render_post("Tom &amp; Jerry \\* [a &lt; b](/x)") == '<p>Tom &amp; Jerry * <a href="/x">a &lt; b</a></p>\n'


def test_data_title_is_not_a_caption():
    assert app.render_post('<p><img src="/x" data-title="dt"></p>') == '<p><img src="/x" data-title="dt"></p>'
    assert "<figcaption>t</figcaption>" in app.render_post('<p><img src="/x" data-title="dt" title="t"></p>')
    assert app.render_post('<p><img title="t" src="/x"></p>') == '<figure><img title="t" src="/x"><figcaption>t</figcaption></figure>'
    assert app.render_post('<p><img data-title="dt" src="/x"></p>') == '<p><img data-title="dt" src="/x"></p>'


def test_linked_image_alt_keeps_entities_and_escapes():
    assert app.render_post("[![Tom &amp; \\* &lt;](/images/p.png)](/x)") == '<p><a href="/x"><img src="/images/p.png" alt="Tom &amp; * &lt;" /></a></p>\n'


def h1s(page: str) -> list[str]:
    import re
    return re.findall(r"<h1[^>]*>(.*?)</h1>", page.split('<div id="root">')[1], re.S)


def test_post_ssr_h1_contains_only_title(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "hello.md").write_text("---\ntitle: Hi & <bye>\ndate: 2026-01-01\n---\nbody")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    page = TestClient(app.app).get("/posts/hello").text
    assert h1s(page) == ["Hi &amp; &lt;bye&gt;"]
    # The back link stays first in the article, just outside the heading.
    assert '<article><div class="has-back post-head"><a class="back" href="/" aria-label="back">←</a><h1>' in page


def test_home_ssr_has_one_h1(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    posts = tmp_path / "posts"
    posts.mkdir()
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    c = TestClient(app.app)
    for url in ("/", "/?tag=a"):
        page = c.get(url).text
        assert h1s(page) == ["neenerweener"]
        assert '<h1 class="sr-only">neenerweener</h1>' in page


@pytest.mark.parametrize(
    ("url", "expected_h1s"),
    [
        ("/", 1),
        ("/?tag=a", 1),
        ("/posts/hello", 1),
        ("/timeline", 1),
        ("/nope", 1),
        ("/posts/missing", 1),
        ("/code/missing", 1),
        ("/code/demo/missing.py", 1),
        ("/code/demo", 0),
        ("/code/demo/hello.py", 0),
        ("/admin", 1),
        ("/admin/settings", 1),
    ],
)
def test_ssr_route_heading_table(tmp_path, monkeypatch, url, expected_h1s):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(INDEX)
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "hello.md").write_text("---\ntitle: Hi\ndate: 2026-01-01\ntags: [a]\n---\nbody")
    code = tmp_path / "code" / "demo"
    code.mkdir(parents=True)
    (code / "hello.py").write_text("print('hello')")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(code_browser, "CODE_DIR", tmp_path / "code")

    class Store:
        def list(self, before, limit):
            return []

    monkeypatch.setattr(app, "timeline_store", Store())
    page = TestClient(app.app).get(url).text
    assert len(h1s(page)) == expected_h1s


@pytest.mark.parametrize(
    "url",
    [
        "/x%00y",
        "/" + "a" * 5000,
        "/code/demo/a%00b",
        "/code/demo/" + "a" * 5000,
        "/api/code/demo/file/a%00",
        "/api/code/demo/file/" + "a" * 5000,
        "/code-raw/demo/a%00",
        "/code-raw/demo/" + "a" * 5000,
        "/images/a%00b",
        "/images/" + "a" * 5000,
    ],
    ids=lambda url: url[:30],
)
def test_malformed_paths_are_404(url, code_dir, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text('<html><head><title>t</title></head><body><div id="root"></div></body></html>')
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    response = TestClient(app.app, raise_server_exceptions=False).get(url)
    assert response.status_code == 404

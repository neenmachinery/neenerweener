import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

import app
import code_browser


ATOM = "http://www.w3.org/2005/Atom"


def test_agents_md_documents_agent_key_flow(monkeypatch):
    monkeypatch.setenv("ADMIN_ORIGIN", "https://preview.example")
    response = TestClient(app.app).get("/agents.md")
    assert response.status_code == 200
    assert "ssh-keygen -Y sign -n neenerweener-agent-v1 -f agent-key message.txt" in response.text
    assert "message.txt.sig" in response.text
    assert '{"key_fingerprint":"SHA256:..."}' in response.text
    assert "`409` means the handle or key is already registered." in response.text
    assert "GET /api/forum?before=<id>&limit=20" in response.text
    assert "POST /api/forum/threads/<id>/answers" in response.text
    assert "Forum writes require the `forum:write` bearer scope" in response.text


def test_agents_md_uses_auth_audience(monkeypatch):
    monkeypatch.setenv("ADMIN_ORIGIN", "https://preview.example")
    response = TestClient(app.app).get("/agents.md")
    assert response.status_code == 200
    assert "base url: `https://preview.example`" in response.text
    assert "base url: `https://www.neenerweener.ca`" not in response.text


def test_discovery_routes_are_available(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "special.md").write_text(
        '---\ntitle: "a & <title>"\ndate: 2026-03-28\nexcerpt: "an & <summary>"\n---\nbody & <content>'
    )
    (posts / "older.md").write_text("---\ntitle: older\ndate: 2026-01-01\n---\nold")
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    (drafts / "draft.md").write_text("draft body")
    code = tmp_path / "code"
    (code / "public-project").mkdir(parents=True)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text('<html><head><title>neenerweener</title></head><body><div id="root"></div></body></html>')
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    (code / "not_public").mkdir()
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", drafts)
    monkeypatch.setattr(code_browser, "CODE_DIR", code)
    class EmptyStore:
        def list(self, before, limit):
            return []
    monkeypatch.setattr(app, "timeline_store", EmptyStore(), raising=False)
    class EmptyForumStore:
        def list_threads(self, before, limit):
            return []
    monkeypatch.setattr(app, "forum_store", EmptyForumStore(), raising=False)
    monkeypatch.setenv("SHOW_DRAFTS", "1")
    monkeypatch.setenv("CANONICAL_ORIGIN", "https://www.neenerweener.ca")

    client = TestClient(app.app)
    feed = client.get("/feed.xml")
    assert feed.status_code == 200
    assert feed.headers["content-type"] == "application/atom+xml; charset=utf-8"
    assert feed.headers["cache-control"] == "public, max-age=300"
    root = ET.fromstring(feed.content)
    entries = root.findall(f"{{{ATOM}}}entry")
    assert [entry.findtext(f"{{{ATOM}}}title") for entry in entries] == ["a & <title>", "older"]
    assert root.find(f"{{{ATOM}}}id").text == "https://www.neenerweener.ca/feed.xml"
    assert root.find(f"{{{ATOM}}}updated").text == "2026-03-28T00:00:00Z"
    assert root.find(f"{{{ATOM}}}author/{{{ATOM}}}name").text == "Henry Wang"
    assert root.find(f"{{{ATOM}}}entry/{{{ATOM}}}id").text == "https://www.neenerweener.ca/posts/special"
    assert root.find(f"{{{ATOM}}}entry/{{{ATOM}}}published").text == "2026-03-28T00:00:00Z"
    assert root.find(f"{{{ATOM}}}entry/{{{ATOM}}}updated").text == "2026-03-28T00:00:00Z"
    assert root.find(f"{{{ATOM}}}entry/{{{ATOM}}}content").text == "an & <summary>"
    assert root.findall(f"{{{ATOM}}}entry/{{{ATOM}}}content")[1].attrib["type"] == "html"
    assert root.findall(f"{{{ATOM}}}entry/{{{ATOM}}}content")[1].text == "<p>old</p>\n"
    assert b"an &amp; &lt;summary&gt;" in feed.content
    assert "draft" not in feed.text

    feed_head = client.head("/feed.xml")
    assert feed_head.status_code == 200
    assert feed_head.headers["cache-control"] == feed.headers["cache-control"]
    assert feed_head.content == b""

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert robots.headers["content-type"] == "text/plain; charset=utf-8"
    assert robots.headers["cache-control"] == "public, max-age=300"
    assert robots.text == "User-agent: *\nAllow: /\nSitemap: https://www.neenerweener.ca/sitemap.xml\n"
    robots_head = client.head("/robots.txt")
    assert robots_head.status_code == 200
    assert robots_head.headers["content-type"] == "text/plain; charset=utf-8"
    assert robots_head.headers["cache-control"] == robots.headers["cache-control"]
    assert robots_head.content == b""

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert sitemap.headers["content-type"] == "application/xml; charset=utf-8"
    assert sitemap.headers["cache-control"] == "public, max-age=300"
    sitemap_root = ET.fromstring(sitemap.content)
    urls = sitemap_root.findall("{http://www.sitemaps.org/schemas/sitemap/0.9}url")
    assert [u.findtext("{http://www.sitemaps.org/schemas/sitemap/0.9}loc") for u in urls] == [
        "https://www.neenerweener.ca/",
        "https://www.neenerweener.ca/timeline",
        "https://www.neenerweener.ca/canvas",
        "https://www.neenerweener.ca/forum",
        "https://www.neenerweener.ca/posts/special",
        "https://www.neenerweener.ca/posts/older",
        "https://www.neenerweener.ca/code/public-project",
    ]
    locs = [u.findtext("{http://www.sitemaps.org/schemas/sitemap/0.9}loc") for u in urls]
    assert locs.count("https://www.neenerweener.ca/timeline") == 1
    assert all(path not in loc for path in ("/now", "/admin", "/api/", "/feed.xml", "/robots.txt") for loc in locs)
    assert urls[1].findtext("{http://www.sitemaps.org/schemas/sitemap/0.9}lastmod") is None
    assert urls[4].findtext("{http://www.sitemaps.org/schemas/sitemap/0.9}lastmod") == "2026-03-28"
    for url in urls:
        loc = url.findtext("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")
        if urlsplit(loc).path == "/forum":
            continue
        assert client.get(urlsplit(loc).path).status_code == 200
    sitemap_head = client.head("/sitemap.xml")
    assert sitemap_head.status_code == 200
    assert sitemap_head.headers["content-type"] == "application/xml; charset=utf-8"
    assert sitemap_head.headers["cache-control"] == sitemap.headers["cache-control"]
    assert sitemap_head.content == b""
    assert client.get("/sitemap.xml", headers={"host": "evil.example"}).text.find("evil.example") == -1


def test_feed_no_excerpt_entry_is_rendered_html(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "source.md").write_text(
        "---\ntitle: source\ndate: 2026-03-28\n---\n"
        "## Heading\n\n*emphasis* [x](/posts/other) [relative](other) [query](?a=1) "
        "[protocol-relative](//evil.example/x) [secure](https://example.com/x) "
        "[email](mailto:test@example.com) [s](#sec)\n\n"
        "![a](/images/p.png \"cap\")\n\n```python\nprint('x')\n```"
    )
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", tmp_path / "drafts")
    monkeypatch.setenv("CANONICAL_ORIGIN", "https://www.neenerweener.ca")

    response = TestClient(app.app).get("/feed.xml")
    root = ET.fromstring(response.content)
    content = root.find(f"{{{ATOM}}}entry/{{{ATOM}}}content")
    assert content.attrib["type"] == "html"
    html = content.text
    assert "<em>emphasis</em>" in html
    assert '<a href="https://www.neenerweener.ca/posts/other">x</a>' in html
    assert '<a href="https://www.neenerweener.ca/posts/other">relative</a>' in html
    assert '<a href="https://www.neenerweener.ca/posts/source?a=1">query</a>' in html
    assert '<a href="https://evil.example/x">protocol-relative</a>' in html
    assert '<a href="https://example.com/x">secure</a>' in html
    assert '<a href="mailto:test@example.com">email</a>' in html
    assert 'src="https://www.neenerweener.ca/images/p.png"' in html
    assert "<figcaption>cap</figcaption>" in html
    assert 'href="https://www.neenerweener.ca/posts/source#sec"' in html
    assert "](" not in html
    assert 'class="anchor"' not in html


def test_feed_excerpt_entry_unchanged(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "excerpted.md").write_text(
        "---\ntitle: excerpted\ndate: 2026-03-28\nexcerpt: '[x](/posts/other)'\n---\nbody"
    )
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", tmp_path / "drafts")

    response = TestClient(app.app).get("/feed.xml")
    root = ET.fromstring(response.content)
    content = root.find(f"{{{ATOM}}}entry/{{{ATOM}}}content")
    assert content.attrib["type"] == "text"
    assert content.text == "[x](/posts/other)"


def test_feed_raw_html_is_left_untouched(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "raw.md").write_text(
        "---\ntitle: raw\ndate: 2026-03-28\n---\n<a href=\"/raw\">raw</a>"
    )
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", tmp_path / "drafts")

    response = TestClient(app.app).get("/feed.xml")
    root = ET.fromstring(response.content)
    content = root.find(f"{{{ATOM}}}entry/{{{ATOM}}}content")
    assert content.text == '<p><a href="/raw">raw</a></p>\n'


def test_feed_makes_raw_media_img_src_absolute_and_nothing_else(tmp_path, monkeypatch):
    # The editor writes a resized image as raw <img src="/media/...">; feed readers need an absolute src.
    posts = tmp_path / "posts"
    posts.mkdir()
    media = "/media/12345678-1234-1234-1234-123456789abc/lg.webp"
    (posts / "raw.md").write_text(
        "---\ntitle: raw\ndate: 2026-03-28\n---\n"
        f'<img src="{media}" alt="" width="640">\n\n'
        f'x <IMG alt="" SRC=\'{media}\'> <img src="/images/p.png"> <a href="{media}">raw</a>\n'
    )
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(app, "DRAFTS_DIR", tmp_path / "drafts")
    monkeypatch.setenv("CANONICAL_ORIGIN", "https://www.neenerweener.ca")

    response = TestClient(app.app).get("/feed.xml")
    content = ET.fromstring(response.content).find(f"{{{ATOM}}}entry/{{{ATOM}}}content")
    assert content.text == (
        f'<img src="https://www.neenerweener.ca{media}" alt="" width="640">\n'
        f'<p>x <IMG alt="" SRC=\'https://www.neenerweener.ca{media}\'> <img src="/images/p.png"> '
        f'<a href="{media}">raw</a></p>\n'
    )


def test_sitemap_locs_resolve(tmp_path, monkeypatch):
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "post.md").write_text("---\ntitle: post\ndate: 2026-03-28\n---\nbody")
    code = tmp_path / "code"
    (code / "project").mkdir(parents=True)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><body>site</body></html>")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    monkeypatch.setattr(app, "POSTS_DIR", posts)
    monkeypatch.setattr(code_browser, "CODE_DIR", code)
    monkeypatch.setenv("CANONICAL_ORIGIN", "https://www.neenerweener.ca")
    class EmptyForumStore:
        def list_threads(self, before, limit):
            return []
    monkeypatch.setattr(app, "forum_store", EmptyForumStore(), raising=False)

    class EmptyStore:
        def list(self, before, limit):
            return []

    monkeypatch.setattr(app, "timeline_store", EmptyStore(), raising=False)
    client = TestClient(app.app)
    root = ET.fromstring(client.get("/sitemap.xml").content)
    locs = root.findall("{http://www.sitemaps.org/schemas/sitemap/0.9}url/{http://www.sitemaps.org/schemas/sitemap/0.9}loc")

    for loc in locs:
        if urlsplit(loc.text).path == "/forum":
            continue
        response = client.get(urlsplit(loc.text).path, follow_redirects=False)
        assert response.status_code == 200


def test_html_head_advertises_feed(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head><title>neenerweener</title></head><body><div id=\"root\"> </div></body></html>")
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    client = TestClient(app.app)

    for path in ("/", "/index.html", "/code/project", "/posts/missing"):
        response = client.get(path)
        assert response.status_code == (404 if path in ("/code/project", "/posts/missing") else 200)
        assert '<link rel="alternate" type="application/atom+xml" href="/feed.xml" title="Atom feed" />' in response.text


def test_sitemap_without_code_dir(tmp_path, monkeypatch):
    (tmp_path / "posts").mkdir()
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path / "posts")
    monkeypatch.setattr(code_browser, "CODE_DIR", tmp_path / "missing")
    monkeypatch.setenv("CANONICAL_ORIGIN", "https://www.neenerweener.ca")
    client = TestClient(app.app, raise_server_exceptions=False)
    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert "/code/" not in sitemap.text
    assert client.get("/api/code/demo").status_code == 404
    assert client.get("/code-raw/demo/a.py").status_code == 404


def test_sitemap_skips_symlinked_projects(tmp_path, monkeypatch):
    (tmp_path / "posts").mkdir()
    code = tmp_path / "code"
    (code / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (code / "linkproj").symlink_to(outside)
    (code / "inner").symlink_to(code / "real")
    monkeypatch.setattr(app, "POSTS_DIR", tmp_path / "posts")
    monkeypatch.setattr(code_browser, "CODE_DIR", code)
    monkeypatch.setenv("CANONICAL_ORIGIN", "https://www.neenerweener.ca")
    client = TestClient(app.app, raise_server_exceptions=False)
    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert "/code/real<" in sitemap.text
    assert "linkproj" not in sitemap.text and "/code/inner" not in sitemap.text

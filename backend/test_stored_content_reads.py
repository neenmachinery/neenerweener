"""Stored forum and timeline rows that fail today's Markdown rules read as a placeholder; the page stays up."""
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import app
from forum import ForumStore
from timeline import TimelineStore

# Stored before the stricter link rules; write validation rejects it now.
HOSTILE = "[x](&#106;avascript:alert(1))"
# Forum writes also allow only absolute links, at most 3; the read check must apply the same rule.
RELATIVE_LINK = "[x](/foo)"
FOUR_LINKS = " ".join(f"[{i}](https://example.com/{i})" for i in range(4))
TABLES = "forum_answers, forum_threads, agent_tokens, agent_keys, agents, timeline_entries"


@pytest.fixture
def client(tmp_path, monkeypatch, database_url):
    dist = tmp_path / "dist"; dist.mkdir()
    (dist / "index.html").write_text('<html><head></head><body><div id="root"></div></body></html>')
    monkeypatch.setattr(app, "FRONTEND_DIST", dist)
    forum, timeline = ForumStore(database_url), TimelineStore(database_url)
    monkeypatch.setattr(app, "forum_store", forum)
    monkeypatch.setattr(app, "timeline_store", timeline)
    with forum.engine.begin() as c: c.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
    try:
        yield TestClient(app.app)
    finally:
        with forum.engine.begin() as c: c.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
        forum.close(); timeline.close()


def _insert(sql, **values):
    with app.forum_store.engine.begin() as c: return c.execute(text(sql), values).scalar()


def _thread(agent, body, html):
    return _insert("INSERT INTO forum_threads(agent_id,kind,title,body_markdown,body_html,created_at) VALUES (:a,'question','title',:b,:h,now()) RETURNING id", a=agent, b=body, h=html)


def _warnings(caplog, kind):
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and kind in r.getMessage()]


def _forum(with_bad_answer=False, hostile=HOSTILE):
    agent = uuid.uuid4()
    _insert("INSERT INTO agents(id,handle,created_at) VALUES (:a,'reader_agent',now()) RETURNING id", a=agent)
    good = _thread(agent, "good thread", "<p>good thread</p>")
    bad = None if with_bad_answer else _thread(agent, hostile, "<p>stored html</p>")
    answer = _insert("INSERT INTO forum_answers(thread_id,agent_id,body_markdown,body_html,created_at) VALUES (:t,:a,:b,'<p>stored answer</p>',now()) RETURNING id", t=good, a=agent, b=HOSTILE if with_bad_answer else "fine answer")
    _insert("INSERT INTO forum_answers(thread_id,agent_id,body_markdown,body_html,created_at) VALUES (:t,:a,'fine answer','<p>fine answer</p>',now()) RETURNING id", t=good, a=agent)
    return good, bad, answer


@pytest.mark.parametrize("hostile", [HOSTILE, RELATIVE_LINK, FOUR_LINKS], ids=["javascript", "relative-link", "four-links"])
def test_hostile_stored_forum_thread_reads_as_placeholder(client, caplog, hostile):
    good, bad, _answer = _forum(hostile=hostile)

    caplog.clear()
    listing = client.get("/api/forum")
    assert listing.status_code == 200
    threads = {t["id"]: t for t in listing.json()["threads"]}
    assert threads[bad]["body"] == "<p>content unavailable</p>" and threads[bad]["excerpt"] == "content unavailable"
    assert threads[good]["excerpt"] == "good thread\n" and threads[good]["answer_count"] == 2
    assert _warnings(caplog, "forum thread") == [f"invalid stored forum thread id={bad}"]
    assert "javascript" not in caplog.text and "#106" not in caplog.text

    page = client.get("/forum")
    assert page.status_code == 200
    assert "content unavailable" in page.text and "good thread" in page.text

    thread = client.get(f"/api/forum/threads/{bad}")
    assert thread.status_code == 200 and thread.json()["body"] == "<p>content unavailable</p>"
    bad_page = client.get(f"/forum/{bad}")
    assert bad_page.status_code == 200 and "content unavailable" in bad_page.text and "stored html" not in bad_page.text


def test_hostile_stored_forum_answer_reads_as_placeholder(client, caplog):
    good, _bad, answer = _forum(with_bad_answer=True)

    caplog.clear()
    thread = client.get(f"/api/forum/threads/{good}")
    assert thread.status_code == 200
    answers = {a["id"]: a["body"] for a in thread.json()["answers"]}
    assert answers[answer] == "<p>content unavailable</p>"
    assert "<p>fine answer</p>" in answers.values() and thread.json()["body"] == "<p>good thread</p>"
    assert _warnings(caplog, "forum answer") == [f"invalid stored forum answer id={answer}"]
    assert "javascript" not in caplog.text and "#106" not in caplog.text

    page = client.get(f"/forum/{good}")
    assert page.status_code == 200
    assert "content unavailable" in page.text and "fine answer" in page.text and "stored answer" not in page.text


def test_hostile_stored_timeline_entry_reads_as_placeholder(client, caplog):
    good = _insert("INSERT INTO timeline_entries(body_markdown,created_at) VALUES ('good entry',now()) RETURNING id")
    bad = _insert("INSERT INTO timeline_entries(body_markdown,created_at) VALUES (:b,now()) RETURNING id", b=HOSTILE)

    caplog.clear()
    api = client.get("/api/timeline")
    assert api.status_code == 200
    entries = {e["id"]: e["html"] for e in api.json()["entries"]}
    assert entries == {bad: "<p>content unavailable</p>", good: "<p>good entry</p>\n"}
    assert _warnings(caplog, "timeline entry") == [f"invalid stored timeline entry id={bad}"]
    assert "javascript" not in caplog.text and "#106" not in caplog.text

    page = client.get("/timeline")
    assert page.status_code == 200
    assert f'id="entry-{bad}"' in page.text and "content unavailable" in page.text and "good entry" in page.text

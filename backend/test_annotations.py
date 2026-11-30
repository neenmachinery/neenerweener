import concurrent.futures
import os
import threading

import html5lib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, text

import app
import post_markdown
from annotations import Annotation, AnnotationStore, Selector, _blocks, _markdown, post_annotations, render_with_annotations, resolve, validate_note, validate_selector


def row(number, exact, *, kind="paragraph", index=0, prefix="", suffix=""):
    return Annotation(number, "sample", Selector(kind, index, exact, prefix, suffix), "a note")


def test_resolves_rendered_text_across_emphasis_and_links():
    rendered = render_with_annotations("sample", "A **bold** and [linked](https://example.test).", [row(1, "bold and linked", prefix="A ", suffix=".")])
    assert rendered.resolutions[0].status == "resolved"


def test_annotated_paragraph_preserves_ordinary_text_outside_mark():
    body = "&amp; &lt; &gt; &amp;nbsp; selected &amp; &lt; &gt; &amp;nbsp;"
    ordinary = html5lib.parseFragment(post_markdown.render_post(body))[0]
    annotated = html5lib.parseFragment(render_with_annotations("sample", body, [row(1, "selected")]).html)[0]
    annotation = annotated[0]
    before, after = ordinary.text.split("selected")
    assert (annotated.text, annotation.tail) == (before, after)
    assert annotation[0].text == "selected"


def test_resolves_lists_blockquotes_and_headings_but_not_table_cells():
    body = "# heading\n\n- first\n- second\n\n> quoted\n\n| left | right |\n| --- | --- |\n| cell | value |"
    rows = [row(1, "heading", kind="heading"), row(2, "second", kind="list_item", index=2), row(3, "quoted", kind="blockquote_paragraph", index=3), row(4, "cell", kind="table_cell", index=4)]
    assert [r.status for r in resolve(body, rows)] == ["resolved", "resolved", "resolved", "orphaned"]


@pytest.mark.parametrize("body", ["before `code`", "before ![image](x)", "before $x$"])
def test_marker_follows_selection_before_inline_children(body):
    rendered = render_with_annotations("sample", body, [row(1, "before")]).html
    assert 'aria-label="note 1"' in rendered
    assert 'id="note-1-narrow"' in rendered


def test_link_annotations_are_valid_and_marker_is_after_link():
    for body, exact in [("[inside](https://example.test)", "inside"), ("before [inside](https://example.test) after", "before inside after"), ("before [inside](https://example.test) after", "inside"), ("[around inside text](https://example.test)", "around inside")]:
        rendered = render_with_annotations("sample", body, [row(1, exact)]).html
        parser = html5lib.HTMLParser(strict=False)
        parser.parseFragment(rendered)
        assert parser.errors == []
        assert rendered.index("</a>") < rendered.index('aria-label="note 1"')


def test_annotated_rendering_is_thread_local():
    body = "one **bold** two"
    rows = [row(1, "bold")]
    parser = _markdown()
    original_rules = dict(parser.renderer.rules)
    barrier = threading.Barrier(2)
    def overlapping_close(tokens, index, options, env):
        barrier.wait(timeout=5)
        # The request-local copy must leave the shared parser rule untouched.
        assert parser.renderer.rules["paragraph_close"] is overlapping_close
        return parser.renderer.renderToken(tokens, index, options, env)

    parser.renderer.rules["paragraph_close"] = overlapping_close
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outputs = list(pool.map(lambda _: render_with_annotations("sample", body, rows, parser).html, range(2)))
    finally:
        parser.renderer.rules = original_rules
    assert parser.renderer.rules == original_rules
    assert len(set(outputs)) == 1
    assert all('aria-label="note 1"' in output for output in outputs)


def test_changed_and_ambiguous_quotes_are_orphaned():
    assert resolve("one", [row(1, "gone")])[0].reason == "not-found"
    assert resolve("same\n\nsame", [row(1, "same")])[0].reason == "ambiguous"


def test_overlap_chains_mark_every_conflicting_row_from_immutable_ranges():
    assert [result.reason for result in resolve("abcde", [row(1, "ab"), row(2, "bcd"), row(3, "de")])] == ["overlap"] * 3


def test_note_validation_preserves_surrounding_whitespace():
    assert validate_note("  a note  ") == "  a note  "
    with pytest.raises(ValueError):
        validate_note("a" * 2001)


def test_unsupported_content_is_not_eligible():
    body = "`code`\n\ntext"
    results = resolve(body, [row(1, "code"), row(2, "text", index=0)])
    assert [result.reason for result in results] == ["not-found", None]


def test_eligible_text_around_unsupported_inline_child_keeps_block_offsets():
    body = "allowed `code` tail"
    results = resolve(body, [row(1, "allowed"), row(2, "tail"), row(3, "allowed `code` tail")])
    assert [result.status for result in results] == ["resolved", "resolved", "orphaned"]
    assert results[2].reason == "not-found"


def test_inline_segments_use_canonical_cursor_for_fixture_matrix():
    fixtures = [
        ("allowed `code` tail", "allowed tail"),
        ("`code` tail", "tail"),
        ("allowed `code`", "allowed"),
        ("one `code` two ![image](x) three", "one two three"),
        ("one  two\nthree", "one two three"),
        ("one  \ntwo", "one two"),
        ("one &amp; two&nbsp;three", "one & two three"),
        ("*one* [two](x) `code` three", "one two three"),
        ("# heading `code` tail", "heading tail"),
    ]
    for body, canonical in fixtures:
        _, blocks = _blocks(body)
        assert len(blocks) == 1
        block = blocks[0]
        assert block.text == canonical
        for segment, start in block.segments:
            end = start + len(segment)
            assert 0 <= start <= end <= len(canonical)
            assert canonical[start:end] == segment


def test_inline_segment_ranges_after_unsupported_child_are_exact():
    _, blocks = _blocks("allowed `code` tail")
    assert blocks[0].segments == [("allowed", 0), ("tail", 8)]


def test_context_uses_canonical_text_but_selection_stays_segment_local():
    body = "left `x` target\n\ntarget `x` right"
    prefix = resolve(body, [row(1, "target", index=0, prefix="left ")])[0]
    suffix = resolve(body, [row(2, "target", index=1, suffix=" right")])[0]
    cross = resolve("left `x` target", [row(3, "left x target")])[0]
    assert (prefix.status, prefix.start, prefix.end) == ("resolved", 5, 11)
    assert (suffix.status, suffix.start, suffix.end) == ("resolved", 0, 6)
    assert cross.reason == "not-found"


@pytest.mark.parametrize("body, inside, outside", [
    ("alpha <i>inside</i> omega", "inside", ("alpha", "omega")),
    ("<b><i>x</i></b>", "x", ()),
    ("alpha <br/><i>inside</i><img src='x'> omega", "inside", ("alpha", "omega")),
    ("alpha <!-- hidden --> omega", "hidden", ("alpha", "omega")),
    ("alpha <i>inside", "inside", ("alpha",)),
    ("*alpha <i>inside</i> omega*", "inside", ("alpha", "omega")),
    ("[alpha <i>inside</i> omega](x)", "inside", ("alpha", "omega")),
])
def test_inline_raw_html_makes_the_entire_block_not_annotatable(body, inside, outside):
    assert _blocks(body)[1] == []
    for number, text_value in enumerate((inside, *outside), 1):
        assert resolve(body, [row(number, text_value)])[0].reason == "not-found"


@pytest.mark.parametrize("body", [
    "alpha <div>one <div>two</div> three</div> omega",
    'alpha <span title="a > b">inside</span> omega',
    "alpha <!-- hidden --> omega",
    "alpha <br> omega",
    "alpha <i>inside",
])
def test_inline_raw_html_blocks_refuse_every_selection(body):
    for text_value in ("alpha", "inside", "omega", "one", "two", "three", "hidden"):
        assert resolve(body, [row(1, text_value)])[0].reason == "not-found"


def test_autolinks_are_not_raw_html_and_keep_surrounding_text_annotatable():
    body = "alpha <https://example.com> omega"
    assert [result.status for result in resolve(body, [row(1, "alpha"), row(2, "omega")])] == ["resolved", "resolved"]


@pytest.mark.parametrize("seed", range(10))
def test_lock_order_is_sorted_for_every_hash_seed(seed):
    import subprocess
    script = '''
from annotations import AnnotationStore
class Engine:
    class Context:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def begin(self): return self
        dialect = type("Dialect", (), {"name": "sqlite"})()
    def begin(self): return self.Context()
store = AnnotationStore("sqlite://", engine=Engine())
calls = []
store._lock = lambda connection, slug: calls.append(slug)
store._write({"alpha", "zeta"}, lambda connection: None)
assert calls == ["alpha", "zeta"]
'''
    result = subprocess.run(["uv", "run", "python", "-c", script], env={**os.environ, "PYTHONHASHSEED": str(seed)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_lock_order_is_sorted():
    class Engine:
        class Context:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def begin(self): return self
            dialect = type("Dialect", (), {"name": "sqlite"})()
        def begin(self): return self.Context()
    store = AnnotationStore("sqlite://", engine=Engine())
    calls = []
    store._lock = lambda connection, slug: calls.append(slug)
    store._write(["zeta", "alpha", "zeta"], lambda connection: None)
    assert calls == ["alpha", "zeta"]


def test_validation_rejects_bad_selector_and_note():
    with pytest.raises(ValueError):
        validate_selector(Selector("paragraph", 0, "x" * 2001))
    with pytest.raises(ValueError):
        validate_note("\x00")


def test_resolved_note_is_rendered_for_readers():
    result = render_with_annotations("sample", "text", [row(1, "text")])
    assert 'class="sidenote"' in result.html
    assert "a note" in result.html


def test_annotation_after_table_marks_exact_text_and_keeps_details_out_of_table():
    body = "| left | right |\n| --- | --- |\n| cell | value |\n\nmarked paragraph"
    result = render_with_annotations("sample", body, [row(1, "marked paragraph")])
    parser = html5lib.HTMLParser(strict=False)
    parser.parseFragment(result.html)
    assert parser.errors == []
    assert result.html.count("<mark>marked paragraph</mark>") == 1
    assert result.html.count('<span class="sidenote"') == 1
    assert result.html.count('<details class="ann-note"') == 1
    assert result.html.index("</table>") < result.html.index('<details class="ann-note"')


@pytest.mark.parametrize("body", [
    "<div>not annotatable</div>\n\nmarked paragraph",
    "```python\ncode\n```\n\nmarked paragraph",
    "- list item\n\nmarked paragraph",
    "# heading\n\nmarked paragraph",
    "> quoted\n\nmarked paragraph",
    "| left | right |\n| --- | --- |\n| cell | value |\n\nmarked paragraph",
])
def test_annotation_marks_exact_text_after_mixed_block_kinds(body):
    import re
    import html as html_module

    result = render_with_annotations("sample", body, [row(1, "marked paragraph")])
    parser = html5lib.HTMLParser(strict=False)
    parser.parseFragment(result.html)
    assert parser.errors == []
    marked = [html_module.unescape(value) for value in re.findall(r"<mark>(.*?)</mark>", result.html, re.DOTALL)]
    assert marked == ["marked paragraph"]
    assert result.html.count('<span class="sidenote"') == 1
    assert result.html.count('<details class="ann-note"') == 1


def test_annotation_after_leading_code_marks_exact_selector():
    result = render_with_annotations("sample", "`neenerweener` dumb spam account name", [row(1, "dumb spam account name")])
    assert result.resolutions[0].status == "resolved"
    assert '<mark>dumb spam account name</mark>' in result.html
    assert result.html.index('class="ann-ref-wide"') > result.html.index('name</mark>')


@pytest.mark.parametrize("body", [
    "`code` tail",
    "head `code` tail",
    "head `code`",
    "*emphasis* tail",
    "head [linked text](https://example.test) tail",
    "one &amp; two tail",
    "one\ntwo tail",
    "one ![image](x) tail",
    "one $x$ tail",
])
def test_rendered_mark_fragments_match_every_canonical_segment(body):
    import html as html_module
    import re

    _, blocks = _blocks(body)
    assert len(blocks) == 1
    for segment, _ in blocks[0].segments:
        selections = {segment[left:right] for left in range(len(segment)) for right in range(left + 1, len(segment) + 1)}
        for exact in selections:
            result = render_with_annotations("sample", body, [row(1, exact)])
            if result.resolutions[0].status != "resolved":
                continue
            marked = "".join(html_module.unescape(value) for value in re.findall(r"<mark>(.*?)</mark>", result.html, re.DOTALL))
            assert marked.replace("<br />", "").replace("\n", " ") == exact


@pytest.fixture
def annotation_db(database_url):
    store = AnnotationStore(database_url)
    post_annotations.metadata.create_all(store.engine)
    with store.engine.begin() as connection:
        connection.execute(delete(post_annotations))
    yield store
    with store.engine.begin() as connection:
        connection.execute(delete(post_annotations))
    store.close()


@pytest.mark.parametrize(
    "values",
    [
        {"post_slug": "BAD", "block_kind": "paragraph", "block_index": 0, "exact": "x", "note_text": "note"},
        {"post_slug": "sample", "block_kind": "bad", "block_index": 0, "exact": "x", "note_text": "note"},
        {"post_slug": "sample", "block_kind": "paragraph", "block_index": -1, "exact": "x", "note_text": "note"},
        {"post_slug": "sample", "block_kind": "paragraph", "block_index": 0, "exact": "x" * 2001, "note_text": "note"},
        {"post_slug": "sample", "block_kind": "paragraph", "block_index": 0, "exact": "x", "prefix": "x" * 65, "note_text": "note"},
        {"post_slug": "sample", "block_kind": "paragraph", "block_index": 0, "exact": "x", "note_text": "  "},
        {"post_slug": "sample", "block_kind": "paragraph", "block_index": 0, "exact": "x", "note_text": "x" * 2001},
    ],
)
def test_postgres_constraints_reject_invalid_rows(annotation_db, values):
    with pytest.raises(Exception):
        with annotation_db.engine.begin() as connection:
            connection.execute(post_annotations.insert().values(**values))


def test_postgres_create_and_repair_round_trip(annotation_db):
    created = annotation_db.create("sample", Selector("paragraph", 0, "old"), " note ", "old")
    repaired = annotation_db.repair(created.id, "sample", Selector("paragraph", 0, "new"), "new")
    assert repaired.id == created.id
    assert annotation_db.list_for_post("sample")[0].selector.exact == "new"
    assert annotation_db.list_for_post("sample")[0].note_text == " note "


def test_postgres_repair_can_move_annotation_to_changed_slug(annotation_db):
    created = annotation_db.create("sample", Selector("paragraph", 0, "old"), " note ", "old")
    repaired = annotation_db.repair(created.id, "other", Selector("paragraph", 0, "new"), "new")
    assert repaired.post_slug == "other"
    assert annotation_db.list_for_post("sample") == []
    assert annotation_db.list_for_post("other")[0].note_text == " note "


def test_postgres_repair_put_same_and_changed_slug(annotation_db, monkeypatch):
    created = annotation_db.create("sample", Selector("paragraph", 0, "old"), " note ", "old")
    monkeypatch.setattr(app, "annotation_store", annotation_db)
    monkeypatch.setattr(app, "post_catalog", _Catalog())
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(None)
    try:
        with TestClient(app.app) as client:
            anchor = _text_anchor(client, "sample")
            path = f"/api/admin/annotations/{created.id}/anchor"
            same = client.put(path, json={"post_slug": "sample", "anchor": anchor})
            before = annotation_db.list_admin()
            wrong_post = client.put(path, json={"post_slug": "other", "anchor": anchor})
            assert wrong_post.status_code == 422
            assert annotation_db.list_admin() == before
            moved = client.put(path, json={"post_slug": "other", "anchor": _text_anchor(client, "other")})
        assert same.status_code == 200
        assert moved.status_code == 200
        assert moved.json()["post_slug"] == "other"
        assert moved.json()["note_text"] == " note "
        assert annotation_db.list_admin()[0].selector == Selector("paragraph", 0, "text")
    finally:
        app.app.dependency_overrides.clear()


def test_postgres_create_and_repair_reject_resolution_to_another_block(annotation_db):
    body = "first\n\nsecond"
    selector = Selector("paragraph", 0, "second")
    row = annotation_db.create("sample", Selector("paragraph", 0, "first"), "note", body)
    with pytest.raises(ValueError, match="not-found"):
        annotation_db.create("sample", selector, "note", body)
    with pytest.raises(ValueError, match="not-found"):
        annotation_db.repair(row.id, "sample", selector, body)
    assert annotation_db.list_admin() == [row]


def test_postgres_overlapping_creates_are_serialized(annotation_db):
    selectors = [Selector("paragraph", 0, "abc"), Selector("paragraph", 0, "bcd")]
    def create(selector):
        return annotation_db.create("sample", selector, "note", "abcd")
    def safe_create(selector):
        try:
            return create(selector)
        except ValueError as exc:
            return exc
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(safe_create, selectors))
    assert sum(result is not None and not isinstance(result, Exception) for result in results) == 1
    assert [str(result) for result in results if isinstance(result, Exception)] == ["overlap"]


def test_postgres_overlap_chain_orphans_all_three(annotation_db):
    with annotation_db.engine.begin() as connection:
        connection.execute(post_annotations.insert(), [{"post_slug": "sample", "block_kind": "paragraph", "block_index": 0, "exact": exact, "note_text": "note"} for exact in ("ab", "bcd", "de")])
    assert [r.reason for r in resolve("abcde", annotation_db.list_for_post("sample"))] == ["overlap"] * 3


class _Catalog:
    def __init__(self, body="text"):
        self.body = body
    def get_public(self, slug):
        return {"slug": slug, "body": self.body, "_annotation_source": True}


class _FakeStore:
    def __init__(self, error=None):
        self.error = error
        self.rows = []
    def list_for_post(self, slug): return self.rows
    def list_admin(self): return self.rows
    def create(self, slug, selector, note_text, body):
        if self.error: raise ValueError(self.error)
        row = Annotation(1, slug, selector, note_text)
        self.rows = [row]
        return row
    def repair(self, annotation_id, slug, selector, body):
        if self.error: raise ValueError(self.error)
        row = Annotation(annotation_id, slug, selector, "existing note")
        self.rows = [row]
        return row
    def update_note(self, annotation_id, note_text): return None
    def delete(self, annotation_id): return False
    def close(self): pass


@pytest.fixture
def annotation_api(monkeypatch):
    store = _FakeStore()
    monkeypatch.setattr(app, "annotation_store", store)
    monkeypatch.setattr(app, "post_catalog", _Catalog())
    app.app.dependency_overrides[app.require_browser_read] = lambda: app.Access(None)
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(None)
    yield store
    app.app.dependency_overrides.clear()


def test_annotation_api_unauthenticated_read_and_write_are_401(monkeypatch):
    monkeypatch.setattr(app, "auth_store", None)
    with TestClient(app.app) as client:
        assert client.get("/api/admin/annotations").status_code == 401
        assert client.post("/api/admin/annotations", json={}).status_code == 401


def test_annotation_api_mutation_requires_csrf(monkeypatch):
    monkeypatch.setattr(app, "auth_store", None)
    with TestClient(app.app) as client:
        assert client.post("/api/admin/annotations", json={}).status_code == 401


@pytest.mark.parametrize("error, detail", [("not-found", "selection is not annotatable"), ("ambiguous", "selection is ambiguous"), ("overlap", "annotation overlaps another annotation")])
def test_annotation_api_has_stable_domain_errors(monkeypatch, error, detail):
    store = _FakeStore(error)
    monkeypatch.setattr(app, "annotation_store", store)
    monkeypatch.setattr(app, "post_catalog", _Catalog())
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(None)
    try:
        with TestClient(app.app) as client:
            response = client.post("/api/admin/annotations", json={"post_slug":"sample", "anchor":_text_anchor(client, "sample"), "note_text":"note"})
        assert response.status_code == 422
        assert response.json()["detail"] == detail
    finally:
        app.app.dependency_overrides.clear()


def test_annotation_api_store_outage_is_503(monkeypatch):
    monkeypatch.setattr(app, "annotation_store", None)
    app.app.dependency_overrides[app.require_browser_read] = lambda: app.Access(None)
    try:
        with TestClient(app.app) as client:
            assert client.get("/api/admin/annotations").status_code == 503
    finally:
        app.app.dependency_overrides.clear()


def test_annotation_api_delete_store_outage_is_503(monkeypatch):
    class Store(_FakeStore):
        def delete(self, annotation_id): raise RuntimeError("database down")
    monkeypatch.setattr(app, "annotation_store", Store())
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(None)
    try:
        with TestClient(app.app) as client:
            assert client.delete("/api/admin/annotations/1").status_code == 503
    finally:
        app.app.dependency_overrides.clear()


def test_annotation_api_note_is_stored_exactly_as_sent(annotation_api):
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(None)
    try:
        with TestClient(app.app) as client:
            response = client.post("/api/admin/annotations", json={"post_slug":"sample", "anchor":_text_anchor(client, "sample"), "note_text":"  exact  "})
        assert response.status_code == 201
        assert annotation_api.rows[0].note_text == "  exact  "
    finally:
        app.app.dependency_overrides.clear()


def _rendered_block(client, slug, tag="p", occurrence=0):
    response = client.get(f"/api/posts/{slug}")
    assert response.status_code == 200, response.text
    fragment = html5lib.parseFragment(response.json()["html"], namespaceHTMLElements=False)
    return list(fragment.iter(tag))[occurrence]


def _text_anchor(client, slug):
    return {"block_text": "text", "start": 0, "end": 4, "block_kind": "paragraph",
            "block_id": _rendered_block(client, slug).get("data-annotation-block")}


@pytest.mark.parametrize("body, displayed, offsets, kind, expected, options", [
    pytest.param("plain text", "plain text", (6, 10), "paragraph", ("text", "plain ", ""), {}, id="plain"),
    pytest.param("*one* [two](x) three", "one two three", (0, 7), "paragraph", ("one two", "", " three"), {}, id="emphasis-link"),
    pytest.param("A &amp; &lt; &gt;&nbsp;B", "A & < >\xa0B", (2, 9), "paragraph", ("& < > B", "A ", ""), {}, id="entities"),
    pytest.param("😀 before selected 🚀 after", "😀 before selected 🚀 after", (10, 21), "paragraph", ("selected 🚀", "😀 before ", " after"), {}, id="emoji"),
    pytest.param("😀 before selected 🚀 after", "😀 before selected 🚀 after", (10, 20), "paragraph", None, {}, id="split-surrogate"),
    pytest.param("- outer selected\n  - inner text", "outer selected\n\n", (6, 14), "list_item", ("selected", "outer ", ""), {}, id="nested-list-parent"),
    pytest.param("before `code` after", "before code after", (0, 6), "paragraph", ("before", "", " after"), {}, id="before-code"),
    pytest.param("before `code` after", "before code after", (12, 17), "paragraph", ("after", "before ", ""), {}, id="after-code"),
    pytest.param("before `code` after", "before code after", (0, 10), "paragraph", None, {}, id="touch-code"),
    pytest.param("before <i>inline</i> after", "before inline after", (0, 6), "paragraph", None, {"unmarked": True}, id="inline-html"),
    pytest.param("## before <i>inline</i>", "before inline#", (0, 6), "heading", None, {"tag": "h2", "unmarked": True}, id="heading-inline-html"),
    pytest.param("## a heading", "a heading#", (2, 9), "heading", ("heading", "a ", ""), {"tag": "h2"}, id="heading"),
    pytest.param("same x same y", "same x same y", (7, 11), "paragraph", ("same", "same x ", " y"), {}, id="second-occurrence"),
    pytest.param("plain text", "old text", (0, 3), "paragraph", None, {}, id="stale"),
    pytest.param("plain text", "plain  text", (0, 5), "paragraph", None, {}, id="stale-whitespace"),
    pytest.param("one\ntwo", "one\ntwo", (0, 7), "paragraph", ("one two", "", ""), {}, id="softbreak"),
    pytest.param("one   two", "one   two", (0, 9), "paragraph", ("one two", "", ""), {}, id="collapsed-spaces"),
    pytest.param("one  \ntwo", "one\ntwo", (0, 7), "paragraph", ("one two", "", ""), {}, id="hardbreak"),
    pytest.param("before ![image](x) after", "before  after", (8, 13), "paragraph", ("after", "before ", ""), {}, id="beside-image"),
    pytest.param("before ![image](x) after", "before  after", (0, 13), "paragraph", None, {}, id="cross-image"),
    pytest.param("before $x & y$ after", "before x & y after", (13, 18), "paragraph", ("after", "before ", ""), {}, id="beside-math"),
    pytest.param("before <https://example.test> after", "before https://example.test after", (28, 33), "paragraph", ("after", "before https://example.test ", ""), {}, id="beside-autolink"),
    pytest.param("before <https://example.test> after", "before https://example.test after", (7, 27), "paragraph", None, {}, id="touch-autolink"),
    pytest.param("<https://example.test>", "https://example.test", (0, 5), "paragraph", None, {"unmarked": True}, id="autolink-only"),
    pytest.param("<i>unannotatable</i>\n\nsame\n\nsa`m`e", "same", (0, 2), "paragraph", ("sa", "", " e"), {"occurrence": 2, "index": 1}, id="r4-collision"),
    pytest.param("<div><p>same</p></div>\n\nsa`m`e", "same", (0, 2), "paragraph", ("sa", "", " e"), {"occurrence": 1}, id="raw-html-before"),
    pytest.param("- tight item", "tight item", (6, 10), "list_item", ("item", "tight ", ""), {}, id="tight-list"),
    pytest.param("- loose item\n\n  second paragraph", "second paragraph", (7, 16), "list_item", ("paragraph", "second ", ""), {"tag": "p", "occurrence": 1, "index": 1}, id="loose-list"),
    pytest.param("- outer selected\n  - inner text", "inner text", (0, 5), "list_item", ("inner", "", " text"), {"occurrence": 1, "index": 1}, id="nested-list-child"),
    pytest.param("- outer\n\n  - inner text\n\n    second paragraph", "inner text", (0, 5), "list_item", ("inner", "", " text"), {"tag": "p", "occurrence": 1, "index": 1}, id="nested-loose-list-child"),
    pytest.param("sa`m`e", "same", (0, 2), "paragraph", None, {"change": "edit"}, id="stale-id-after-edit"),
    pytest.param("plain text", "plain text", (0, 5), "paragraph", None, {"change": "forge"}, id="forged-id"),
    pytest.param("plain text", "plain text", (0, 5), "heading", None, {"tag": "p"}, id="wrong-kind"),
    pytest.param("plain text", "plain text", (0, 5), "paragraph", None, {"change": "omit"}, id="missing-id"),
    pytest.param("first then second", "first then second", (11, 17), "paragraph", ("second", "first then ", ""), {"existing": True}, id="with-existing-annotation"),
])
def test_annotation_api_maps_displayed_selection(annotation_api, annotation_db, monkeypatch, body, displayed, offsets, kind, expected, options):
    catalog = _Catalog(body)
    monkeypatch.setattr(app, "post_catalog", catalog)
    monkeypatch.setattr(app, "annotation_store", annotation_db)
    if options.get("existing"):
        annotation_db.create("sample", Selector("paragraph", 0, "first", suffix=" then second"), "existing note", body)
    before = annotation_db.list_for_post("sample")
    tag = options.get("tag", "li" if kind == "list_item" else "p")
    start, end = offsets
    change = options.get("change")
    with TestClient(app.app) as client:
        block = _rendered_block(client, "sample", tag, options.get("occurrence", 0))
        if options.get("occurrence") and kind == "paragraph":
            assert _rendered_block(client, "sample").get("data-annotation-block") is None
        if options.get("existing"):
            assert block.find(".//mark") is not None
        block_id = block.get("data-annotation-block")
        if options.get("unmarked"):
            assert block_id is None
        else:
            assert block_id
        anchor = {"block_text": displayed, "start": start, "end": end, "block_kind": kind, "block_id": block_id or ""}
        if change == "edit":
            catalog.body = "same\n\n" + body
        elif change == "forge":
            anchor["block_id"] += "-forged"
        elif change == "omit":
            del anchor["block_id"]
        response = client.post("/api/admin/annotations", json={"post_slug": "sample", "anchor": anchor, "note_text": "note"})
    after = annotation_db.list_for_post("sample")
    if expected is None:
        assert response.status_code == 422, response.text
        if change != "omit":
            assert response.json() == {"detail": "selection is not annotatable"}
        assert after == before
    else:
        assert response.status_code == 201, response.text
        exact, prefix, suffix = expected
        index = options.get("index", 0)
        assert after[:-1] == before
        assert after[-1].selector == Selector(kind, index, exact, prefix, suffix)
        match = resolve(body, after)[-1]
        assert (match.status, match.block_index, match.start, match.end) == ("resolved", index, len(prefix), len(prefix) + len(exact))
        assert response.json()["status"] == "resolved"


def test_annotation_api_missing_post_update_is_orphaned(monkeypatch):
    class Store(_FakeStore):
        def update_note(self, annotation_id, note_text): return Annotation(annotation_id, "missing", Selector("paragraph", 0, "text"), note_text)
    class Catalog(_Catalog):
        def get_public(self, slug):
            return {"slug": slug, "body": "text", "_annotation_source": True} if slug != "missing" else None
    monkeypatch.setattr(app, "annotation_store", Store())
    monkeypatch.setattr(app, "post_catalog", Catalog())
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(None)
    try:
        with TestClient(app.app) as client:
            response = client.patch("/api/admin/annotations/1", json={"note_text":"note"})
        assert response.status_code == 200
        assert response.json()["reason"] == "missing-post"
    finally:
        app.app.dependency_overrides.clear()


def test_annotation_api_repair_preserves_note_and_moves_slug(monkeypatch):
    class Store(_FakeStore):
        def repair(self, annotation_id, slug, selector, body):
            return Annotation(annotation_id, slug, selector, "kept note")
    monkeypatch.setattr(app, "annotation_store", Store())
    monkeypatch.setattr(app, "post_catalog", _Catalog())
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(None)
    try:
        with TestClient(app.app) as client:
            response = client.put("/api/admin/annotations/1/anchor", json={"post_slug":"sample", "anchor":_text_anchor(client, "sample")})
        assert response.status_code == 200
        assert response.json()["note_text"] == "kept note"
    finally:
        app.app.dependency_overrides.clear()


def test_real_fixture_edit_preserves_and_orphans_annotations():
    before = [row(1, "keep"), row(2, "remove")]
    after = resolve("keep\n\nchanged", before)
    assert after[0].status == "resolved"
    assert after[1].reason == "not-found"


def test_fallback_details_cover_heading_and_table_cell():
    body = "# heading\n\n| cell |\n| --- |\n| value |"
    rows = [row(1, "heading", kind="heading"), row(2, "value", kind="table_cell", index=2)]
    rendered = render_with_annotations("sample", body, rows).html
    assert rendered.count('class="ann-note"') == 1
    assert "</h1>\n<details" in rendered


def test_document_order_controls_note_numbers_and_long_notes_stay_visible():
    rows = [row(9, "upper", index=1), Annotation(2, "sample", Selector("paragraph", 0, "lower"), "x" * 401)]
    rendered = render_with_annotations("sample", "lower\n\nupper", rows).html
    assert rendered.index('aria-label="note 1"') < rendered.index('aria-label="note 2"')
    assert "class=\"ann-note ann-note-long\"" in rendered


def test_note_newlines_are_preserved_in_both_copies():
    rendered = render_with_annotations("sample", "text", [Annotation(1, "sample", Selector("paragraph", 0, "text"), "one  two\nthree")]).html
    assert "one  two\nthree" in rendered


@pytest.mark.parametrize("body", [(app.POSTS_DIR / "harness.md").read_text(), "## heading\n\n```python\nx = 1\n```\n\ntext"])
def test_unresolved_annotations_render_like_a_plain_post(body, monkeypatch):
    monkeypatch.setattr(app, "annotation_store", _FakeStore())
    app.annotation_store.rows = [row(1, "no such text anywhere")]
    monkeypatch.setattr(app, "post_catalog", _Catalog(body))
    annotated = app._get_post_data("sample")["html"]
    app.annotation_store.rows.clear()
    assert annotated == app._get_post_data("sample")["html"]
    assert 'data-annotation-block=' in annotated


def test_annotated_post_parses_the_body_at_most_twice(monkeypatch):
    calls = []
    parse = post_markdown.MarkdownIt.parse
    monkeypatch.setattr(post_markdown.MarkdownIt, "parse", lambda self, *args, **kwargs: calls.append(1) or parse(self, *args, **kwargs))
    monkeypatch.setattr(app, "annotation_store", _FakeStore())
    app.annotation_store.rows = [row(1, "text")]
    monkeypatch.setattr(app, "post_catalog", _Catalog("text"))
    assert 'class="ann-note"' in app._get_post_data("sample")["html"]
    assert len(calls) == 2  # one parse to render with heading anchors, one inside resolve


@pytest.fixture
def post_description_client(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text('<head></head><div id="root"></div>')
    monkeypatch.setattr(app, "FRONTEND_DIST", tmp_path)
    with TestClient(app.app) as client:
        def get_post(body, rows=()):
            monkeypatch.setattr(app.post_catalog, "get_public", lambda slug: {
                "slug": slug, "body": body, "title": "Sample", "date": "2026-01-01", "excerpt": "", "tags": [],
                "_annotation_source": True,
            })
            store = _FakeStore()
            store.rows = rows
            monkeypatch.setattr(app, "annotation_store", store)
            response = client.get("/posts/sample")
            assert response.status_code == 200
            return response.text

        yield get_post


@pytest.mark.parametrize("body, selected, kind", [
    ("para one two", "one", "paragraph"),
    ("## heading\n\npara one two", "heading", "heading"),
], ids=["paragraph", "heading"])
@pytest.mark.parametrize("note", ["secret aside", "secret aside " * 40], ids=["sidenote", "long-note"])
def test_post_description_leaves_out_annotation_markup(body, selected, kind, note, post_description_client):
    page = post_description_client(body, [Annotation(1, "sample", Selector(kind, 0, selected), note)])
    assert "secret aside" in page
    assert 'data-annotation-block=' in page
    assert 'data-annotation-id="1"' in page
    assert '<meta name="description" content="para one two" />' in page
    assert '<meta property="og:description" content="para one two" />' in page


def test_post_description_preserves_authored_annotation_classes(post_description_client):
    body = ('before <span class="sidenote"><span class="n">x</span>'
            '<span class="sidenote-text">henry-owned aside</span></span> after')
    page = post_description_client(body)
    assert '<meta name="description" content="before xhenry-owned aside after" />' in page
    assert '<meta property="og:description" content="before xhenry-owned aside after" />' in page

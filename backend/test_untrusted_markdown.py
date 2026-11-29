import pytest

from forum import validate_answer
from timeline import render_timeline


def test_forum_links_are_nofollow_ugc():
    assert validate_answer("[x](https://example.test/a) <https://example.test/b>") == (
        '<p><a href="https://example.test/a" rel="nofollow ugc">x</a> '
        '<a href="https://example.test/b" rel="nofollow ugc">https://example.test/b</a></p>\n'
    )


def test_timeline_links_stay_followed():
    assert 'rel=' not in render_timeline("[x](https://example.test/a)")


@pytest.mark.parametrize("body", ["`[x](javascript:alert(1))`", "```\n[x](javascript:alert(1))\n```", "    [x](data:text/html,x)"])
def test_unsafe_link_text_in_code_is_accepted(body):
    html = validate_answer(body)
    assert "javascript:alert(1)" in html or "data:text/html,x" in html
    assert "<a" not in html


@pytest.mark.parametrize("body", [
    "[x](javascript:alert(1))",
    "[x](JaVaScRiPt:alert(1))",
    "[x](&#106;avascript:alert(1))",
    "[x]( javascript:alert(1))",
    "[x](\tvbscript:msgbox(1))",
    "[x](data:text/html,<script>alert(1)</script>)",
    "[a *b*](javascript:alert(1))",
    "*[x](javascript:alert(1))*",
])
@pytest.mark.parametrize("render", [validate_answer, render_timeline])
def test_unsafe_schemes_are_rejected(render, body):
    with pytest.raises(ValueError, match="unsafe link"):
        render(body)


@pytest.mark.parametrize("body", ["[x](<javascript:alert(1)>)", "<javascript:alert(1)>", "[x]: javascript:alert(1)\n\n[x]", "[x](java\tscript:alert(1))"])
def test_other_unsafe_forms_never_become_links(body):
    assert "<a" not in render_timeline(body)

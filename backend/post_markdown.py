import functools
import re
from html import escape

from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from anchors import add_heading_anchors


def highlight(code: str, lang: str, _attrs) -> str:
    if lang == "mermaid":
        return f'<pre class="mermaid">{escape(code)}</pre>'  # the frontend renders these
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        return ""  # markdown-it falls back to a plain escaped block
    return pygments_highlight(code, lexer, HtmlFormatter(nowrap=True))


# CommonMark + GitHub tables and strikethrough. Raw HTML is on: posts are Henry's own trusted files.
md = MarkdownIt("commonmark", {"highlight": highlight}).enable(["table", "strikethrough"])
dollarmath_plugin(md, allow_digits=False)
md.core.ruler.after("inline", "heading_anchors", add_heading_anchors)


def image_alt_text(state) -> None:
    # Entities and backslash escapes stay text_special tokens inside images (text_join only reaches top-level
    # children), and renderInlineAsText drops them, so alt="Tom &amp; Jerry" would lose the "&".
    def join(children) -> None:
        for child in children or []:
            if child.type == "text_special":
                child.type = "text"
            elif child.type == "image":
                join(child.children)

    for token in state.tokens:
        if token.type == "inline":
            join(token.children)


md.core.ruler.after("text_join", "image_alt_text", image_alt_text)


# A paragraph holding only an image with a title, ![alt](src "caption"), becomes a figure with that caption.
CAPTIONED = re.compile(r'<p>(<img\s(?:[^>]*?\s)?title="([^"]*)"[^>]*>)</p>')


def caption_figures(html: str) -> str:
    return CAPTIONED.sub(r"<figure>\1<figcaption>\2</figcaption></figure>", html)


@functools.lru_cache(maxsize=256)  # pure in body; most requests render the same few posts
def render_post(body: str) -> str:
    return caption_figures(md.render(body, {"heading_anchors": True}))

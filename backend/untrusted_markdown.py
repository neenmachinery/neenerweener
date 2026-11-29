"""safe CommonMark rendering and text extraction for untrusted text."""
from __future__ import annotations
import logging
import re
from collections.abc import Callable
from html import escape
from typing import TypeVar
from markdown_it import MarkdownIt

_UNSAFE_SCHEME = re.compile(r"^(?:javascript|vbscript|data):", re.IGNORECASE)
_UNSAFE_MARKDOWN_LINK = re.compile(r"\]\(\s*(?:javascript|vbscript|data):", re.IGNORECASE)
_markdown = MarkdownIt("commonmark", {"html": False}).disable("image")
logger = logging.getLogger(__name__)
T = TypeVar("T")
UNAVAILABLE = "content unavailable"
UNAVAILABLE_HTML = f"<p>{escape(UNAVAILABLE)}</p>"

def _validate_links(tokens, *, absolute_links: bool, max_links: int | None) -> None:
    links = 0
    for token in tokens:
        if token.type != "inline" or not token.children:
            continue
        for child in token.children:
            # markdown-it leaves a rejected javascript:/data:/vbscript: link as text; reject it
            # here so the writer sees an error. Code spans are separate tokens and pass.
            if child.type == "text" and _UNSAFE_MARKDOWN_LINK.search(child.content):
                raise ValueError("unsafe link")
            if child.type != "link_open":
                continue
            links += 1
            href = child.attrGet("href") or ""
            if _UNSAFE_SCHEME.match(href.strip()) or href.startswith("\\") or (absolute_links and not re.match(r"^https?://", href, re.I)):
                raise ValueError("unsafe link")
    if max_links is not None and links > max_links:
        raise ValueError("too many links")

def validate_untrusted_text(value: str, *, maximum: int, allow_empty: bool = False) -> str:
    if len(value) > maximum or "\x00" in value or (not allow_empty and not value.strip()):
        raise ValueError("invalid text")
    try: value.encode("utf-8")
    except UnicodeEncodeError as exc: raise ValueError("invalid text") from exc
    return value

def parse_untrusted_markdown(body: str, *, maximum: int, absolute_links: bool = False, max_links: int | None = None):
    validate_untrusted_text(body, maximum=maximum)
    tokens = _markdown.parse(body)
    _validate_links(tokens, absolute_links=absolute_links, max_links=max_links)
    return tokens

def render_untrusted_markdown(body: str, *, maximum: int = 5000, absolute_links: bool = False, max_links: int | None = None) -> str:
    tokens = parse_untrusted_markdown(body, maximum=maximum, absolute_links=absolute_links, max_links=max_links)
    return _markdown.renderer.render(tokens, _markdown.options, {})

def extract_plain_text(body: str, *, maximum: int = 5000) -> str:
    tokens = parse_untrusted_markdown(body, maximum=maximum, absolute_links=False, max_links=None)
    out: list[str] = []
    def visit(items):
        for token in items:
            if token.type in {"text", "code_inline", "code_block", "fence"}: out.append(token.content)
            elif token.children: visit(token.children)
            elif token.type in {"softbreak", "hardbreak", "paragraph_close", "heading_close", "list_item_close"}: out.append("\n")
    visit(tokens)
    return "".join(out)

def validate_untrusted_markdown(body: str, *, maximum: int) -> str:
    """Render agent forum Markdown; its links are user-generated, so search engines must not follow them."""
    tokens = parse_untrusted_markdown(body, maximum=maximum, absolute_links=True, max_links=3)
    for token in tokens:
        for child in token.children or ():
            if child.type == "link_open": child.attrSet("rel", "nofollow ugc")
    return _markdown.renderer.render(tokens, _markdown.options, {})

def read_stored(kind: str, row_id: object, read: Callable[[], T]) -> T | None:
    """Re-validate stored untrusted Markdown on a read path. A row that fails today's rules (stored before a
    stricter rule) logs one warning with its id, never its content, and reads as None so the page stays up."""
    try:
        return read()
    except ValueError:
        logger.warning("invalid stored %s id=%s", kind, row_id)
        return None

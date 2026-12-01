import functools
import io
import os
import posixpath
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pygments.formatters import HtmlFormatter
from pygments.lexers import TextLexer, get_lexer_for_filename
from pygments.util import ClassNotFound

from post_markdown import md

router = APIRouter()


CODE_DIR = Path(os.environ.get("CODE_DIR", Path(__file__).parent.parent / "code"))


PROJECT = re.compile(r"[a-z0-9-]+")


def contained_file(root: Path, path: str) -> Path | None:
    """The file at root/path, or None if it is missing or resolves (via .., an absolute path, or a symlink) outside root."""
    root = root.resolve()
    try:
        requested = (root / path).resolve()
        requested.relative_to(root)
        return requested if requested.is_file() else None
    except (OSError, ValueError):  # outside root, a NUL byte, or a name too long for the OS
        return None


def is_project(project: str) -> bool:
    """Whether CODE_DIR/project is a real project directory: a valid name, not a symlink, directly inside CODE_DIR."""
    if not PROJECT.fullmatch(project):
        return False
    root = CODE_DIR / project
    try:
        return not root.is_symlink() and root.is_dir() and root.resolve().parent == CODE_DIR.resolve()
    except OSError:
        return False


def project_names() -> list[str]:
    try:
        entries = list(CODE_DIR.iterdir()) if CODE_DIR.is_dir() else []
    except OSError:
        return []
    return sorted(path.name for path in entries if is_project(path.name))


def project_root(project: str) -> Path:
    if not is_project(project):
        raise HTTPException(404, "project not found")
    return (CODE_DIR / project).resolve()


def project_file(project: str, path: str) -> Path:
    file = contained_file(project_root(project), path)
    if not file:
        raise HTTPException(404, "file not found")
    return file


def project_files(root: Path) -> list[str]:
    return sorted(
        rel for p in root.rglob("*")
        if contained_file(root, rel := p.relative_to(root).as_posix())
    )


def rewrite_readme_link(project: str, url: str, prefix: str) -> str | None:
    target = posixpath.normpath(posixpath.join(".", url))
    if posixpath.isabs(target) or target == ".." or target.startswith("../"):
        return None
    return f"{prefix}/{project}/{target}"


def _demote_readme_heading_tokens(tokens):
    for token in tokens:
        if token.type not in {"heading_open", "heading_close"}:
            continue
        source = token.tag[1]
        token.tag = f"h{min(int(source) + 1, 6)}"
        if token.type == "heading_open":
            token.attrSet("class", f"readme-h{source}")


def readme_html(project: str, root: Path) -> str | None:
    readme = contained_file(root, "README.md")
    if not readme:
        return None
    tokens = md.parse(readme.read_text(encoding="utf-8-sig"))
    # The project name in the page crumbs is the page's one h1, so README headings sit one level below it.
    _demote_readme_heading_tokens(tokens)
    # Relative README links point into the snapshot: images load raw bytes, links open the code view.
    for token in tokens:
        for child in token.children or []:
            attr = "src" if child.type == "image" else "href" if child.type == "link_open" else None
            url = child.attrGet(attr) if attr else None
            if url and not re.match(r"^([a-z][a-z0-9+.-]*:|/|#)", url, re.I):
                prefix = "/code-raw" if attr == "src" else "/code"
                rewritten = rewrite_readme_link(project, url, prefix)
                if rewritten:
                    child.attrSet(attr, rewritten)
                else:
                    child.attrs.pop(attr, None)
    return md.renderer.render(tokens, md.options, {})


@functools.lru_cache(maxsize=64)
def _project_payload(project: str, root: Path, version: tuple[int, int]) -> dict:
    return {"name": project, "files": project_files(root), "readme_html": readme_html(project, root)}


@router.api_route("/api/code/{project}", methods=["GET", "HEAD"])
def get_project(project: str) -> dict:
    root = project_root(project)
    # make code-sync renames a fresh directory into place, so the root's inode changes; snapshots are never edited by hand.
    stat = root.stat()
    return _project_payload(project, root, (stat.st_ino, stat.st_mtime_ns))


@router.api_route("/api/code/{project}/file/{path:path}", methods=["GET", "HEAD"])
def get_code_file(project: str, path: str):
    file = project_file(project, path)
    data = file.read_bytes()
    try:
        code = data.decode("utf-8")
    except UnicodeDecodeError:
        code = None
    if code is None or "\0" in code:  # NUL: git's binary check, catches ASCII-only data files
        return {"path": path, "binary": True}
    return {"path": path, "html": "".join(f'<span class="line">{line}</span>\n' for line in highlighted_lines(file.name, code))}


def highlighted_lines(name: str, code: str) -> list[str]:
    """One HTML line per line of code, numbered as /code-raw and editors number them: split on \\n only (CRLF counts as one
    line end), and a final newline adds no empty line."""
    try:
        lexer = get_lexer_for_filename(name, code)
    except ClassNotFound:
        lexer = TextLexer()
    text = code.replace("\r\n", "\n")
    if not text.endswith("\n"):
        text += "\n"
    # get_tokens would strip leading and trailing blank lines and turn a lone \r into a line break, so lex the text as is.
    tokens = [(token, value) for _, token, value in lexer.get_tokens_unprocessed(text)]
    if "".join(value for _, value in tokens) != text:  # a lexer that rewrites its input (RobotFramework splits on \x0c and U+2028)
        tokens = [(token, value) for _, token, value in TextLexer().get_tokens_unprocessed(text)]
    out = io.StringIO()
    # Pygments closes its spans at each \n, so every line can be wrapped for CSS line numbers.
    HtmlFormatter(nowrap=True).format(tokens, out)
    # An HTML parser would read a lone \r as a line break; &#13; keeps it inside its line.
    return out.getvalue().replace("\r", "&#13;").split("\n")[:-1]


# Only images keep their own type. Anything else served with a guessed type (text/html, text/javascript, ...)
# could be loaded as a script or page on the site origin, e.g. by README raw HTML.
RAW_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
}


def raw_media_type(file: Path) -> str:
    image = RAW_IMAGE_TYPES.get(file.suffix.lower())
    if image:
        return image
    try:
        text = file.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return "application/octet-stream"
    return "application/octet-stream" if "\0" in text else "text/plain; charset=utf-8"


@router.api_route("/code-raw/{project}/{path:path}", methods=["GET", "HEAD"])
def get_code_raw(project: str, path: str):
    file = project_file(project, path)
    # sandbox: a raw SVG opened directly cannot run scripts on the site origin; nosniff keeps the types above binding.
    return FileResponse(
        file,
        media_type=raw_media_type(file),
        headers={"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"},
    )

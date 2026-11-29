import logging
import re
from datetime import date, datetime
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


FILENAME = re.compile(r"^([a-z0-9-]+)\.md$")


def split_frontmatter(text: str) -> tuple[dict | None, str]:
    match = re.match(r"^---\r?\n(.*?)(?:\r?\n)---(?:\r?\n|$)", text, re.S)
    if not match:
        if text.startswith(("---\n", "---\r\n")):
            raise ValueError("missing frontmatter delimiter")
        return None, text
    try:
        metadata = yaml.safe_load(match[1]) or {}
    except Exception as exc:
        raise ValueError("invalid frontmatter") from exc
    if not isinstance(metadata, dict):
        raise ValueError("invalid frontmatter")
    return metadata, text[match.end():]


def parse_date(value) -> str | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        for format in ("%Y-%m-%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(value, format).date().isoformat()
            except ValueError:
                pass
    return None


def _is_scalar_text(value: str) -> bool:
    return not any("\ud800" <= char <= "\udfff" for char in value)


def parse_tags(value) -> list[str] | None:
    """`tags: [a, b]` or `tags: a`, lowercased and deduplicated; None if invalid."""
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    if any(item is None or isinstance(item, (list, dict)) for item in items):
        return None
    tags = [t for item in items if (t := str(item).strip().lower())]
    if any(not _is_scalar_text(tag) for tag in tags):
        return None
    return list(dict.fromkeys(tags))


def load(path: Path, draft: bool = False) -> dict | None:
    m = FILENAME.match(path.name)
    if not m:
        return None
    slug = m[1]
    try:
        metadata, body = split_frontmatter(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        logger.warning("invalid frontmatter in %s", path.name)
        return None
    if metadata is None:
        if not draft:
            logger.warning("invalid frontmatter in %s", path.name)
            return None
        metadata = {}

    if "title" in metadata:
        title = metadata["title"]
        if title is None or isinstance(title, (list, dict)):
            logger.warning("invalid post metadata in %s", path.name)
            return None
        title = str(title).strip()
    else:
        title = slug if draft else ""
    if not title or not _is_scalar_text(title):
        logger.warning("invalid post metadata in %s", path.name)
        return None

    parsed_date = parse_date(metadata.get("date"))
    if not draft and parsed_date is None:
        logger.warning("invalid post metadata in %s", path.name)
        return None
    if "excerpt" in metadata:
        excerpt = metadata["excerpt"]
        if excerpt is None or isinstance(excerpt, (list, dict)):
            logger.warning("invalid post metadata in %s", path.name)
            return None
        excerpt = str(excerpt)
        if not _is_scalar_text(excerpt):
            logger.warning("invalid post metadata in %s", path.name)
            return None
    else:
        excerpt = None
    tags = parse_tags(metadata.get("tags"))
    if tags is None:
        logger.warning("invalid post metadata in %s", path.name)
        return None
    return {
        "slug": slug, "date": parsed_date, "title": title, "excerpt": excerpt, "tags": tags, "body": body, "draft": draft,
    }


_loaded: dict[tuple[Path, bool], tuple[bytes, dict | None]] = {}


def load_cached(path: Path, draft: bool = False) -> dict | None:
    """load(), parsed again only when the file's bytes change, so a dev edit shows on the next request."""
    try:
        data = path.read_bytes()
    except OSError:
        return load(path, draft)
    cached = _loaded.get((path, draft))
    if cached is None or cached[0] != data:
        cached = _loaded[(path, draft)] = data, load(path, draft)
    return cached[1]

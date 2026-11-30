import json
import re
from html import escape, unescape
from urllib.parse import quote

from fastapi.encoders import jsonable_encoder

from media import SM_EDGE, fit
from time_format import compact_timestamp, full_timestamp, utc_datetime


def url_tag(tag: str) -> str:
    return quote(tag, safe="-_.!~*'()")


def _tags(tags: list[str]) -> str:
    return '<span class="tags">' + "".join(
        f'<a href="/?tag={url_tag(tag)}">#{escape(tag, quote=False)}</a>' for tag in tags
    ) + "</span>"


def _tag_filter(posts: list[dict], selected_tag: str | None) -> str:
    counts: dict[str, int] = {}
    for post in posts:
        for tag in post["tags"]:
            counts[tag] = counts.get(tag, 0) + 1
    if not counts:
        return ""
    all_link = '<a href="/" aria-current="page">all</a>' if selected_tag is None else '<a href="/">all</a>'
    links = [all_link]
    # match JavaScript string comparison, which compares UTF-16 code units
    links.extend(
        f'<a href="/?tag={url_tag(tag)}"'
        f'{" aria-current=\"page\"" if tag == selected_tag else ""}>#{escape(tag, quote=False)}<span class="muted"> {count}</span></a>'
        # The post loader guarantees that tags contain only Unicode scalar values.
        for tag, count in sorted(counts.items(), key=lambda item: item[0].encode("utf-16-be"))
    )
    return f'<nav class="tag-filter" aria-label="tags">{"".join(links)}</nav>'


def site_footer(current: str | None) -> str:
    """The site footer on every server page; Footer in App.tsx mirrors it."""
    mark = ' aria-current="page"'
    return (
        f'<footer><nav aria-label="site"><a href="/"{mark if current == "home" else ""}>neenerweener</a>'
        f'<a href="/timeline"{mark if current == "timeline" else ""}>timeline</a>'
        f'<a href="/feed.xml">rss</a></nav></footer>'
    )


def _post_row(post: dict) -> str:
    excerpt = f'<div class="excerpt muted">{escape(post["excerpt"])}</div>' if post["excerpt"] else ""
    draft = '<span class="draft muted">draft</span>' if post["draft"] else ""
    return (
        f'<li><div class="post-info"><a href="/posts/{escape(post["slug"])}">{escape(post["title"])}</a>'
        f'{excerpt}{_tags(post["tags"])}</div>{draft}</li>'
    )


def home_markup(posts: list[dict], selected_tag: str | None) -> str:
    if not posts:
        body = '<p class="muted">no posts yet</p>'
    else:
        shown = [post for post in posts if selected_tag is None or selected_tag in post["tags"]]
        empty = '<p class="muted">no posts with this tag</p>' if not shown else ""
        body = _tag_filter(posts, selected_tag) + empty + f'<ul class="posts">{"".join(_post_row(post) for post in shown)}</ul>'
    return f'<main><h1 class="sr-only">neenerweener</h1>{body}{site_footer("home" if selected_tag is None else None)}</main>'


def not_found_page(label: str, back: bool = False, status_code: int = 404) -> tuple[dict, dict, str, int]:
    """The one not-found view; the React app reads it from the preload and renders the same markup."""
    heading = f'<h1 class="muted">{escape(label)}</h1>'
    heading = f'<div class="has-back"><a class="back" href="/" aria-label="back">←</a>{heading}</div>' if back else f'{heading}<a href="/">neenerweener</a>'
    markup = f'<main>{heading}{site_footer(None)}</main>'
    page = {"kind": "not-found", "label": label, "back": back}
    return {"page": page}, {"title": "not found" if status_code == 404 else label, "robots": "noindex"}, markup, status_code


def summary(html: str, limit: int = 200) -> str:
    """The start of the first paragraph as plain text, for link previews."""
    first = re.search(r'<p(?: data-annotation-block="[^"]+")?>(.*?)</p>', html, re.S)
    text = re.sub(r"<[^>]+>", "", first[1]) if first else ""
    text = " ".join(unescape(text).split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def timeline_markup(page: dict | None, profile: dict) -> str:
    """The first timeline page as the client renders it; None means the timeline is unavailable."""
    entries = page["entries"] if page else []
    if page is None:
        content = '<p class="muted">could not load timeline</p>'
    elif not entries and page["next_cursor"] is None:
        content = '<p class="muted">nothing here yet</p>'
    else:
        items = []
        avatar = avatar_markup(profile)
        name = f'<span class="name">{escape(profile["display_name"], quote=False)}</span>'
        if profile["handle"]:
            name += f'<span class="handle">@{escape(profile["handle"], quote=False)}</span>'
        for entry in entries:
            edited = ""
            if entry.get("edited_at"):
                edited_full = escape(full_timestamp(entry["edited_at"], entry["edited_zone"]))
                edited = (
                    f'<span aria-hidden="true">·</span><span class="edited" title="{edited_full}">'
                    f'edited<span class="sr-only"> {edited_full}</span></span>'
                )
            created = entry["created_at"]
            created_utc = utc_datetime(created).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            created_full = escape(full_timestamp(created, entry["created_zone"]))
            items.append(
                f'<article class="timeline-entry" id="entry-{entry["id"]}">{avatar}<div class="entry-main">'
                f'<header>{name}<span class="when"><span aria-hidden="true">·</span>'
                f'<a href="#entry-{entry["id"]}" aria-label="{created_full}">'
                f'<time datetime="{escape(created_utc)}" title="{created_full}">{compact_timestamp(created, page["now"])}</time>'
                f'</a>{edited}</span></header>'
                f'<div class="entry-body">{entry["html"]}</div>'
                f'{media_markup(entry["media"])}'
                "</div></article>"
            )
        content = f'<div class="timeline">{"".join(items)}</div>'
    if page is not None and page["next_cursor"] is not None:
        cursor = page["next_cursor"]
        content += f'<div class="load-more"><a href="/timeline?before={cursor}">load more</a></div>'
    if page is not None:
        content += '<p class="sr-only" role="status"></p>'  # the React page's always-mounted status region
    return f'<main><article><h1>timeline</h1>{content}</article>{site_footer("timeline")}</main>'


# A single image keeps its shape up to this height (CSS px); 2 to 4 images fill a grid of fixed cell shapes.
SINGLE_IMAGE_MAX_HEIGHT = 512


# Rendered widths for the sizes hints, from frontend/src/index.css (test_media_sizes_follow_the_css checks them):
# 1rem is 15px, main is at most 52rem wide with 1.25rem side padding, images sit right of the 44px avatar and
# its 12px gap, a single image is capped at 100% - 2px, and the 2 to 4 image grid has a 1px border and a 2px
# gap between its two columns.
PAGE_MAX_WIDTH = 52 * 15  # 780: above this the column stops growing


SINGLE_GUTTER = 2 * 1.25 * 15 + 44 + 12 + 2  # 95.5: window width minus a single image's widest box


GRID_SIZES = "(max-width: 780px) calc(50vw - 48.75px), 341.25px"  # (window - 97.5px) / 2, capped at (780 - 97.5) / 2


def avatar_markup(profile: dict) -> str:
    """The poster's 44px picture, or a circle with the initial; Avatar in App.tsx renders the same markup."""
    if not profile["avatar_id"]:
        return f'<div class="avatar" aria-hidden="true">{escape(profile["avatar_initial"], quote=False)}</div>'
    base = f'/media/{escape(profile["avatar_id"])}'
    return (
        f'<img class="avatar" sizes="44px" width="44" height="44" alt="" aria-hidden="true" '
        f'srcset="{base}/sm.webp 96w, {base}/lg.webp 192w" src="{base}/sm.webp">'
    )


def media_markup(media: list[dict]) -> str:
    """An entry's images like a tweet's; EntryMedia in App.tsx renders the same markup."""
    if not media:
        return ""
    items = []
    for item in media:
        width, height = item["width"], item["height"]
        base = f'/media/{escape(item["id"])}'
        sm_width = fit(width, height, SM_EDGE)[0]
        srcset = f"{base}/sm.webp {sm_width}w" + (f", {base}/lg.webp {width}w" if sm_width < width else "")
        if len(media) == 1:
            # The width and height attributes reserve the box before the image loads, so nothing shifts.
            if height > SINGLE_IMAGE_MAX_HEIGHT:
                width, height = max(1, round(width * SINGLE_IMAGE_MAX_HEIGHT / height)), SINGLE_IMAGE_MAX_HEIGHT
            # It shows at min(width, window - gutter), so the window width where the cap starts is the breakpoint.
            sizes = (
                f"(max-width: {min(width + SINGLE_GUTTER, PAGE_MAX_WIDTH)}px) calc(100vw - {SINGLE_GUTTER}px), "
                f"{min(width, PAGE_MAX_WIDTH - SINGLE_GUTTER)}px"
            )
        else:
            sizes = GRID_SIZES
        label = "" if item["alt"] else ' aria-label="open image"'
        items.append(
            # React writes srcset and src last; the same order here keeps the two markups equal.
            f'<a href="{base}/lg.webp"{label}><img sizes="{sizes}" width="{width}" height="{height}" '
            f'alt="{escape(item["alt"])}" loading="lazy" decoding="async" srcset="{srcset}" src="{base}/sm.webp"></a>'
        )
    return f'<div class="media media-{len(media)}">{"".join(items)}</div>'


def post_markup(post: dict) -> str:
    # Mirrors PostPage in App.tsx so the swap to the React page is not visible.
    tags = "".join(f'<a href="/?tag={url_tag(t)}">#{escape(t)}</a>' for t in post["tags"])
    return (
        '<main><article><div class="has-back post-head"><a class="back" href="/" aria-label="back">←</a>'
        f'<h1>{escape(post["title"])}</h1></div><div class="meta"><span class="tags">{tags}</span></div>'
        f'<div>{post["html"]}</div></article>{site_footer(None)}</main>'
    )


def fill_index(index: str, preload: dict, head: dict, markup: str, canonical_path: str) -> str:
    from head import head_tags

    tags = head_tags(preload["page"]["kind"], head, canonical_path)
    tags += ['<link rel="alternate" type="application/atom+xml" href="/feed.xml" title="Atom feed" />']
    # "<" escaped so post text cannot close the script tag.
    data = json.dumps(jsonable_encoder(preload)).replace("<", "\\u003c")
    tags.append(f'<script id="preload" type="application/json">{data}</script>')
    index = re.sub(r"<title>.*?</title>", "", index, count=1, flags=re.S)
    index = index.replace("</head>", "\n".join(tags) + "\n</head>", 1)
    return re.sub(r'<div id="root">\s*</div>', lambda _: f'<div id="root">{markup}</div>', index, count=1)

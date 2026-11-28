"""The Content-Security-Policy and its violation-report sink: each report becomes one truncated log line."""

import functools
import json
import logging
import re
import time

logger = logging.getLogger(__name__)

REPORT_PATH = "/api/csp-report"
# The admin post preview is a srcdoc frame, so this policy applies inside it too (with the frame's own meta policy):
# - style-src 'unsafe-inline': mermaid writes <style> elements and style attributes; posts and READMEs carry style
#   attributes; the preview frame has an inline <style>. Scripts stay hash/'self' only.
# - font-src data:: the KaTeX stylesheet inlines a font.
# - img-src data:: the preview shows images pasted since the last save as data: URLs; blob: for the local previews
#   of images being attached in the admin compose and profile forms.
# - base-uri 'self': the preview frame's <base href="<origin>/">.
# - the script hash: index.html's inline theme script.
# {site}: 'self', plus the admin origin on admin pages. WebKit binds the inherited 'self' to the sandboxed preview
# frame's opaque origin once the frame has its own meta policy, so there site styles, images, fonts and <base> need
# the explicit origin. script-src keeps plain 'self': the frame's scripts load by nonce.
_TEMPLATE = (
    "default-src 'self'; script-src 'self' 'sha256-qOhFsq0QMV2REqNwk5hGH5bZE9SkX6gt6yeyKdYPv+U='; "
    "style-src {site} 'unsafe-inline'; img-src {site} blob: data:; font-src {site} data:; connect-src 'self'; "
    "object-src 'none'; base-uri {site}; frame-ancestors 'none'; form-action 'self'; "
    f"report-uri {REPORT_PATH}; report-to csp"
)
POLICY = _TEMPLATE.format(site="'self'")
_ORIGIN = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]+)?")


@functools.cache
def admin_policy(origin: str | None) -> str:
    """The policy for admin pages; origin is the validated ADMIN_ORIGIN, or None when it is unset or invalid."""
    if origin is None or not _ORIGIN.fullmatch(origin):  # never let a config value add other sources or directives
        return POLICY
    return _TEMPLATE.format(site=f"'self' {origin}")
REPORTING_ENDPOINTS = f'csp="{REPORT_PATH}"'
CONTENT_TYPES = ("application/csp-report", "application/reports+json")

MAX_BODY = 8 * 1024
REPORTS_PER_WINDOW = 60
WINDOW_SECONDS = 60.0
FIELD_LIMIT = 200
# One process-wide window: a flood of reports costs a bounded number of log lines and no memory.
_window_start = 0.0
_window_count = 0

# report-uri bodies use kebab-case keys; Reporting API bodies use camelCase, whatever the content type (WebKit sends
# a Reporting API body as application/csp-report). Each pair names one logged field.
_FIELDS = {
    "document": ("document-uri", "documentURL"),
    "directive": ("effective-directive", "effectiveDirective"),
    "blocked": ("blocked-uri", "blockedURL"),
    "source": ("source-file", "sourceFile"),
    "line": ("line-number", "lineNumber"),
    "disposition": ("disposition", "disposition"),
    "sample": ("script-sample", "sample"),
}


def _allow() -> bool:
    global _window_start, _window_count
    now = time.monotonic()
    if now - _window_start >= WINDOW_SECONDS:
        if _window_count > REPORTS_PER_WINDOW:
            logger.warning("csp reports dropped %d", _window_count - REPORTS_PER_WINDOW)
        _window_start, _window_count = now, 0
    _window_count += 1
    return _window_count <= REPORTS_PER_WINDOW


def _bodies(data) -> list:
    if isinstance(data, dict) and "csp-report" in data:  # report-uri
        return [data["csp-report"]]
    # Reporting API: a batch of {type, body} (application/reports+json), or one such object (WebKit, as csp-report)
    reports = data if isinstance(data, list) else [data]
    return [r.get("body") for r in reports if isinstance(r, dict) and r.get("type") == "csp-violation"]


def log_reports(raw: bytes) -> int:
    """Log each violation in one request body (already bounded by MAX_BODY) and return the response status."""
    try:
        data = json.loads(raw)
    except ValueError:
        return 400
    for body in _bodies(data):
        if isinstance(body, dict) and _allow():
            index = 0 if "document-uri" in body or "blocked-uri" in body else 1
            fields = {name: keys[index] for name, keys in _FIELDS.items()}
            summary = {name: str(body[key])[:FIELD_LIMIT] for name, key in fields.items() if body.get(key) is not None}
            logger.warning("csp violation %s", json.dumps(summary, sort_keys=True))
    return 204

"""The Content-Security-Policy and its violation-report sink: each report becomes one truncated log line."""

import json
import logging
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
POLICY = (
    "default-src 'self'; script-src 'self' 'sha256-qOhFsq0QMV2REqNwk5hGH5bZE9SkX6gt6yeyKdYPv+U='; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; font-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'; "
    f"report-uri {REPORT_PATH}; report-to csp"
)
REPORTING_ENDPOINTS = f'csp="{REPORT_PATH}"'
CONTENT_TYPES = ("application/csp-report", "application/reports+json")

MAX_BODY = 8 * 1024
REPORTS_PER_WINDOW = 60
WINDOW_SECONDS = 60.0
FIELD_LIMIT = 200
# One process-wide window: a flood of reports costs a bounded number of log lines and no memory.
_window_start = 0.0
_window_count = 0

# report-uri bodies (application/csp-report) use kebab-case keys; Reporting API bodies (application/reports+json)
# use camelCase. Each pair names one logged field.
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
        _window_start, _window_count = now, 0
    _window_count += 1
    return _window_count <= REPORTS_PER_WINDOW


def _bodies(content_type: str, data) -> list:
    if content_type == "application/csp-report":
        return [data.get("csp-report")] if isinstance(data, dict) else []
    if isinstance(data, list):  # application/reports+json: a batch of {type, body}
        return [r.get("body") for r in data if isinstance(r, dict) and r.get("type") == "csp-violation"]
    return []


def log_reports(content_type: str, raw: bytes) -> int:
    """Log each violation in one request body (already bounded by MAX_BODY) and return the response status."""
    try:
        data = json.loads(raw)
    except ValueError:
        return 400
    kebab = content_type == "application/csp-report"
    for body in _bodies(content_type, data):
        if isinstance(body, dict) and _allow():
            summary = {
                name: str(body[key])[:FIELD_LIMIT]
                for name, keys in _FIELDS.items()
                if (key := keys[0 if kebab else 1]) in body and body[key] is not None
            }
            logger.warning("csp violation %s", json.dumps(summary, sort_keys=True))
    return 204

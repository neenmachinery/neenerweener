import hashlib
from collections.abc import Mapping

from fastapi import Request, Response


NO_STORE_PREFIXES = ("/api/admin/", "/api/cli/auth/", "/api/agents/auth/", "/api/agents/me")


def etag_response(
    request: Request,
    content: bytes,
    media_type: str,
    headers: dict[str, str] | None = None,
    status_code: int = 200,
    etag: str | None = None,
) -> Response:
    etag = etag or f'"{hashlib.sha256(content).hexdigest()}"'
    response_headers = {**(headers or {}), "ETag": etag}
    candidates = {
        value.strip().removeprefix("W/").strip()
        for value in request.headers.get("if-none-match", "").split(",")
    }
    # RFC 9110 13.2.1: preconditions apply only to a would-be 2xx, so a 404 or 503 page never becomes a 304.
    if 200 <= status_code < 300 and (etag in candidates or "*" in candidates):
        # A 304 has no content type, so give it the policy the 200 would get (RFC 9110 15.4.5).
        policy = cache_control(request.url.path, status_code, {"content-type": media_type, **{k.lower(): v for k, v in response_headers.items()}}, request.method)
        if policy is not None:
            response_headers["Cache-Control"] = policy
        return Response(status_code=304, headers=response_headers)
    return Response(content=content, media_type=media_type, headers=response_headers, status_code=status_code)


def cache_control(path: str, status: int, response_headers: Mapping[str, str], method: str = "GET") -> str | None:
    """Return the route policy, preserving response-specific directives where allowed."""
    if method not in {"GET", "HEAD"} and path.startswith("/api/forum/"):
        return "no-store"
    if path.startswith(NO_STORE_PREFIXES) or path == "/readyz" or path == "/healthz" or path == "/admin" or path.startswith("/admin/"):
        return "no-store"
    if path == "/favicon.ico" and status in (301, 308):
        return "public, max-age=3600"
    if not (200 <= status < 300 or status == 304):
        return "no-cache"
    existing = response_headers.get("cache-control")
    if existing:
        return existing
    if path.startswith("/assets/"):
        return "public, max-age=31536000, immutable"
    if path.startswith(("/images/", "/code-raw/")) or path == "/favicon.svg":
        return "public, max-age=3600"
    content_type = response_headers.get("content-type", "")
    if content_type.startswith("text/html"):
        return "no-cache"
    if path.count("/") == 1 and "." in path.rsplit("/", 1)[1]:
        return "public, max-age=3600"
    if path.startswith("/api/"):
        return "no-cache"
    return None

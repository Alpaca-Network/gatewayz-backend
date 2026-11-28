"""
Browser security headers on every API response.

Adds, unless the route already set them:

* ``Strict-Transport-Security: max-age=63072000; includeSubDomains`` (2 years)
* ``X-Content-Type-Options: nosniff``
* ``X-Frame-Options: DENY``
* ``Content-Security-Policy: frame-ancestors 'none'``

Pure ASGI: it only edits the ``http.response.start`` message, never the body,
so streaming responses (SSE / ndjson) are passed through chunk by chunk and
CORS headers set by inner layers are left as they are. The CSP carries only
``frame-ancestors``, so it doesn't restrict what pages such as ``/docs`` load.
"""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

HSTS_VALUE = "max-age=63072000; includeSubDomains"

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"strict-transport-security", HSTS_VALUE.encode("latin-1")),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware that appends the security headers above."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                for name, value in SECURITY_HEADERS:
                    if name not in present:
                        headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)

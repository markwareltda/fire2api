from __future__ import annotations

import logging
import re
import time
import uuid

from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..utils.response import error_json_response

BODY_LIMIT_BYTES = 1_048_576

logger = logging.getLogger("fire2api.request")
SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestBodyTooLarge(HTTPException):
    """Prevent FastAPI's body parser from converting the limit error to a generic 400."""

    def __init__(self) -> None:
        super().__init__(status_code=413)


async def oversized_body_response(request: Request, exc: Exception) -> JSONResponse:
    return error_json_response(
        413,
        "Body excede o limite permitido",
        [{"detail": "REQUEST_TOO_LARGE"}],
        {"request_id": request.state.request_id},
    )


class RequestSecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = get_route_path(scope)
        headers = Headers(scope=scope)
        incoming = headers.get("x-request-id", "")
        request_id = incoming if SAFE_REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        consumed = 0

        async def limited_receive():
            nonlocal consumed
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > BODY_LIMIT_BYTES:
                    raise RequestBodyTooLarge
            return message

        async def secure_send(message):
            if message["type"] == "http.response.start":
                response_headers = list(message.setdefault("headers", []))
                if scope.get("scheme") == "https":
                    for index, (name, value) in enumerate(response_headers):
                        if name.lower() == b"set-cookie" and value.startswith(b"session="):
                            if b"; secure" not in value.lower():
                                response_headers[index] = (name, value + b"; Secure")
                if path.startswith("/api/") or path == "/":
                    response_headers.append((b"cache-control", b"no-store"))
                message["headers"] = response_headers
                response_headers.extend(
                    [
                        (b"x-request-id", request_id.encode()),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
                        (b"content-security-policy", b"frame-ancestors 'none'"),
                    ]
                )
            await send(message)

        started = time.monotonic()
        try:
            lengths = headers.getlist("content-length")
            if lengths and (
                len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,20}", lengths[0])
                or int(lengths[0]) > BODY_LIMIT_BYTES
            ):
                raise RequestBodyTooLarge
            await self.app(scope, limited_receive, secure_send)
        except RequestBodyTooLarge as exc:
            response = await oversized_body_response(Request(scope), exc)
            await response(scope, receive, secure_send)
        finally:
            logger.info(
                "request method=%s path=%r request_id=%s duration_ms=%d",
                scope.get("method"),
                path,
                request_id,
                int((time.monotonic() - started) * 1000),
            )

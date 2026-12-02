"""Upload size limit (`API_MAX_UPLOAD_BYTES`, default 25 MiB).

Two layers, because the multipart body is spooled to disk before an endpoint runs:
1. `UploadSizeLimitMiddleware` refuses the request before the body is parsed: a declared `Content-Length` that is too
   large is answered at once, and a body without one (chunked) is counted while it is read and cut off at the limit.
   The cap is on the whole request body, so it allows `MULTIPART_OVERHEAD` bytes of boundaries and headers on top.
2. The endpoint checks the exact size of the file part (`checked_upload_name`, via `measure`), which is what
   `API_MAX_UPLOAD_BYTES` means. Both upload endpoints (`POST /v1/documents` and `POST /v1/jobs/ingestion`) use it.
"""
from __future__ import annotations

import os
from pathlib import PurePath
from typing import BinaryIO, Callable, Optional, Sequence, Union

from fastapi import UploadFile
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.errors import ApiError, error_response
from app.services.errors import UnreadableDocument

DEFAULT_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MULTIPART_OVERHEAD = 16 * 1024


def max_upload_bytes() -> int:
    """`API_MAX_UPLOAD_BYTES`, read per request like the other settings. A bad value is a configuration error."""
    raw = os.getenv("API_MAX_UPLOAD_BYTES")
    if raw is None:
        return DEFAULT_MAX_UPLOAD_BYTES
    value = int(raw)
    if value <= 0:
        raise ValueError("API_MAX_UPLOAD_BYTES must be positive")
    return value


def measure(stream: BinaryIO, declared: Optional[int]) -> int:
    """Size in bytes of an uploaded file: the size the parser reported, or, when it reported none, the real length of the
    spooled stream (never assumed to be zero)."""
    if declared is not None:
        return declared
    position = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(position)
    return size


def checked_upload_name(file: UploadFile) -> str:
    """The display name of an uploaded file, after the exact checks every upload endpoint makes: it has a name, it is not
    over `API_MAX_UPLOAD_BYTES` (413) and it is not empty (an unreadable document, 422)."""
    name = PurePath((file.filename or "").replace("\\", "/")).name.strip()
    if not name:
        raise ApiError(422, "validation_error", "Il file non ha un nome.")
    size = measure(file.file, file.size)
    if size > max_upload_bytes():
        raise ApiError(413, "payload_too_large", f"File troppo grande (massimo {max_upload_bytes()} byte).")
    if size == 0:
        raise UnreadableDocument("Il file è vuoto.")
    return name


class UploadSizeLimitMiddleware:
    """Pure ASGI middleware: refuses an oversize `POST` to `path` (one path or several) with a 413.

    A declared `Content-Length` over the cap is refused before anything is read. A body without one (chunked) is counted
    as it arrives: once over the cap the application is told the client went away, whatever it answers is discarded and
    the 413 is sent instead (the framework would otherwise turn the read error into a 400 or 500)."""

    def __init__(self, app: ASGIApp, *, path: Union[str, Sequence[str]],
                 limit: Callable[[], int] = max_upload_bytes) -> None:
        self.app = app
        self.paths = frozenset([path] if isinstance(path, str) else path)
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return
        cap = self.limit() + MULTIPART_OVERHEAD
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > cap:
            await self._refuse(scope, receive, send)
            return

        seen = 0
        exceeded = False

        async def counting_receive() -> Message:
            nonlocal seen, exceeded
            if exceeded:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > cap:
                    exceeded = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if not exceeded:
                await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded:
            await self._refuse(scope, receive, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = error_response(413, "payload_too_large", f"File troppo grande (massimo {self.limit()} byte).")
        await response(scope, receive, send)

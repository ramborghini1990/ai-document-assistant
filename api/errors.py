"""One error envelope for every failure: `{"error": {"code", "message", "details"}}`.

Service and storage errors map to a fixed status table (ADR 0002). A bare `ValueError` is deliberately not mapped:
the services raise their own typed errors for bad input, so a stray `ValueError` is a defect (or a corrupt stored
row) and must surface as a 500, never as a client error.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple, Type

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.services.errors import (AccessDenied, AmbiguousDocumentNames, AnswerFailed, AuthenticationFailed,
                                 AuthUnavailable, DeadlineIdConflict, DispatchBlocked, DocumentIdConflict,
                                 ErasureBlocked, ErasureNotConfigured, ExtractionFailed, InvalidRecipient, JobsUnavailable, NoDocuments, NotFound,
                                 QuotaExceeded, ReviewRejected, StaleGrid, UnknownRoute, UnreadableDocument)

logger = logging.getLogger(__name__)


class ApiError(Exception):
    """An error raised by the adapter itself (bad header, gate, size limit, rate limit). `headers` are extra response
    headers (`Retry-After` of a 429)."""

    def __init__(self, status_code: int, code: str, message: str, details: Optional[Dict[str, Any]] = None,
                 headers: Optional[Dict[str, str]] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


# (exception type, HTTP status, stable code). The types are unrelated, so the order does not matter.
SERVICE_ERRORS: Sequence[Tuple[Type[Exception], int, str]] = (
    (AuthenticationFailed, 401, "not_authenticated"),
    (AccessDenied, 403, "access_denied"),
    (AuthUnavailable, 503, "auth_unavailable"),
    (NotFound, 404, "not_found"),
    (NoDocuments, 404, "no_documents"),
    (UnreadableDocument, 422, "unreadable_document"),
    (ExtractionFailed, 422, "extraction_failed"),
    (UnknownRoute, 422, "unknown_route"),
    (ReviewRejected, 422, "review_rejected"),
    (InvalidRecipient, 422, "invalid_recipient"),
    (StaleGrid, 409, "stale_grid"),
    (AmbiguousDocumentNames, 409, "ambiguous_document_names"),
    (DocumentIdConflict, 409, "document_id_conflict"),
    (DeadlineIdConflict, 409, "deadline_id_conflict"),
    (DispatchBlocked, 409, "dispatch_blocked"),
    (ErasureBlocked, 409, "erasure_blocked"),
    (ErasureNotConfigured, 503, "erasure_not_configured"),
    (AnswerFailed, 502, "answer_failed"),
    (QuotaExceeded, 429, "quota_exceeded"),
    (JobsUnavailable, 503, "queue_unavailable"),
)


def error_response(status_code: int, code: str, message: str, details: Optional[Dict[str, Any]] = None,
                   headers: Optional[Dict[str, str]] = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, headers=headers,
                        content={"error": {"code": code, "message": message, "details": details}})


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled_error method=%s path=%s", request.method, request.url.path, exc_info=exc)
    return error_response(500, "internal_error", "Errore interno.")


async def _api_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return error_response(exc.status_code, exc.code, exc.message, exc.details, exc.headers)


async def _service_error(request: Request, exc: Exception) -> JSONResponse:
    for error_type, status_code, code in SERVICE_ERRORS:
        if isinstance(exc, error_type):
            details = {"blockers": list(exc.blockers)} if isinstance(exc, DispatchBlocked) else None
            headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
            return error_response(status_code, code, str(exc), details, headers)
    return await _unexpected(request, exc)


async def _validation_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    problems: List[Dict[str, Any]] = [
        {"loc": [str(part) for part in err.get("loc", ())], "message": str(err.get("msg", "")),
         "type": str(err.get("type", ""))} for err in exc.errors()]
    return error_response(422, "validation_error", "Richiesta non valida.", {"problems": problems})


_HTTP_CODES = {404: "not_found", 405: "method_not_allowed", 413: "payload_too_large", 415: "unsupported_media_type"}


async def _http_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    return error_response(exc.status_code, _HTTP_CODES.get(exc.status_code, "http_error"), str(exc.detail))


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    for error_type, _status, _code in SERVICE_ERRORS:
        app.add_exception_handler(error_type, _service_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected)

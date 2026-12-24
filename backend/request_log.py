"""One JSON log line per request, with a request ID and the time spent in each stage.

    {"ts": "...", "level": "info", "event": "request", "request_id": "9f2c...",
     "method": "POST", "path": "/api/search", "status": 200, "duration_ms": 41.2,
     "stages": {"retrieve_ms": 39.8}}

Every line logged while handling a request carries the same ID, and so does the response
(``X-Request-ID``), so a user's report can be matched to the log. Session tokens, Groq
keys, search text and URL parameters are never logged.
"""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Dict, Iterator, Optional

from fastapi.responses import JSONResponse

REQUEST_ID_HEADER = "X-Request-ID"
# Polled every few seconds by the host; logged at debug so it does not bury the rest.
QUIET_PATHS = {"/api/health", "/health"}

logger = logging.getLogger("repomind")

_request_id: ContextVar[Optional[str]] = ContextVar("request_id", default=None)
# A dict, not a number, so that a worker thread (which gets a copy of the context) still
# writes to the same object as the request it serves.
_stages: ContextVar[Optional[Dict[str, float]]] = ContextVar("stages", default=None)


@contextmanager
def stage(name: str) -> Iterator[None]:
    """Add the time spent in this block to the current request's log line."""
    started = time.perf_counter()
    try:
        yield
    finally:
        stages = _stages.get()
        if stages is not None:
            key = f"{name}_ms"
            stages[key] = round(stages.get(key, 0.0) + (time.perf_counter() - started) * 1000, 1)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "event": record.getMessage(),
        }
        request_id = _request_id.get()
        if request_id:
            line["request_id"] = request_id
        line.update(getattr(record, "fields", {}))
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.handlers[:] = [handler]
    logger.setLevel(level)
    logger.propagate = False


class CleanErrors:
    """Answers an unhandled exception with a plain JSON 500, and logs it in full.

    Sits inside CORS. Starlette's own handler is outside it, so its 500 carries no CORS
    headers and a cross-origin page would see a network error instead.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception:
            logger.exception("Unhandled error")
            if started:
                raise  # too late to change the response
            response = JSONResponse(status_code=500, content={"detail": "Internal server error"})
            await response(scope, receive, send)


class RequestLog:
    """Outermost ASGI middleware: a request ID and one log line."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex[:16]
        stages: Dict[str, float] = {}
        id_token, stages_token = _request_id.set(request_id), _stages.set(stages)
        status = 500
        started = time.perf_counter()

        async def send_with_id(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [
                    *message.get("headers", []),
                    (REQUEST_ID_HEADER.lower().encode(), request_id.encode()),
                ]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            quiet = scope["path"] in QUIET_PATHS and status < 400
            logger.log(
                logging.DEBUG if quiet else logging.INFO,
                "request",
                extra={
                    "fields": {
                        "method": scope["method"],
                        "path": scope["path"],
                        "status": status,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                        "stages": stages,
                    }
                },
            )
            _stages.reset(stages_token)
            _request_id.reset(id_token)

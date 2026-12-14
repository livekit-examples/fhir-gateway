"""Process logging: one redacting handler, LOG_LEVEL for the gateway and aiofhir.

Uvicorn installs handlers only on its own loggers, so with an empty root logger
the gateway adds its own handler there; without it, INFO and DEBUG lines from
the gateway and aiofhir would be dropped. If the root logger already has
handlers (Vercel's runtime installs one that sends each record to the platform
with its level and request), the gateway reuses them instead, so lines aren't
printed twice. Those handlers may format tracebacks from exc_info themselves,
skipping the redacted exc_text, so for them the redacted traceback is folded
into the message. LOG_LEVEL sets the `fhir_gateway` and
`aiofhir` loggers. Other libraries stay at INFO (at most), so DEBUG doesn't
flood the output. httpx and httpcore stay at WARNING: at DEBUG they log the
Authorization header. aiofhir's RedactingFilter is on every handler as a
backstop; the gateway still never logs tokens, grants, or patient ids itself.
"""

from __future__ import annotations

import logging
import os

from aiofhir.log import IsoFormatter, RedactingFilter

_HANDLER_NAME = "fhir-gateway"


class _FoldTraceback(logging.Filter):
    """Moves the (already redacted) traceback into the message and drops exc_info."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_text:
            record.msg = f"{record.getMessage()}\n{record.exc_text}"
            record.args = None
            record.exc_info = None
            record.exc_text = None
        return True


def configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), None)
    if not isinstance(level, int):
        raise ValueError(f"LOG_LEVEL must be a logging level, not {level_name!r}")
    root = logging.getLogger()
    if not root.handlers:
        created = logging.StreamHandler()
        created.set_name(_HANDLER_NAME)
        created.setFormatter(IsoFormatter(utc=os.environ.get("LOG_UTC") == "1"))
        root.addHandler(created)
    root.setLevel(max(level, logging.INFO))
    for name in ("fhir_gateway", "aiofhir"):
        logging.getLogger(name).setLevel(level)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # FastMCP installs its own console handler and stops propagation. Send its records
    # through this handler instead, so they get the same format and redaction.
    fastmcp = logging.getLogger("fastmcp")
    fastmcp.handlers.clear()
    fastmcp.propagate = True
    fastmcp.setLevel(max(level, logging.INFO))
    # The gateway logs these itself: rejected requests (request log) and MCP requests.
    for name in ("fastmcp.server.auth.middleware", "mcp.server.streamable_http"):
        logging.getLogger(name).setLevel(logging.WARNING)
    handlers = list(root.handlers)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        handlers.extend(logging.getLogger(name).handlers)
    for handler in handlers:
        if not any(isinstance(existing, RedactingFilter) for existing in handler.filters):
            handler.addFilter(RedactingFilter())
    for handler in root.handlers:
        if handler.get_name() != _HANDLER_NAME and not any(
            isinstance(existing, _FoldTraceback) for existing in handler.filters
        ):
            handler.addFilter(_FoldTraceback())

"""Small structured E350 diagnostic events for stderr / systemd-journald."""

import json
import logging
import re
import secrets
from contextlib import contextmanager
from contextvars import ContextVar

# The application and Uvicorn normally log WARNING and above. Do not change
# either root logger or access logging, especially for the administrator API.
LOG = logging.getLogger("mddriver.e350.events")
LOG.setLevel(logging.INFO)
LOG.propagate = False
if not LOG.handlers:
    LOG.addHandler(logging.StreamHandler())

trace: ContextVar[str | None] = ContextVar("e350_trace", default=None)


@contextmanager
def operation(identifier=None):
    if not identifier or not re.fullmatch("[0-9a-f]{16}", identifier):
        identifier = secrets.token_hex(8)
    token = trace.set(identifier)
    try:
        yield identifier
    finally:
        trace.reset(token)


def emit(event, **fields):
    """Callers supply selected fields only. Never log headers, payloads or exception reprs."""
    try:
        data = {"event": event, "trace": trace.get(), **fields}
        LOG.info("E350 %s", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    except Exception:
        # Diagnostics must never prevent a stop or mask a control error.
        pass

"""JSON logs built from an allow-list of fields, so member data can't slip in.

Exceptions are logged by type and code location only: database error messages
often quote the row that failed.
"""

import json
import logging
import sys
import traceback
from datetime import UTC, datetime

ALLOWED = {
    "request_id", "method", "route", "status", "ms", "tenant", "role",
    "job_id", "kind", "attempt", "outcome", "error_type", "error_at",
    "rows", "accepted", "unchanged", "rejected", "golden_changed", "retry_in_s",
}

_logger = logging.getLogger("magnolia")


def setup() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    _logger.handlers = [handler]
    _logger.setLevel(logging.INFO)
    _logger.propagate = False
    # These libraries can put connection details or URLs in their messages.
    for name in ("psycopg", "psycopg.pool", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


def event(name: str, *, level: int = logging.INFO, **fields) -> None:
    unknown = set(fields) - ALLOWED
    if unknown:
        raise ValueError(f"log fields not on the allow-list: {sorted(unknown)}")
    line = {"ts": datetime.now(UTC).isoformat(), "level": logging.getLevelName(level).lower(), "event": name}
    _logger.log(level, json.dumps(line | fields, default=str))


def failure(name: str, exc: BaseException, **fields) -> None:
    frames = traceback.extract_tb(exc.__traceback__)
    where = f"{frames[-1].filename.rsplit('/', 1)[-1]}:{frames[-1].lineno}" if frames else None
    event(name, level=logging.ERROR, error_type=type(exc).__name__, error_at=where, **fields)

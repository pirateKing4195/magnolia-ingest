import os
from datetime import UTC, date, datetime

PAGE_SIZE_LIMIT = 1000
MAX_BODY_BYTES = 2_000_000
MAX_ATTEMPTS = 5
LEASE_SECONDS = 120
HALT_REJECT_RATIO = 0.20
CONTACT_COOLDOWN_DAYS = 7


def database_url() -> str:
    return os.environ.get("DATABASE_URL", "").strip()


def as_of() -> date:
    """The day priorities are worked out for. Falls back to today in UTC."""
    value = os.environ.get("AS_OF_DATE")
    return date.fromisoformat(value) if value else datetime.now(UTC).date()

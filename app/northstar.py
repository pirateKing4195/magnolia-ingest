"""Pull client for the Northstar member API.

Errors carry a status or an exception type only, never a response body, because
bodies hold member data. The caller saves the last page it stored and passes
the next one as `start_page` to resume.
"""

import random
import re
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

MIN_INTERVAL_S = 1 / 3  # the vendor allows 3 requests a second
MAX_ATTEMPTS = 5
MAX_RETRY_AFTER_S = 300


class NorthstarError(Exception):
    pass


def fetch_pages(
    client: httpx.Client,
    start_page: int = 1,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[dict]:
    """Yield each page in order. The client's base URL is the host, without /v1."""
    if start_page < 1:
        raise ValueError("start_page must be 1 or more")
    last_request: float | None = None

    def get(page: int) -> httpx.Response:
        nonlocal last_request
        if last_request is not None:
            wait = last_request + MIN_INTERVAL_S - clock()
            if wait > 0:
                sleep(wait)
        last_request = clock()
        return client.get("/v1/members", params={"page": page})

    page: int | None = start_page
    while page is not None:
        body = _parse(_get_with_retry(get, page, sleep), page)
        yield body
        page = _following_page(body, page)


def _get_with_retry(get: Callable[[int], httpx.Response], page: int, sleep: Callable[[float], None]) -> httpx.Response:
    for attempt in range(1, MAX_ATTEMPTS + 1):
        retry_after = 0.0
        try:
            response = get(page)
        except httpx.TransportError as exc:
            problem = type(exc).__name__
        else:
            if response.is_success:
                return response
            problem = f"HTTP {response.status_code}"
            if response.status_code != 429 and response.status_code < 500:
                raise NorthstarError(f"page {page}: {problem}")
            retry_after = _retry_after(response.headers.get("Retry-After"))
            if retry_after > MAX_RETRY_AFTER_S:
                raise NorthstarError(f"page {page}: {problem}, asked to wait longer than {MAX_RETRY_AFTER_S} s")
        if attempt < MAX_ATTEMPTS:
            backoff = 2 ** (attempt - 1) * random.uniform(0.5, 1)
            sleep(max(backoff, retry_after))
    raise NorthstarError(f"page {page}: {problem} after {MAX_ATTEMPTS} attempts")


def _retry_after(value: str | None) -> float:
    """Seconds to wait, from either form of the header. Unreadable values count as 0."""
    value = (value or "").strip()
    if re.fullmatch(r"[0-9]{1,9}", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _parse(response: httpx.Response, page: int) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = None
    # Raised outside the except block: a JSON error keeps the whole body on it.
    if not isinstance(body, dict):
        raise NorthstarError(f"page {page}: response is not a JSON object")
    return body


def _following_page(body: dict, page: int) -> int | None:
    """Only the number is taken from next_page, so it can't send the token to another host."""
    link, total = body.get("next_page"), body.get("total_pages")
    if link is None or (isinstance(total, int) and page >= total):
        return None
    match = re.fullmatch(r"(?:.*[?&]page=)?([0-9]{1,9})(?:&.*)?", str(link))
    # A repeat would loop and a jump would skip members, so neither is accepted.
    if not match or int(match[1]) != page + 1:
        raise NorthstarError(f"page {page}: next_page does not point to page {page + 1}")
    return page + 1

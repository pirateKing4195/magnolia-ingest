from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from app.northstar import MAX_ATTEMPTS, NorthstarError, fetch_pages


class FakeTime:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self):
        return self.now


class Vendor:
    """Serves `total` pages. `script` holds responses or errors to give out first."""

    def __init__(self, total=3, script=(), next_page=None):
        self.time = FakeTime()
        self.total, self.script, self.next_page = total, list(script), next_page
        self.pages, self.times = [], []

    def handle(self, request):
        assert request.url.path == "/v1/members"
        page = int(request.url.params["page"])
        self.pages.append(page)
        self.times.append(self.time.now)
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            if item is not None:
                return item
        link = f"/v1/members?page={page + 1}" if page < self.total else None
        body = {"page": page, "total_pages": self.total, "next_page": link, "data": [{"member_id": f"TEST-{page}"}]}
        return httpx.Response(200, json=body | (self.next_page or {}))

    def fetch(self, start_page=1):
        client = httpx.Client(base_url="https://vendor.test", transport=httpx.MockTransport(self.handle))
        for body in fetch_pages(client, start_page, sleep=self.time.sleep, clock=self.time.clock):
            yield body["page"]


def test_pages_come_in_order_and_requests_are_spaced():
    vendor = Vendor(total=4)
    assert list(vendor.fetch()) == [1, 2, 3, 4]
    gaps = [b - a for a, b in zip(vendor.times, vendor.times[1:], strict=False)]
    assert gaps == pytest.approx([1 / 3] * 3)


def test_no_wait_when_the_caller_was_already_slow():
    vendor = Vendor(total=2)
    pages = vendor.fetch()
    next(pages)
    vendor.time.now += 5
    next(pages)
    assert vendor.time.sleeps == []


def test_resumes_from_a_checkpoint():
    vendor = Vendor()
    assert list(vendor.fetch(start_page=2)) == [2, 3]
    assert vendor.pages == [2, 3]


def test_429_waits_for_retry_after_seconds():
    vendor = Vendor(total=1, script=[httpx.Response(429, headers={"Retry-After": "7"})])
    assert list(vendor.fetch()) == [1]
    assert vendor.time.sleeps == [7]


def test_429_waits_for_retry_after_date():
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
    vendor = Vendor(total=1, script=[httpx.Response(429, headers={"Retry-After": when})])
    assert list(vendor.fetch()) == [1]
    assert 50 < vendor.time.sleeps[0] <= 60


def test_unreadable_retry_after_falls_back_to_backoff():
    vendor = Vendor(total=1, script=[httpx.Response(429, headers={"Retry-After": "soon"})])
    assert list(vendor.fetch()) == [1]
    assert 0.5 <= vendor.time.sleeps[0] <= 1


def test_very_long_retry_after_gives_up_instead_of_retrying_early():
    vendor = Vendor(script=[httpx.Response(429, headers={"Retry-After": "86400"})])
    with pytest.raises(NorthstarError):
        list(vendor.fetch())
    assert vendor.pages == [1] and vendor.time.sleeps == []


def test_server_and_transport_errors_are_retried():
    vendor = Vendor(total=2, script=[None, httpx.Response(503), httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
    assert list(vendor.fetch()) == [1, 2]
    assert vendor.pages == [1, 2, 2, 2, 2]


@pytest.mark.parametrize("make", [lambda: httpx.Response(500, text="TEST-BODY"), lambda: httpx.ConnectError("x")])
def test_gives_up_after_the_last_attempt_with_growing_waits(make):
    vendor = Vendor(script=[make() for _ in range(MAX_ATTEMPTS)])
    with pytest.raises(NorthstarError) as error:
        list(vendor.fetch())
    assert vendor.pages == [1] * MAX_ATTEMPTS
    backoffs = [s for s in vendor.time.sleeps if s >= 0.5]
    assert len(backoffs) == MAX_ATTEMPTS - 1
    assert backoffs == sorted(backoffs)
    assert "TEST-BODY" not in str(error.value)


@pytest.mark.parametrize("status", [401, 404])
def test_other_client_errors_are_not_retried(status):
    vendor = Vendor(script=[httpx.Response(status, text="TEST-BODY")])
    with pytest.raises(NorthstarError, match=str(status)) as error:
        list(vendor.fetch())
    assert vendor.pages == [1]
    assert "TEST-BODY" not in str(error.value)


@pytest.mark.parametrize("link", ["/v1/members?page=1", 1, "/v1/members?page=3", "/v1/members", "?page=2x", True])
def test_next_page_must_move_on_by_one(link):
    vendor = Vendor(next_page={"next_page": link})
    pages = vendor.fetch()
    assert next(pages) == 1
    with pytest.raises(NorthstarError):
        next(pages)
    assert vendor.pages == [1]


def test_stops_at_total_pages_even_if_next_page_is_set():
    vendor = Vendor(total=2, next_page={"next_page": 2})
    assert list(vendor.fetch()) == [1, 2]


@pytest.mark.parametrize("text", ["TEST-BODY", "[]"])
def test_body_that_is_not_an_object_is_an_error_without_the_body(text):
    vendor = Vendor(script=[httpx.Response(200, text=text)])
    with pytest.raises(NorthstarError) as error:
        list(vendor.fetch())
    assert "TEST-BODY" not in str(error.value)
    assert error.value.__context__ is None

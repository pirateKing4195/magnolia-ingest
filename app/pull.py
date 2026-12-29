"""Pulls a full sweep from the vendor API into the queue: python -m app.pull <tenant> [start_page]

A page that was already ingested is recognised and skipped, so after a failure it
is safe to start again from any page.
"""

import json
import os
import sys

import httpx

from . import db, ingest, logs
from .northstar import fetch_pages


def main() -> None:
    tenant, start = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 1
    logs.setup()
    client = httpx.Client(
        base_url=os.environ["NORTHSTAR_BASE_URL"],  # the host, without /v1
        headers={"Authorization": f"Bearer {os.environ['NORTHSTAR_TOKEN']}"},
        timeout=30,
    )
    with client:
        for page in fetch_pages(client, start):
            payload = ingest.parse_file("members", json.dumps(page).encode())
            job = ingest.enqueue(tenant, "members", "northstar", payload, None)
            logs.event("page_queued", job_id=job["job_id"], tenant=tenant, outcome=job["status"])
    db.close()


if __name__ == "__main__":
    main()

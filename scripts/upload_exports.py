"""Upload export files and wait for each one to be ingested.

    ADMIN_API_KEY=... python scripts/upload_exports.py https://host members_page_1.json recent_claims.json

Prints file names, job status and counts only, never row contents.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

TIMEOUT_S = 90  # a sleeping host can take about a minute to wake
WAIT_S = 120
POLL_S = 2
FINISHED = {"succeeded", "halted", "dead"}


def kind_of(raw: bytes) -> str:
    payload = json.loads(raw)
    rows = payload["data"] if "data" in payload else payload["records"]
    is_claims = any(isinstance(row, dict) and "code" in row and "service_date" in row for row in rows)
    return "claims" if is_claims else "members"


def wait_for(client: httpx.Client, job_id: str) -> dict:
    deadline = time.monotonic() + WAIT_S
    job = {"status": "unknown"}
    while True:
        try:
            response = client.get(f"/v1/jobs/{job_id}")
            if response.is_success:
                job = response.json()
            elif response.status_code != 429 and response.status_code < 500:
                response.raise_for_status()
        except httpx.TransportError:
            pass  # try again until the deadline
        if job["status"] in FINISHED or time.monotonic() >= deadline:
            return job
        time.sleep(POLL_S)


def upload(client: httpx.Client, path: Path) -> bool:
    try:
        raw = path.read_bytes()
        kind = kind_of(raw)
        response = client.post(f"/v1/ingest/{kind}", content=raw, headers={"Content-Type": "application/json"})
        response.raise_for_status()
        accepted = response.json()
        job = wait_for(client, accepted["job_id"])
    except httpx.HTTPStatusError as exc:
        print(f"{path.name}: failed, HTTP {exc.response.status_code}")
        return False
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError) as exc:
        print(f"{path.name}: failed, {type(exc).__name__}")
        return False
    note = " (already uploaded)" if accepted.get("duplicate") else ""
    print(f"{path.name}: {kind} {job['status']}{note} {json.dumps(job.get('counts'))}", flush=True)
    return job["status"] == "succeeded"


def main() -> int:
    parser = argparse.ArgumentParser(description="Upload member and claims exports. Needs ADMIN_API_KEY to be set.")
    parser.add_argument("host", help="for example https://service.example.com")
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()

    key = os.environ.get("ADMIN_API_KEY", "").strip()
    if not key:
        parser.error("set the ADMIN_API_KEY environment variable")
    try:
        url = httpx.URL(args.host)
    except httpx.InvalidURL:
        parser.error("host is not a valid URL")
    if not url.host or (url.scheme != "https" and url.host not in {"localhost", "127.0.0.1"}):
        parser.error("host must be an https:// URL, so the key is never sent in the clear")

    with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=TIMEOUT_S) as client:
        results = [upload(client, path) for path in args.files]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())

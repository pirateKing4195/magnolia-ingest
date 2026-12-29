"""The background worker: claims queued jobs, applies them, retries failures.

Delivery is at least once. A crash leaves an expired lease, another worker picks
the job up, and applying it again changes nothing that already committed.
"""

import random
import threading

from . import config, db, ingest, logs

wake = threading.Event()  # set after an upload, so it doesn't wait for the next poll


def claim() -> dict | None:
    """Takes the oldest due job. SKIP LOCKED lets several workers run side by side."""
    with db.system_tx() as conn:
        return conn.execute(
            """UPDATE mdm.ingest_jobs SET status = 'running', attempts = attempts + 1,
                 lease_until = now() + make_interval(secs => %s)
               WHERE id = (
                 SELECT id FROM mdm.ingest_jobs
                 WHERE (status = 'queued' AND run_after <= now()) OR (status = 'running' AND lease_until < now())
                 ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
               RETURNING id, tenant_id, kind, source, payload, attempts""",
            (config.LEASE_SECONDS,),
        ).fetchone()


def backoff(attempt: int) -> float:
    return min(60, 2**attempt) * random.uniform(0.5, 1)


def _record_failure(job: dict, error_type: str) -> tuple[str, float]:
    """Queues another try, or gives up after the last one."""
    dead = job["attempts"] >= config.MAX_ATTEMPTS
    delay = 0 if dead else backoff(job["attempts"])
    with db.system_tx() as conn:
        conn.execute(
            """UPDATE mdm.ingest_jobs SET status = %s, error_type = %s, lease_until = NULL,
                 run_after = now() + make_interval(secs => %s), finished_at = CASE WHEN %s THEN now() END
               WHERE id = %s AND status = 'running' AND attempts = %s""",
            ("dead" if dead else "queued", error_type, delay, dead, job["id"], job["attempts"]),
        )
    return ("dead" if dead else "retrying"), delay


def run_one() -> bool:
    """Runs one job if any is due. Returns whether it found one."""
    job = claim()
    if job is None:
        return False
    about = {"job_id": job["id"], "tenant": job["tenant_id"], "kind": job["kind"], "attempt": job["attempts"]}
    if job["attempts"] > config.MAX_ATTEMPTS:  # it kept crashing the worker itself
        _record_failure(job, "LeaseExpired")
        logs.event("job_finished", outcome="dead", **about)
        return True
    try:
        status, counts = ingest.apply(job)
    except Exception as exc:
        outcome, delay = _record_failure(job, type(exc).__name__)
        logs.failure("job_failed", exc, outcome=outcome, retry_in_s=round(delay, 1), **about)
        return True
    logs.event("job_finished", outcome=status, **about, **counts)
    return True


def run_forever(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            if run_one():
                continue
        except Exception as exc:  # the database is away: keep the worker alive
            logs.failure("worker_error", exc)
        wake.wait(5)
        wake.clear()

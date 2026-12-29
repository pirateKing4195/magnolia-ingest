"""The /v1 endpoints. What a caller sees depends on the key's role."""

from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import config, db, ingest, priority, worker
from .auth import Caller, allow
from .validation import key

router = APIRouter()
Reader = Annotated[Caller, Depends(allow("admin", "care_manager", "agent"))]
Admin = Annotated[Caller, Depends(allow("admin"))]
Source = Annotated[str, Query(pattern=r"^[a-z][a-z0-9_]{1,30}$")]

GOLDEN = """
  SELECT g.*, array(SELECT l.source_member_id FROM mdm.member_links l
                    WHERE l.tenant_id = g.tenant_id AND l.golden_id = g.golden_id
                    ORDER BY l.source, l.source_member_id) AS member_ids
  FROM mdm.golden_members g WHERE g.tenant_id = %(tenant)s"""


def view(row: dict, role: str) -> dict:
    """Agents and admins get what routing needs. Only care managers get contact details."""
    shown = {
        "golden_id": row["golden_id"],
        "member_ids": row["member_ids"],
        "care_manager": row["care_manager"],
        "preferred_language": row["preferred_language"],
        "needs_spanish": row["preferred_language"] == "es",
        "risk_tier": row["risk_tier"],
        "open_gaps": row["open_gaps"],
        "gaps_to_check": priority.gap_checks(row, config.as_of()),
        "contactable": row["contactable"],
        "outreach_consent": row["outreach_consent"],
        "last_contact_at": row["last_contact_at"],
        "last_contact_outcome": row["last_contact_outcome"],
        "flags": row["flags"],
        "updated_at": row["updated_at"],
    }
    if role == "care_manager":
        shown |= {f: row[f] for f in ("first_name", "last_name", "sex", "birth_year", "phone", "deceased_date")}
    return shown


# --- Ingest ---------------------------------------------------------------


async def _ingest(kind: str, request: Request, caller: Caller, source: str, idempotency_key: str | None):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > config.MAX_BODY_BYTES:
            raise HTTPException(413, "file is larger than 2 MB; send smaller pages")
    try:
        payload = ingest.parse_file(kind, body)
        job = await run_in_threadpool(ingest.enqueue, caller.tenant, kind, source, payload, idempotency_key)
    except ingest.BadFile as exc:
        raise HTTPException(422, str(exc)) from None
    except ingest.KeyReused as exc:
        raise HTTPException(409, str(exc)) from None
    worker.wake.set()
    return job


IdempotencyKey = Annotated[str | None, Header(min_length=1, max_length=200)]


@router.post("/v1/ingest/members", status_code=202, tags=["ingest"])
async def ingest_members(
    request: Request, caller: Admin, source: Source = "northstar", idempotency_key: IdempotencyKey = None
):
    """Send one export page as the body. Returns at once; the worker applies it."""
    return await _ingest("members", request, caller, source, idempotency_key)


@router.post("/v1/ingest/claims", status_code=202, tags=["ingest"])
async def ingest_claims(
    request: Request, caller: Admin, source: Source = "northstar", idempotency_key: IdempotencyKey = None
):
    """Send the recent-claims file as the body."""
    return await _ingest("claims", request, caller, source, idempotency_key)


JOB = "id AS job_id, kind, source, status, attempts, counts, error_type, created_at, finished_at"


@router.get("/v1/jobs/{job_id}", tags=["ingest"])
def job_status(job_id: UUID, caller: Admin):
    with db.tenant_tx(caller.tenant) as conn:
        job = conn.execute(
            f"SELECT {JOB} FROM mdm.ingest_jobs WHERE tenant_id = %s AND id = %s", (caller.tenant, job_id)
        ).fetchone()
    if job is None:
        raise HTTPException(404, "job not found")
    return job


# --- Members --------------------------------------------------------------


def _find(conn, caller: Caller, member_id: str, source: str) -> dict:
    try:
        golden_id = UUID(member_id)
    except ValueError:
        link = conn.execute(
            "SELECT golden_id FROM mdm.member_links WHERE tenant_id = %s AND source = %s AND source_member_id = %s",
            (caller.tenant, source, member_id.replace("\x00", "")),
        ).fetchone()
        golden_id = link["golden_id"] if link else None
    row = conn.execute(GOLDEN + " AND g.golden_id = %(id)s", {"tenant": caller.tenant, "id": golden_id}).fetchone()
    if row is None:  # the same answer whether it doesn't exist or belongs to another tenant
        raise HTTPException(404, "member not found")
    return row


def _lookup(caller: Caller, member_id: str, source: str) -> dict:
    with db.tenant_tx(caller.tenant) as conn:
        row = _find(conn, caller, member_id, source)
        result = view(row, caller.role)
        if caller.role == "care_manager":
            result["recent_claims"] = conn.execute(
                """SELECT c.code, c.service_date, c.received_date, c.note FROM mdm.claims c
                   JOIN mdm.member_links l USING (tenant_id, source, source_member_id)
                   WHERE l.tenant_id = %s AND l.golden_id = %s ORDER BY c.service_date DESC, c.code""",
                (caller.tenant, row["golden_id"]),
            ).fetchall()
    return result


class LookupRequest(BaseModel):
    member_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    source: str = Field("northstar", pattern=r"^[a-z][a-z0-9_]{1,30}$")


@router.post("/v1/members/lookup", tags=["members"])
def lookup_member(body: LookupRequest, caller: Reader):
    """Same as the GET, but keeps the member ID out of the URL and so out of proxy logs."""
    return _lookup(caller, body.member_id, body.source)


@router.get("/v1/members/{member_id}", tags=["members"])
def get_member(member_id: str, caller: Reader, source: Source = "northstar"):
    """Look up by any source member ID, or by golden ID. Merged IDs return the same record."""
    return _lookup(caller, member_id, source)


@router.get("/v1/members", tags=["members"])
def search_members(
    caller: Reader,
    care_manager: str | None = None,
    gap: Literal["GSD", "COL-E", "BCS-E"] | None = None,
    language: str | None = None,
    consent: Literal["granted", "revoked", "unknown"] | None = None,
    contactable: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: UUID | None = None,
):
    """Filter members. Includes people who must not be contacted, marked contactable=false."""
    params = {"tenant": caller.tenant, "limit": limit + 1}
    where = ""
    for clause, name, value in (
        ("g.care_manager_key = %(manager)s", "manager", key(care_manager) if care_manager is not None else None),
        ("%(gap)s = ANY(g.open_gaps)", "gap", gap),
        ("g.preferred_language = %(language)s", "language",
         language.lower().replace("\x00", "") if language is not None else None),
        ("g.outreach_consent = %(consent)s", "consent", consent),
        ("g.contactable = %(contactable)s", "contactable", contactable),
        ("g.golden_id > %(cursor)s", "cursor", cursor),
    ):
        if value is not None:
            where += f" AND {clause}"
            params[name] = value
    with db.tenant_tx(caller.tenant) as conn:
        rows = conn.execute(GOLDEN + where + " ORDER BY g.golden_id LIMIT %(limit)s", params).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "members": [view(r, caller.role) for r in rows],
        "next_cursor": rows[-1]["golden_id"] if more else None,
    }


@router.get("/v1/care-managers", tags=["members"])
def care_managers(caller: Reader):
    with db.tenant_tx(caller.tenant) as conn:
        rows = conn.execute(
            """SELECT min(care_manager) AS care_manager, count(*) AS members,
                 count(*) FILTER (WHERE contactable AND cardinality(open_gaps) > 0) AS to_contact
               FROM mdm.golden_members WHERE tenant_id = %s AND care_manager_key IS NOT NULL
               GROUP BY care_manager_key ORDER BY 1""",
            (caller.tenant,),
        ).fetchall()
    return {"care_managers": rows}


@router.get("/v1/priorities", tags=["members"])
def priorities(caller: Reader, care_manager: str, limit: Annotated[int, Query(ge=1, le=500)] = 50):
    """One care manager's members to contact, best next call first, with the reasons."""
    params = {"tenant": caller.tenant, "manager": key(care_manager)}
    with db.tenant_tx(caller.tenant) as conn:
        rows = conn.execute(
            GOLDEN + " AND g.care_manager_key = %(manager)s AND g.contactable AND cardinality(g.open_gaps) > 0",
            params,
        ).fetchall()
    ranked = priority.rank(rows, config.as_of())
    return {
        "care_manager": rows[0]["care_manager"] if rows else care_manager,
        "as_of": config.as_of(),
        "total": len(ranked),
        "members": [
            {"rank": r["rank"], "reasons": r["reasons"]} | view(r["row"], caller.role) for r in ranked[:limit]
        ],
    }


# --- Admin ----------------------------------------------------------------


@router.get("/v1/members/{member_id}/audit", tags=["admin"])
def member_audit(member_id: str, caller: Admin, source: Source = "northstar"):
    """Which source records formed this golden record, and which one supplied each field."""
    with db.tenant_tx(caller.tenant) as conn:
        golden_id = _find(conn, caller, member_id, source)["golden_id"]
        history = conn.execute(
            """SELECT a.action, a.rule, a.job_id, a.created_at, a.field_sources, a.source_record_ids,
                 (SELECT jsonb_agg(jsonb_build_object('record_id', s.id, 'source', s.source,
                    'member_id', s.source_member_id, 'event_time', s.event_time, 'snapshot_date', s.snapshot_date)
                    ORDER BY s.id)
                  FROM mdm.source_records s
                  WHERE s.tenant_id = a.tenant_id AND s.id = ANY(a.source_record_ids)) AS source_records
               FROM mdm.merge_audit a WHERE a.tenant_id = %s AND a.golden_id = %s ORDER BY a.id DESC LIMIT 50""",
            (caller.tenant, golden_id),
        ).fetchall()
    return {"golden_id": golden_id, "history": history}


TOTALS = """SELECT
  (SELECT count(*) FROM mdm.golden_members WHERE tenant_id = %(t)s) AS golden_records,
  (SELECT count(*) FROM mdm.member_links WHERE tenant_id = %(t)s) AS source_ids,
  (SELECT count(*) FROM mdm.golden_members WHERE tenant_id = %(t)s AND contactable) AS contactable,
  (SELECT count(*) FROM mdm.golden_members WHERE tenant_id = %(t)s AND NOT contactable) AS blocked,
  (SELECT count(*) FROM (SELECT 1 FROM mdm.member_links WHERE tenant_id = %(t)s
     GROUP BY golden_id HAVING count(*) > 1) AS m) AS merged_people,
  (SELECT count(*) FROM mdm.claims WHERE tenant_id = %(t)s) AS claims,
  (SELECT count(*) FROM mdm.rejected_records WHERE tenant_id = %(t)s) AS rejected,
  (SELECT count(*) FROM mdm.review_items WHERE tenant_id = %(t)s) AS review_items"""


# How far the v2 cutover has got: IDs seen only in v1 files, in both, or only in v2 files.
CUTOVER = """SELECT count(*) FILTER (WHERE v1 AND NOT v2) AS v1_only, count(*) FILTER (WHERE v1 AND v2) AS both,
    count(*) FILTER (WHERE v2 AND NOT v1) AS v2_only
  FROM (SELECT bool_or(attributes ? 'source_updated_at') AS v2, bool_or(NOT attributes ? 'source_updated_at') AS v1
        FROM mdm.source_records WHERE tenant_id = %(t)s GROUP BY source, source_member_id) AS m"""


@router.get("/v1/admin/status", tags=["admin"])
def admin_status(caller: Admin):
    params = {"t": caller.tenant}
    with db.tenant_tx(caller.tenant) as conn:
        return {
            "tenant": caller.tenant,
            "as_of": config.as_of(),
            "totals": conn.execute(TOTALS, params).fetchone(),
            "v2_cutover": conn.execute(CUTOVER, params).fetchone() | {
                "accepting_v2": config.accept_v2(),
                "last_reprocess": conn.execute(
                    "SELECT rules, golden_changed, rebuilt_at FROM mdm.rule_state WHERE tenant_id = %(t)s", params
                ).fetchone(),
            },
            "jobs": conn.execute(
                f"SELECT {JOB} FROM mdm.ingest_jobs WHERE tenant_id = %(t)s ORDER BY created_at DESC LIMIT 50", params
            ).fetchall(),
            "rejected": conn.execute(
                "SELECT id, kind, first_job_id AS job_id, row_number, reasons, created_at"
                " FROM mdm.rejected_records WHERE tenant_id = %(t)s ORDER BY id DESC LIMIT 50", params
            ).fetchall(),
            "review": conn.execute(
                "SELECT kind, subject, created_at FROM mdm.review_items"
                " WHERE tenant_id = %(t)s ORDER BY id DESC LIMIT 50", params
            ).fetchall(),
        }


@router.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
def metrics(caller: Admin):
    """Prometheus text format, for the key's own tenant."""
    with db.tenant_tx(caller.tenant) as conn:
        totals = conn.execute(TOTALS, {"t": caller.tenant}).fetchone()
        jobs = conn.execute(
            "SELECT status, count(*) AS n FROM mdm.ingest_jobs WHERE tenant_id = %s GROUP BY status", (caller.tenant,)
        ).fetchall()
        oldest = conn.execute(
            "SELECT coalesce(extract(epoch FROM now() - min(created_at)), 0)::float AS s FROM mdm.ingest_jobs"
            " WHERE tenant_id = %s AND status IN ('queued', 'running')", (caller.tenant,)
        ).fetchone()["s"]
    tenant = f'tenant="{caller.tenant}"'
    lines = []
    for name, value in totals.items():
        lines += [f"# TYPE magnolia_{name} gauge", f"magnolia_{name}{{{tenant}}} {value}"]
    found = {r["status"]: r["n"] for r in jobs}
    lines.append("# TYPE magnolia_jobs gauge")
    for status in ("queued", "running", "succeeded", "halted", "dead"):
        lines.append(f'magnolia_jobs{{{tenant},status="{status}"}} {found.get(status, 0)}')
    lines += ["# TYPE magnolia_oldest_unfinished_job_seconds gauge",
              f"magnolia_oldest_unfinished_job_seconds{{{tenant}}} {oldest:.1f}"]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


@router.get("/admin", include_in_schema=False)
def admin_page():
    # The page itself holds no data. It asks for an admin key and calls the API.
    return HTMLResponse((Path(__file__).parent / "admin.html").read_text(), headers={"X-Frame-Options": "DENY"})

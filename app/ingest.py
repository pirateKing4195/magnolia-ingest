"""Queueing an export file, and applying it.

Applying a file is one transaction: rows, golden records, audit and job status
commit together or not at all. That is what makes a retry safe.
"""

import json
import uuid
from datetime import UTC, date, datetime

from psycopg.types.json import Jsonb

from . import config, db, logs, merge, validation


class BadFile(ValueError):
    """The file as a whole can't be used. The message is safe to show."""


class KeyReused(ValueError):
    pass


def parse_file(kind: str, body: bytes) -> dict:
    def no_constants(_):
        raise ValueError

    try:
        payload = json.loads(body, parse_constant=no_constants)
        # Postgres can't store NUL characters or half of a surrogate pair.
        if "\\u0000" in json.dumps(payload, allow_nan=False) or not json.dumps(payload, ensure_ascii=False).encode():
            raise ValueError
    except (ValueError, RecursionError):
        raise BadFile("body is not usable JSON") from None
    rows = file_rows(payload) if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise BadFile("expected an object with a non-empty 'data' or 'records' list")
    if len(rows) > config.PAGE_SIZE_LIMIT:
        raise BadFile(f"more than {config.PAGE_SIZE_LIMIT} rows; send smaller pages")
    v2 = str(payload.get("schema_version", "1")).split(".")[0] == "2" or any(map(validation.is_v2, rows))
    if kind == "members" and v2 and not config.accept_v2():
        raise BadFile("export v2 is switched off (ACCEPT_V2)")
    # Only v2 rows carry their own date, so a file with any v1 row still needs one.
    objects = [r for r in rows if isinstance(r, dict)]
    dated = bool(objects) and all(map(validation.is_v2, objects))
    if kind == "members" and (not dated or payload.get("snapshot_date") is not None):
        try:
            snapshot = date.fromisoformat(payload["snapshot_date"])
        except (KeyError, TypeError, ValueError):
            raise BadFile("snapshot_date is missing or not a date") from None
        if (snapshot - datetime.now(UTC).date()).days > 1:
            raise BadFile("snapshot_date is in the future")
        payload["snapshot_date"] = snapshot.isoformat()
    return payload


def file_rows(payload: dict):
    """v1 pages list their rows under 'data'; the v2 overlap file uses 'records'."""
    return payload["data"] if "data" in payload else payload.get("records")


def enqueue(tenant: str, kind: str, source: str, payload: dict, idempotency_key: str | None) -> dict:
    """Stores the file and queues a job. The same file twice returns the first job."""
    digest = merge.content_hash([kind, source, payload])
    idem = f"key:{idempotency_key}" if idempotency_key else f"sha256:{digest}"
    with db.tenant_tx(tenant) as conn:
        job = conn.execute(
            """INSERT INTO mdm.ingest_jobs (tenant_id, kind, source, idempotency_key, payload_sha256, payload)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, idempotency_key) DO NOTHING RETURNING id, status""",
            (tenant, kind, source, idem, digest, Jsonb(payload)),
        ).fetchone()
        if job:
            return {"job_id": job["id"], "status": job["status"], "duplicate": False}
        job = conn.execute(
            "SELECT id, status, payload_sha256 FROM mdm.ingest_jobs"
            " WHERE tenant_id = %s AND idempotency_key = %s FOR UPDATE",
            (tenant, idem),
        ).fetchone()
        if job["payload_sha256"] != digest:
            raise KeyReused("this Idempotency-Key was already used for a different file")
        if job["status"] in ("dead", "halted"):  # sending it again is how you ask for another try
            conn.execute(
                "UPDATE mdm.ingest_jobs SET status = 'queued', attempts = 0, run_after = now(),"
                " error_type = NULL, finished_at = NULL, counts = '{}' WHERE id = %s",
                (job["id"],),
            )
            return {"job_id": job["id"], "status": "queued", "duplicate": False}
        return {"job_id": job["id"], "status": job["status"], "duplicate": True}


def apply(job: dict) -> tuple[str, dict]:
    """Applies one claimed job. Returns (status, counts)."""
    tenant = job["tenant_id"]
    with db.tenant_tx(tenant) as conn:
        # One merge at a time per tenant, so two pages can't rebuild the same person at once.
        conn.execute("SELECT pg_advisory_xact_lock(727002, hashtext(%s))", (tenant,))
        still_ours = conn.execute(
            "SELECT 1 FROM mdm.ingest_jobs WHERE id = %s AND status = 'running' AND attempts = %s FOR UPDATE",
            (job["id"], job["attempts"]),
        ).fetchone()
        if not still_ours:
            return "superseded", {}

        now = datetime.now(UTC)
        rows = file_rows(job["payload"])
        check = validation.member if job["kind"] == "members" else validation.claim
        good, bad, to_hold = [], [], {}
        for number, row in enumerate(rows, start=1):
            attributes, problems = check(row, now)
            if problems:
                bad.append({"row_number": number, "payload": row, "reasons": problems,
                            "payload_sha256": merge.content_hash(row)})
                if job["kind"] == "members" and (hold := validation.hold_reason(row)):
                    to_hold[hold[0]] = min(hold[1], to_hold.get(hold[0], hold[1]))
            else:
                good.append(attributes)
        _store_rejects(conn, job, bad)
        halted = len(bad) > config.HALT_REJECT_RATIO * len(rows)
        if halted and job["kind"] == "members":  # the good rows won't be stored, but their opt-outs must count
            for a in good:
                if a["outreach_consent"] == "revoked" or a["deceased_date"]:
                    to_hold[a["member_id"]] = "opt_out_in_halted_file"
        held = _store_holds(conn, job, to_hold)

        counts = {"rows": len(rows), "accepted": 0, "unchanged": 0, "rejected": len(bad), "golden_changed": 0}
        status = "succeeded"
        if halted:
            status = "halted"  # the export itself is probably broken, so apply nothing but the opt-outs
            counts["golden_changed"] = _rebuild(conn, job, held)
        elif job["kind"] == "members":
            touched, counts["accepted"] = _store_versions(conn, job, good)
            counts["golden_changed"] = _rebuild(conn, job, [*touched, *held])
        else:
            counts["accepted"] = _store_claims(conn, job, good)
        if status == "succeeded":
            counts["unchanged"] = len(good) - counts["accepted"]
        conn.execute(
            "UPDATE mdm.ingest_jobs SET status = %s, counts = %s, finished_at = now(),"
            " lease_until = NULL, error_type = NULL WHERE id = %s",
            (status, Jsonb(counts), job["id"]),
        )
    return status, counts


def _json(rows: list[dict]) -> Jsonb:
    return Jsonb(rows, dumps=lambda value: json.dumps(value, default=str))


def _store_rejects(conn, job, bad: list[dict]) -> None:
    conn.execute(
        """INSERT INTO mdm.rejected_records
             (tenant_id, kind, source, payload_sha256, payload, reasons, first_job_id, row_number)
           SELECT %s, %s, %s, r.payload_sha256, coalesce(r.payload, 'null'), r.reasons, %s, r.row_number
           FROM jsonb_to_recordset(%s) AS r(payload_sha256 text, payload jsonb, reasons text[], row_number int)
           ON CONFLICT DO NOTHING""",
        (job["tenant_id"], job["kind"], job["source"], job["id"], _json(bad)),
    )


def _store_holds(conn, job, holds: dict[str, str]) -> list[str]:
    return [r["source_member_id"] for r in conn.execute(
        """INSERT INTO mdm.holds AS old (tenant_id, source, source_member_id, reason, first_job_id)
           SELECT %s, %s, h.key, h.value, %s FROM jsonb_each_text(%s) AS h
           ON CONFLICT (tenant_id, source, source_member_id)
             DO UPDATE SET reason = excluded.reason WHERE excluded.reason < old.reason
           RETURNING source_member_id""",
        (job["tenant_id"], job["source"], job["id"], Jsonb(holds)),
    )]


def _store_claims(conn, job, claims: list[dict]) -> int:
    """The same service sent twice is one claim. The latest received copy wins, in any file order."""
    unique = {}
    for c in sorted(claims, key=lambda c: (c["received_date"], c["note"] or "")):
        unique[c["member_id"], c["code"], c["service_date"]] = c
    return conn.execute(
        """INSERT INTO mdm.claims AS old
             (tenant_id, source, source_member_id, code, service_date, received_date, note, first_job_id)
           SELECT %s, %s, c.member_id, c.code, c.service_date, c.received_date, c.note, %s
           FROM jsonb_to_recordset(%s)
             AS c(member_id text, code text, service_date date, received_date date, note text)
           ON CONFLICT (tenant_id, source, source_member_id, code, service_date)
             DO UPDATE SET received_date = excluded.received_date, note = excluded.note
             WHERE (excluded.received_date, coalesce(excluded.note, '') COLLATE "C")
                 > (old.received_date, coalesce(old.note, '') COLLATE "C")""",
        (job["tenant_id"], job["source"], job["id"], _json(list(unique.values()))),
    ).rowcount


def _store_versions(conn, job, members: list[dict]) -> tuple[list[str], int]:
    """Adds unseen versions. Returns (member IDs to rebuild, number of new versions)."""
    unique = {}
    for attributes in members:
        digest = merge.content_hash(attributes)
        unique[attributes["member_id"], digest] = {
            "member_id": attributes["member_id"],
            "content_hash": digest,
            "event_time": attributes.get("source_updated_at") or attributes["last_contact_at"],
            # v2 files may have no export date. Any stand-in must come from the row, not from arrival.
            "snapshot_date": job["payload"].get("snapshot_date") or attributes["source_updated_at"][:10],
            "block_key": merge.block_key(attributes),
            "attributes": attributes,
        }
    changed = conn.execute(
        """INSERT INTO mdm.source_records AS s
             (tenant_id, source, source_member_id, content_hash, event_time, snapshot_date,
              block_key, attributes, first_job_id)
           SELECT %s, %s, r.member_id, r.content_hash, r.event_time, r.snapshot_date, r.block_key, r.attributes, %s
           FROM jsonb_to_recordset(%s)
             AS r(member_id text, content_hash text, event_time timestamptz, snapshot_date date,
                  block_key text, attributes jsonb)
           ON CONFLICT (tenant_id, source, source_member_id, content_hash)
             DO UPDATE SET snapshot_date = excluded.snapshot_date
             WHERE s.snapshot_date < excluded.snapshot_date
           RETURNING source_member_id, (xmax = 0) AS is_new""",
        (job["tenant_id"], job["source"], job["id"], _json(list(unique.values()))),
    ).fetchall()
    return sorted({r["source_member_id"] for r in changed}), sum(r["is_new"] for r in changed)


def _load(conn, tenant: str, blocks: set[str]) -> dict[tuple, list[merge.Version]]:
    """Every version of every member who has ever had a version in one of these blocks."""
    found = conn.execute(
        """SELECT r.id, r.source, r.source_member_id, r.content_hash, r.snapshot_date, r.attributes
           FROM mdm.source_records r
           WHERE r.tenant_id = %s AND (r.source, r.source_member_id) IN (
             SELECT b.source, b.source_member_id FROM mdm.source_records b
             WHERE b.tenant_id = %s AND b.block_key = ANY(%s))""",
        (tenant, tenant, sorted(blocks)),
    )
    by_member: dict[tuple, list[merge.Version]] = {}
    for r in found:
        version = merge.Version(r["id"], r["source"], r["source_member_id"], r["content_hash"],
                                r["snapshot_date"], r["attributes"])
        by_member.setdefault(version.member, []).append(version)
    return by_member


def _usable(by_member: dict[tuple, list[merge.Version]]) -> dict[tuple, list[merge.Version]]:
    """The versions the merge may use: all of them, or v1 only while v2 is switched off."""
    if config.accept_v2():
        return by_member
    v1 = {m: [v for v in vs if not v.is_v2] for m, vs in by_member.items()}
    return {m: vs for m, vs in v1.items() if vs}


def _current_block(versions: list[merge.Version]) -> str:
    return merge.block_key(merge.newest(versions).attributes)


def _rebuild(conn, job, touched: list[str]) -> int:
    """Rebuilds every golden record that the touched members could affect."""
    if not touched:
        return 0
    tenant = job["tenant_id"]
    near = {r["block_key"] for r in conn.execute(
        "SELECT DISTINCT block_key FROM mdm.source_records"
        " WHERE tenant_id = %s AND source = %s AND source_member_id = ANY(%s)",
        (tenant, job["source"], touched),
    )}
    # Members seen in those blocks may since have moved to another one, which then needs rebuilding too.
    blocks = near | {_current_block(vs) for vs in _usable(_load(conn, tenant, near)).values()}
    # Rule 4 compares old versions as well, so load everyone who ever shared a block with these members.
    ever = {merge.block_key(v.attributes) for vs in _load(conn, tenant, blocks).values() for v in vs}
    loaded = _load(conn, tenant, blocks | ever)
    by_member = _usable(loaded)
    holds = {(r["source"], r["source_member_id"]): r["reason"] for r in conn.execute(
        """SELECT h.source, h.source_member_id, h.reason FROM mdm.holds h
           JOIN unnest(%s::text[], %s::text[]) AS m(source, id) ON h.source = m.source AND h.source_member_id = m.id
           WHERE h.tenant_id = %s""",
        ([m[0] for m in loaded], [m[1] for m in loaded], tenant),
    )}
    if not config.accept_v2():  # rolled back, but an opt-out learned from v2 is still an opt-out
        holds |= {m: "opt_out_in_v2" for m, vs in loaded.items()
                  if m in by_member and m not in holds and any(v.is_v2 and v.blocks_contact for v in vs)}
    golden, review = merge.resolve(
        [v for vs in by_member.values() for v in vs], blocks, holds, [v for vs in loaded.values() for v in vs])
    by_member = {m: vs for m, vs in by_member.items() if _current_block(vs) in blocks}

    # After a rollback, members known only from v2 have nothing left to build from.
    gone = [m for m in loaded if m not in _usable({m: loaded[m]})]
    sources, ids = [m[0] for m in [*by_member, *gone]], [m[1] for m in [*by_member, *gone]]
    before = {r["golden_id"]: r["state_hash"] for r in conn.execute(
        """SELECT DISTINCT g.golden_id, g.state_hash FROM mdm.golden_members g
           JOIN mdm.member_links l USING (tenant_id, golden_id)
           JOIN unnest(%s::text[], %s::text[]) AS m(source, id) ON l.source = m.source AND l.source_member_id = m.id
           WHERE g.tenant_id = %s""",
        (sources, ids, tenant),
    )}
    changed = [g for g in golden if before.get(g.golden_id) != g.state_hash]
    retired = sorted(set(before) - {g.golden_id for g in golden})
    _write_golden(conn, job, changed, retired)
    conn.execute(
        """DELETE FROM mdm.member_links l USING unnest(%s::text[], %s::text[]) AS m(source, id)
           WHERE l.tenant_id = %s AND l.source = m.source AND l.source_member_id = m.id""",
        ([m[0] for m in gone], [m[1] for m in gone], tenant),
    )
    _write_review(conn, tenant, sorted(blocks), golden, review)
    return len(changed) + len(retired)


def _write_golden(conn, job, changed: list[merge.Golden], retired: list) -> None:
    tenant = job["tenant_id"]
    conn.execute("DELETE FROM mdm.golden_members WHERE tenant_id = %s AND golden_id = ANY(%s)", (tenant, retired))
    conn.execute(
        """INSERT INTO mdm.golden_members
           SELECT (jsonb_populate_record(NULL::mdm.golden_members, r)).* FROM jsonb_array_elements(%s) AS r
           ON CONFLICT (tenant_id, golden_id) DO UPDATE SET
             first_name = excluded.first_name, last_name = excluded.last_name, sex = excluded.sex,
             birth_year = excluded.birth_year, preferred_language = excluded.preferred_language,
             phone = excluded.phone, care_manager = excluded.care_manager,
             care_manager_key = excluded.care_manager_key, risk_tier = excluded.risk_tier,
             open_gaps = excluded.open_gaps, last_contact_at = excluded.last_contact_at,
             last_contact_outcome = excluded.last_contact_outcome,
             outreach_consent = excluded.outreach_consent, deceased_date = excluded.deceased_date,
             contactable = excluded.contactable, flags = excluded.flags,
             state_hash = excluded.state_hash, updated_at = excluded.updated_at""",
        (_json([
            g.fields | {
                "tenant_id": tenant, "golden_id": g.golden_id, "flags": g.flags, "contactable": g.contactable,
                "care_manager_key": validation.key(g.fields["care_manager"]) or None,
                "state_hash": g.state_hash, "updated_at": datetime.now(UTC),
            }
            for g in changed
        ]),),
    )
    conn.execute(
        """INSERT INTO mdm.member_links (tenant_id, source, source_member_id, golden_id, rule)
           SELECT %s, l.source, l.member_id, l.golden_id, l.rule
           FROM jsonb_to_recordset(%s) AS l(source text, member_id text, golden_id uuid, rule text)
           ON CONFLICT (tenant_id, source, source_member_id)
             DO UPDATE SET golden_id = excluded.golden_id, rule = excluded.rule""",
        (tenant, _json([
            {"source": s, "member_id": m, "golden_id": g.golden_id, "rule": g.rule}
            for g in changed for s, m in g.members
        ])),
    )
    audit = [
        {"golden_id": g.golden_id, "action": "built", "rule": g.rule,
         "record_ids": g.record_ids, "field_sources": g.field_sources}
        for g in changed
    ] + [
        {"golden_id": golden_id, "action": "retired", "rule": None, "record_ids": [], "field_sources": {}}
        for golden_id in retired
    ]
    conn.execute(
        """INSERT INTO mdm.merge_audit
             (tenant_id, golden_id, job_id, action, rule, source_record_ids, field_sources)
           SELECT %s, a.golden_id, %s, a.action, a.rule, a.record_ids, a.field_sources
           FROM jsonb_to_recordset(%s)
             AS a(golden_id uuid, action text, rule text, record_ids bigint[], field_sources jsonb)""",
        (tenant, job["id"], _json(audit)),
    )


def _write_review(conn, tenant: str, blocks: list[str], golden: list[merge.Golden], pairs: list[tuple]) -> None:
    block_of = {m: g.block_key for g in golden for m in g.members}
    items = [
        {"kind": "possible_duplicate", "subject": f"{a[1]} ({a[0]}) / {b[1]} ({b[0]})", "block_key": block_of[a]}
        for a, b in pairs
    ] + [
        {"kind": "conflicting_values", "block_key": g.block_key,
         "subject": f"{' + '.join(m[1] for m in g.members)}: {', '.join(g.conflicts)}"}
        for g in golden if g.conflicts
    ] + [
        {"kind": kind, "block_key": g.block_key, "subject": f"{' + '.join(m[1] for m in g.members)}: {why}"}
        for flag, kind, why in (
            ("identity_mismatch", "identity_mismatch", "name and birth year differ between records with this ID"),
            ("newer_grant_needs_approval", "consent_regrant", "granted after a revocation, still blocked"),
        )
        for g in golden if flag in g.flags
    ] + [
        {"kind": "held_from_outreach", "block_key": g.block_key,
         "subject": f"{' + '.join(m[1] for m in g.members)}: {flag.removeprefix('held:')}"}
        for g in golden for flag in g.flags if flag.startswith("held:")
    ]
    conn.execute(
        "DELETE FROM mdm.review_items WHERE tenant_id = %s AND block_key = ANY(%s) AND NOT (subject = ANY(%s))",
        (tenant, blocks, [i["subject"] for i in items]),
    )
    conn.execute(
        """INSERT INTO mdm.review_items (tenant_id, kind, subject, block_key)
           SELECT %s, i.kind, i.subject, i.block_key
           FROM jsonb_to_recordset(%s) AS i(kind text, subject text, block_key text)
           ON CONFLICT (tenant_id, kind, subject) DO UPDATE SET block_key = excluded.block_key""",
        (tenant, _json(items)),
    )


def reprocess_if_rules_changed() -> None:
    """Rebuilds every golden record once after the merge rules, or the v2 switch, change.

    Works from the stored versions, in chunks. A restart half-way simply starts again.
    """
    rules = f"{merge.RULES}/{'v1+v2' if config.accept_v2() else 'v1 only'}"
    with db.system_tx() as conn:
        tenants = [r["tenant_id"] for r in conn.execute(
            """SELECT DISTINCT tenant_id FROM mdm.source_records s WHERE NOT EXISTS (
                 SELECT 1 FROM mdm.rule_state r WHERE r.tenant_id = s.tenant_id AND r.rules = %s)""", (rules,))]
    for tenant in tenants:
        changed, source, after = 0, "", ""
        while True:
            with db.tenant_tx(tenant) as conn:
                conn.execute("SELECT pg_advisory_xact_lock(727002, hashtext(%s))", (tenant,))
                chunk = conn.execute(
                    """SELECT DISTINCT source, source_member_id AS id FROM mdm.source_records
                       WHERE tenant_id = %s AND (source, source_member_id) > (%s, %s) ORDER BY 1, 2 LIMIT 500""",
                    (tenant, source, after),
                ).fetchall()
                for name in sorted({r["source"] for r in chunk}):
                    job = {"id": uuid.UUID(int=0), "tenant_id": tenant, "source": name}
                    changed += _rebuild(conn, job, [r["id"] for r in chunk if r["source"] == name])
                if not chunk:
                    conn.execute(
                        """INSERT INTO mdm.rule_state (tenant_id, rules, golden_changed) VALUES (%s, %s, %s)
                           ON CONFLICT (tenant_id) DO UPDATE SET rules = excluded.rules,
                             golden_changed = excluded.golden_changed, rebuilt_at = now()""",
                        (tenant, rules, changed),
                    )
                    break
                source, after = chunk[-1]["source"], chunk[-1]["id"]
        logs.event("reprocessed", tenant=tenant, golden_changed=changed)

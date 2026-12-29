"""End to end: HTTP, queue, worker and a real Postgres."""

import json
import os
import random
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from app import config, db, ingest, merge, worker
from tests.conftest import TEST_DB, auth, member, page

V2_NAMES = {"member_ref": "member_id", "given_name": "first_name", "family_name": "last_name",
            "lang": "preferred_language", "phone_e164": "phone", "assigned_cm": "care_manager",
            "risk_level": "risk_tier", "gaps": "open_gaps", "deceased_on": "deceased_date"}
TABLES = ("source_records", "golden_members", "member_links", "merge_audit", "review_items", "claims",
          "rejected_records", "holds", "rule_state")


def get(client, path, key="main-care", **params):
    return client.get(path, headers=auth(key), params=params)


def counts():
    with db.system_tx() as conn:
        return {t: conn.execute(f"SELECT count(*) AS n FROM mdm.{t}").fetchone()["n"] for t in TABLES}


def golden_state():
    with db.system_tx() as conn:
        return conn.execute(
            """SELECT golden_id, first_name, birth_year, phone, care_manager, risk_tier, open_gaps, last_contact_at,
                 outreach_consent, deceased_date, contactable, flags,
                 array(SELECT source_member_id FROM mdm.member_links l WHERE l.golden_id = g.golden_id ORDER BY 1) ids
               FROM mdm.golden_members g ORDER BY golden_id""").fetchall()


# --- Idempotency and order -------------------------------------------------


def test_same_file_again_changes_nothing(client, send):
    file = page(member("T-1"), member("T-2", first_name="Bob"), member("T-3", last_name="Else"))
    assert send(file)["counts"] == {"rows": 3, "accepted": 3, "unchanged": 0, "rejected": 0, "golden_changed": 2}
    before = counts()
    assert send(file)["duplicate"] is True
    # A new key forces the file through the worker again. The data still can't double.
    again = send(file, **{"Idempotency-Key": "second-run"})
    assert again["duplicate"] is False
    assert again["counts"] == {"rows": 3, "accepted": 0, "unchanged": 3, "rejected": 0, "golden_changed": 0}
    assert counts() == before


def test_same_key_with_another_file_is_refused(client, send):
    send(page(member("T-1")), **{"Idempotency-Key": "k"})
    headers = auth("main-admin") | {"Idempotency-Key": "k"}
    r = client.post("/v1/ingest/members", json=page(member("T-2")), headers=headers)
    assert r.status_code == 409


@pytest.mark.parametrize("seed", range(int(os.environ.get("ORDER_SEEDS", 5))))
def test_any_file_order_gives_the_same_golden_records(client, send, seed):
    rng = random.Random(seed)
    rows = []
    for _ in range(60):
        contact = f"2026-{rng.randint(1, 11):02}-{rng.randint(1, 28):02}T{rng.randint(0, 23):02}:00:00-06:00"
        rows.append(member(
            f"T-{rng.randint(1, 12)}", first_name=rng.choice(["Robert", "Bob", "Samuel"]),
            birth_year=rng.choice([1960, 1961, 1962]), phone=rng.choice(["5005550100", "5005550101", None]),
            care_manager=rng.choice(["Able A.", "Baker B."]),
            outreach_consent=rng.choice(["granted"] * 12 + ["unknown"] * 4 + ["revoked"]),
            risk_tier=rng.choice([1, 2, 3, 4, 4, 4, 99]),  # 99 makes the row a reject
            last_contact_at=rng.choice([None, contact]),
        ))
    for r in rows[::3]:  # a third arrive as v2, in the same files' order
        r["source_updated_at"] = f"2026-12-{rng.randint(8, 18):02}T12:00:00Z"
        for new, old in V2_NAMES.items():
            r[new] = r.pop(old)
        r["last_contact"] = {"at": r.pop("last_contact_at"), "outcome": r.pop("last_contact_outcome")}
        r["consent"] = {"outreach": r.pop("outreach_consent").upper(),
                        "updated_at": rng.choice([None, r["source_updated_at"]])}
    pages = [page(*rows[i:i + 10], snapshot=f"2026-12-{10 + i // 10}") for i in range(0, 60, 10)]
    results = []
    for _ in range(4):
        with db.system_tx() as conn:
            conn.execute("TRUNCATE mdm.ingest_jobs, " + ", ".join(f"mdm.{t}" for t in TABLES))
        rng.shuffle(pages)
        for p in pages:
            assert send(p)["status"] in ("succeeded", "halted")
        with db.system_tx() as conn:
            review = conn.execute("SELECT kind, subject FROM mdm.review_items ORDER BY 1, 2").fetchall()
        results.append((golden_state(), review))
    assert all(r == results[0] for r in results)
    # Pages were applied one by one. Rebuilding everything at once must agree.
    with db.system_tx() as conn:
        versions = [merge.Version(r["id"], r["source"], r["source_member_id"], r["content_hash"],
                                  r["snapshot_date"], r["attributes"])
                    for r in conn.execute("SELECT * FROM mdm.source_records")]
        holds = {(r["source"], r["source_member_id"]): r["reason"] for r in conn.execute("SELECT * FROM mdm.holds")}
    full, _ = merge.resolve(versions, holds=holds)
    assert {(g.golden_id, g.contactable, *g.flags) for g in full} == {
        (g["golden_id"], g["contactable"], *g["flags"]) for g in results[-1][0]}


def test_an_old_page_does_not_undo_a_care_manager_change(client, send):
    old = page(member("T-1", care_manager="On Leave", last_contact_at="2026-12-01T10:00:00Z"))
    send(old)
    send(page(member("T-1", care_manager="Covering", last_contact_at="2026-12-10T10:00:00Z")))
    send(old, **{"Idempotency-Key": "late-replay"})
    assert get(client, "/v1/members/T-1").json()["care_manager"] == "Covering"


# --- Merging ---------------------------------------------------------------


def test_nickname_pair_is_one_person_and_a_late_revocation_blocks_both_ids(client, send):
    send(page(member("T-1"), member("T-2", first_name="Bob", outreach_consent="unknown")))
    one, two = get(client, "/v1/members/T-1").json(), get(client, "/v1/members/T-2").json()
    assert one == two
    assert one["member_ids"] == ["T-1", "T-2"]
    send(page(member("T-2", first_name="Bob", outreach_consent="revoked")))
    assert get(client, "/v1/members/T-1").json()["contactable"] is False
    send(page(member("T-2", first_name="Bob", last_contact_at="2026-12-18T10:00:00Z")))
    assert get(client, "/v1/members/T-1").json()["outreach_consent"] == "revoked"
    audit = get(client, "/v1/members/T-1/audit", "main-admin").json()["history"]
    assert audit[0]["rule"] == "nickname"
    assert {r["member_id"] for r in audit[0]["source_records"]} == {"T-1", "T-2"}


def test_a_correction_splits_a_merge_again(client, send):
    send(page(member("T-1"), member("T-2", first_name="Bob")))
    assert len(golden_state()) == 1
    send(page(member("T-2", first_name="Bob", birth_year=1985), snapshot="2026-12-20"))
    assert [g["ids"] for g in sorted(golden_state(), key=lambda g: g["ids"])] == [["T-1"], ["T-2"]]
    send(page(member("T-1", birth_year=1985), snapshot="2026-12-21"))
    assert [g["ids"] for g in golden_state()] == [["T-1", "T-2"]]
    assert counts()["golden_members"] == 1


def test_unclear_pair_goes_to_review_and_stays_separate(client, send):
    send(page(member("T-1"), member("T-2", first_name="Samuel")))
    status = get(client, "/v1/admin/status", "main-admin").json()
    assert status["totals"]["golden_records"] == 2
    assert [r["kind"] for r in status["review"]] == ["possible_duplicate"]


def test_a_block_outlives_a_split(client, send):
    blocked = "held:matched_a_blocked_person"
    send(page(member("T-1", outreach_consent="revoked"), member("T-2", first_name="Bob")))
    # A changed number separates them. T-2 may still be the person who opted out.
    send(page(member("T-2", first_name="Bob", phone="5005550199", last_contact_at="2026-12-10T10:00:00Z")))
    two = get(client, "/v1/members/T-2").json()
    assert (two["member_ids"], two["contactable"], two["flags"]) == (["T-2"], False, [blocked])
    # So does a corrected birth year, which also moves T-2 to another block.
    send(page(member("T-2", first_name="Bob", birth_year=1985, last_contact_at="2026-12-11T10:00:00Z")))
    send(page(member("T-3", first_name="Zed", birth_year=1985, phone="5005550177")))
    assert get(client, "/v1/members/T-2").json()["flags"] == [blocked]
    assert get(client, "/v1/priorities", care_manager="Able A.").json()["total"] == 1
    review = get(client, "/v1/admin/status", "main-admin").json()["review"]
    assert "held_from_outreach" in {r["kind"] for r in review}


def test_a_late_revocation_reaches_someone_already_split_off(client, send):
    send(page(member("T-1"), member("T-2", first_name="Bob")))
    send(page(member("T-2", first_name="Bob", birth_year=1985), snapshot="2026-12-20"))
    assert get(client, "/v1/members/T-2").json()["contactable"] is True
    send(page(member("T-1", outreach_consent="revoked"), snapshot="2026-12-21"))
    assert get(client, "/v1/members/T-2").json()["contactable"] is False


def test_a_shared_nickname_split_keeps_the_block(client, send):
    send(page(member("T-1", first_name="Edward"), member("T-2", first_name="Ted", outreach_consent="revoked")))
    send(page(member("T-3", first_name="Theodore")))
    assert get(client, "/v1/members", contactable=True).json()["members"] == []


# --- Bad data --------------------------------------------------------------


def test_bad_rows_are_kept_aside_once_and_the_rest_continue(client, send):
    file = page(*[member(f"T-{n}", last_name=f"Person{n}x") for n in range(9)], member("T-9", outreach_consent="??"))
    job = send(file)
    assert (job["status"], job["counts"]["accepted"], job["counts"]["rejected"]) == ("succeeded", 9, 1)
    send(file, **{"Idempotency-Key": "again"})
    status = get(client, "/v1/admin/status", "main-admin").json()
    assert status["totals"]["rejected"] == 1
    assert status["rejected"][0]["row_number"] == 10
    assert status["rejected"][0]["reasons"] == ["outreach_consent: unrecognised value"]


@pytest.mark.parametrize("extra_rows", [9, 0])  # an accepted page, and a halted one
def test_an_opt_out_in_a_rejected_row_still_blocks(client, send, extra_rows):
    send(page(member("T-1"), member("T-2", first_name="Bob")))
    rows = [member(f"X-{n}", last_name=f"Person{n}x") for n in range(extra_rows)]
    send(page(member("T-2", phone="123", outreach_consent="Revoked"), *rows, snapshot="2026-12-15"))
    one = get(client, "/v1/members/T-1").json()
    assert (one["contactable"], one["flags"]) == (False, ["held:opt_out_in_rejected_row"])


def test_mostly_bad_page_is_halted_and_applies_nothing(client, send):
    file = page(*[member(f"T-{n}") for n in range(3)], None)
    job = send(file)
    assert job["status"] == "halted"
    assert counts()["source_records"] == 0
    assert counts()["rejected_records"] == 1
    assert send(file)["duplicate"] is False  # sending it again retries it


@pytest.mark.parametrize("body", [
    b"", b"{", b"[]", b'{"data": []}', b'{"data": [1]}', b'{"snapshot_date": "2099-01-01", "data": [1]}',
    b'{"snapshot_date": "2026-12-14", "data": [NaN]}', b'{"snapshot_date": "2026-12-14", "data": [1e999]}',
    b'{"snapshot_date": "2026-12-14", "data": ["\\u0000"]}',
    b'{"snapshot_date": "2026-12-14", "data": ["\\ud800"]}', b"[" * 100_000, b"\xff\xfe",
])
def test_unusable_files_are_refused(client, body):
    r = client.post("/v1/ingest/members", content=body, headers=auth("main-admin"))
    assert r.status_code == 422


def test_oversized_file_is_refused(client):
    r = client.post("/v1/ingest/members", content=b" " * (config.MAX_BODY_BYTES + 1), headers=auth("main-admin"))
    assert r.status_code == 413


# --- Worker ----------------------------------------------------------------


def make_due():
    with db.system_tx() as conn:
        conn.execute("UPDATE mdm.ingest_jobs SET run_after = now(), lease_until = now() - interval '1 second'")


def test_failures_retry_roll_back_and_then_give_up(client, monkeypatch):
    job_id = client.post("/v1/ingest/members", json=page(member("T-1")), headers=auth("main-admin")).json()["job_id"]
    real = ingest._write_golden

    def broken(*args):
        real(*args)
        raise RuntimeError("Robert Testerson")

    monkeypatch.setattr(ingest, "_write_golden", broken)
    for attempt in range(1, config.MAX_ATTEMPTS + 1):
        make_due()
        assert worker.run_one()
        job = get(client, f"/v1/jobs/{job_id}", "main-admin").json()
        assert job["attempts"] == attempt
        assert counts()["source_records"] == 0
    assert (job["status"], job["error_type"]) == ("dead", "RuntimeError")
    assert not worker.run_one()

    monkeypatch.setattr(ingest, "_write_golden", real)
    client.post("/v1/ingest/members", json=page(member("T-1")), headers=auth("main-admin"))
    assert worker.run_one()
    assert get(client, f"/v1/jobs/{job_id}", "main-admin").json()["status"] == "succeeded"


def test_crashed_worker_is_replaced_and_cannot_finish_late(client):
    client.post("/v1/ingest/members", json=page(member("T-1")), headers=auth("main-admin"))
    first = worker.claim()
    assert worker.claim() is None  # leased
    make_due()
    second = worker.claim()
    assert second["id"] == first["id"]
    assert ingest.apply(first)[0] == "superseded"
    assert ingest.apply(second)[0] == "succeeded"


def test_parallel_workers_do_each_job_once(client):
    for n in range(12):
        file = page(member(f"T-{n}", first_name="Bob" if n % 2 else "Robert"))
        client.post("/v1/ingest/members", json=file, headers=auth("main-admin"))

    def drain(_):
        while worker.run_one():
            pass

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(drain, range(4)))
    assert [len(g["ids"]) for g in golden_state()] == [12]
    jobs = get(client, "/v1/admin/status", "main-admin").json()["jobs"]
    assert {(j["status"], j["attempts"]) for j in jobs} == {("succeeded", 1)}


# --- Claims ----------------------------------------------------------------


def test_claims_load_once_and_show_on_the_merged_member(client, send):
    send(page(member("T-1"), member("T-2", first_name="Bob")))
    claim = {"member_id": "T-2", "code": "FLU", "service_date": "2026-11-01", "received_date": "2026-12-01",
             "note": "informational"}
    assert send({"data": [claim]}, "claims")["counts"]["accepted"] == 1
    assert send({"data": [claim, claim]}, "claims")["counts"]["accepted"] == 0
    found = get(client, "/v1/members/T-1").json()
    assert [c["code"] for c in found["recent_claims"]] == ["FLU"]
    assert found["open_gaps"] == ["COL-E"]


def test_corrected_claim_wins_in_any_order(client, send):
    send(page(member("T-1"), member("T-2", last_name="Else")))
    first = {"code": "AWV", "service_date": "2026-11-01", "received_date": "2026-11-05", "note": "old"}
    fixed = first | {"received_date": "2026-12-05", "note": "corrected"}
    for member_id, order in (("T-1", (first, fixed)), ("T-2", (fixed, first))):
        for c in order:
            send({"data": [c | {"member_id": member_id}]}, "claims")
        claims = get(client, f"/v1/members/{member_id}").json()["recent_claims"]
        assert [c["note"] for c in claims] == ["corrected"]


# --- Access ----------------------------------------------------------------


def test_one_tenant_cannot_see_another(client, send):
    send(page(member("T-1")))
    golden_id = get(client, "/v1/members/T-1").json()["golden_id"]
    job_id = get(client, "/v1/admin/status", "main-admin").json()["jobs"][0]["job_id"]
    for path in ("/v1/members/T-1", f"/v1/members/{golden_id}"):
        assert get(client, path, "other-care").status_code == 404
    assert client.post("/v1/members/lookup", json={"member_id": "T-1"}, headers=auth("other-care")).status_code == 404
    assert get(client, f"/v1/jobs/{job_id}", "other-admin").status_code == 404
    assert get(client, "/v1/members/T-1/audit", "other-admin").status_code == 404
    assert get(client, "/v1/members", "other-care").json()["members"] == []
    assert get(client, "/v1/priorities", "other-care", care_manager="Able A.").json()["total"] == 0
    assert set(get(client, "/v1/admin/status", "other-admin").json()["totals"].values()) == {0}
    # The same member ID in two tenants stays two people.
    send(page(member("T-1", care_manager="Theirs")), key="other-admin")
    assert get(client, "/v1/members/T-1").json()["care_manager"] == "Able A."
    assert get(client, "/v1/members/T-1", "other-care").json()["care_manager"] == "Theirs"


def test_the_database_itself_blocks_cross_tenant_access(client, send):
    send(page(member("T-1")))
    with db.tenant_tx("other_aco") as conn:
        for table in (*TABLES, "ingest_jobs"):
            assert conn.execute(f"SELECT count(*) AS n FROM mdm.{table}").fetchone()["n"] == 0
        assert conn.execute("UPDATE mdm.golden_members SET risk_tier = 1").rowcount == 0
    with pytest.raises(Exception, match="row-level security"), db.tenant_tx("other_aco") as conn:
        conn.execute("INSERT INTO mdm.claims VALUES ('main_aco','x','x','x','2026-01-01','2026-01-01',NULL,"
                     "gen_random_uuid())")
    with pytest.raises(Exception, match="permission denied"), db.tenant_tx("main_aco") as conn:
        conn.execute("DELETE FROM mdm.merge_audit")
    with db.system_tx() as conn:  # the role does not leak into the next user of the connection
        assert conn.execute("SELECT count(*) AS n FROM mdm.golden_members").fetchone()["n"] == 1


def test_roles(client, send):
    send(page(member("T-1", preferred_language="es")))
    contact = {"first_name", "last_name", "phone", "birth_year", "sex", "deceased_date", "recent_claims"}
    agent = get(client, "/v1/members/T-1", "main-agent").json()
    assert contact.isdisjoint(agent)
    assert agent["needs_spanish"] is True
    assert contact <= set(get(client, "/v1/members/T-1").json())
    for path in ("/v1/members", "/v1/priorities?care_manager=Able A."):
        text = client.get(path, headers=auth("main-agent")).text
        assert "Testerson" not in text and "5005550100" not in text
    assert client.get("/v1/members/T-1").status_code == 401
    assert client.get("/v1/members/T-1", headers=auth("wrong")).status_code == 401
    for key in ("main-agent", "main-care"):
        assert client.post("/v1/ingest/members", json=page(member()), headers=auth(key)).status_code == 403
        for path in ("/v1/admin/status", "/metrics", "/v1/members/T-1/audit"):
            assert get(client, path, key).status_code == 403


# --- Search and priorities ---------------------------------------------------


def test_search_filters_and_pages(client, send):
    rows = [member(f"T-{n}", last_name=f"Person{n}x", care_manager="Engström K." if n < 5 else "Able A.",
                   open_gaps=["GSD"] if n % 2 else ["BCS-E"]) for n in range(8)]
    send(page(*rows))
    assert len(get(client, "/v1/members", care_manager="engstrom k").json()["members"]) == 5
    assert len(get(client, "/v1/members", care_manager="Engström K.", gap="GSD").json()["members"]) == 2
    assert get(client, "/v1/members", care_manager="").json()["members"] == []
    seen, cursor = [], None
    while True:
        r = get(client, "/v1/members", limit=3, **({"cursor": cursor} if cursor else {})).json()
        seen += [m["golden_id"] for m in r["members"]]
        cursor = r["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 8


def test_priorities_leave_out_blocked_members(client, send):
    send(page(
        member("T-1", last_name="Aa"), member("T-2", last_name="Bb", outreach_consent="revoked"),
        member("T-3", last_name="Cc", deceased_date="2026-12-01"), member("T-4", last_name="Dd", open_gaps=[]),
        member("T-5", last_name="Ee", outreach_consent="unknown", open_gaps=["GSD", "COL-E"]),
        member("T-6", last_name="Ff", care_manager="Other O."),
    ))
    result = get(client, "/v1/priorities", care_manager="Able A.").json()
    assert [(m["rank"], m["member_ids"]) for m in result["members"]] == [(1, ["T-5"]), (2, ["T-1"])]
    assert result["members"][0]["flags"] == ["consent_unknown"]


def test_odd_lookups_are_refused_cleanly(client):
    for body in ({"member_id": "\ud800"}, {"member_id": "T-1", "source": "a\u0000"}, {"member_id": "a b"}):
        r = client.post("/v1/members/lookup", content=json.dumps(body), headers=auth("main-care"))
        assert r.status_code == 422
    assert get(client, "/v1/members/%00").status_code == 404


def test_a_dropped_connection_is_replaced(client):
    assert client.get("/readyz").status_code == 200
    with psycopg.connect(TEST_DB, autocommit=True) as outside:
        outside.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                        " WHERE datname = current_database() AND pid <> pg_backend_pid()")
    assert get(client, "/v1/members").status_code == 200


# --- Operations --------------------------------------------------------------


def test_logs_never_contain_member_data(client, send, capfd, monkeypatch):
    from app import logs

    logs.setup()
    capfd.readouterr()
    send(page(*[member(f"T-{n}", last_name="Testerson") for n in range(5)], member("T-SECRET", phone="999")))
    get(client, "/v1/members/T-1")
    get(client, "/v1/members", care_manager="Able A.")
    get(client, "/v1/nothing/T-1")
    client.post("/v1/members/lookup", json={"member_id": ["T-SECRET"]}, headers=auth("main-care"))

    def boom(*args):
        raise RuntimeError("Testerson T-1")

    monkeypatch.setattr("app.api._lookup", boom)
    assert get(client, "/v1/members/T-1").status_code == 500
    out = "".join(capfd.readouterr())
    lines = [json.loads(line) for line in out.splitlines()]
    assert {"job_finished", "request", "request_failed"} <= {line["event"] for line in lines}
    for secret in ("Testerson", "T-1", "T-SECRET", "5550100", "Able", "main-care"):
        assert secret not in out


def test_validation_errors_do_not_echo_input(client):
    r = client.post("/v1/members/lookup", json={"member_id": ["T-SECRET"]}, headers=auth("main-care"))
    assert r.status_code == 422
    assert "T-SECRET" not in r.text


def test_health_and_metrics(client, send, monkeypatch):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").status_code == 200
    assert client.get("/admin").status_code == 200
    send(page(member("T-1")))
    text = get(client, "/metrics", "main-admin").text
    assert 'magnolia_golden_records{tenant="main_aco"} 1' in text
    assert 'magnolia_jobs{tenant="main_aco",status="succeeded"} 1' in text
    db.close()
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none?connect_timeout=1")
    monkeypatch.setattr(db, "ConnectionPool", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 503

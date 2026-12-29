"""Northstar export v2: translation, v1/v2 conflicts and the rollback switch."""

from datetime import UTC, datetime

import pytest

from app import db, ingest, validation
from tests.conftest import auth, member, page
from tests.test_service import get

NOW = datetime(2026, 12, 20, tzinfo=UTC)


def v2(member_ref="T-1", updated="2026-12-15T09:00:00-08:00", contact=(None, None), consent="GRANTED", **changes):
    return {
        "member_ref": member_ref, "given_name": "Robert", "family_name": "Testerson", "sex": "M",
        "birth_year": 1960, "lang": "en", "phone_e164": "+15005550100", "assigned_cm": "Newer N.",
        "risk_level": 3, "gaps": ["GSD"], "last_contact": {"at": contact[0], "outcome": contact[1]},
        "consent": {"outreach": consent, "updated_at": None}, "deceased_on": None, "source_updated_at": updated,
    } | changes


def v2_file(*rows):
    return {"schema_version": "2.0", "page": 1, "records": list(rows)}


def test_v2_becomes_the_shape_the_api_already_serves():
    contact = {"last_contact_at": "2026-10-01T16:00:00-07:00", "last_contact_outcome": "voicemail"}
    old, _ = validation.member(member(**contact), NOW)
    new, problems = validation.member(
        v2("T-001", contact=("2026-10-01T16:00:00-07:00", "left_voicemail"), assigned_cm="Able A.", risk_level=2,
           gaps=["COL-E"]), NOW)
    assert problems == []
    assert {k: new[k] for k in old} == old
    assert new["source_updated_at"] == "2026-12-15T17:00:00+00:00"


@pytest.mark.parametrize("change", [
    {"source_updated_at": None}, {"source_updated_at": "2026-12-15T09:00:00"}, {"consent": None},
    {"consent": ["GRANTED"]}, {"last_contact": {"at": "soon"}}, {"last_contact": {"outcome": ["x"]}},
    {"member_ref": None}, {"gaps": "GSD"},
])
def test_bad_v2_rows_are_rejected(change):
    assert validation.member(v2() | change, NOW)[0] is None


@pytest.mark.parametrize("v2_first", [True, False])
def test_newer_v2_wins_over_v1_in_either_order(client, send, v2_first):
    files = [page(member("T-1", last_contact_at="2026-09-10T10:00:00Z", last_contact_outcome="reached")),
             v2_file(v2("T-1", contact=("2026-08-20T10:00:00Z", "no_answer")), v2("T-9", family_name="Else"))]
    for file in reversed(files) if v2_first else files:
        assert send(file)["status"] == "succeeded"
    one = get(client, "/v1/members/T-1").json()
    assert (one["care_manager"], one["risk_tier"], one["open_gaps"]) == ("Newer N.", 3, ["GSD"])
    assert one["phone"] == "5005550100"
    # The v2 record is newer, but v1 knew about a later contact.
    assert (one["last_contact_at"][:10], one["last_contact_outcome"]) == ("2026-09-10", "reached")
    status = get(client, "/v1/admin/status", "main-admin").json()
    assert status["v2_cutover"] == {"v1_only": 0, "both": 1, "v2_only": 1, "accepting_v2": True, "last_reprocess": None}
    assert send(files[1])["duplicate"] is True
    again = send(files[1], **{"Idempotency-Key": "again"})
    assert (again["counts"]["unchanged"], again["counts"]["golden_changed"]) == (2, 0)


@pytest.mark.parametrize("v2_first", [True, False])
def test_stale_v2_cannot_undo_a_death_or_newer_v1_data(client, send, v2_first):
    files = [page(member("T-1", deceased_date="2026-12-06")),
             v2_file(v2("T-1", updated="2026-12-13T23:00:00Z"))]
    for file in reversed(files) if v2_first else files:
        send(file)
    one = get(client, "/v1/members/T-1").json()
    assert (one["care_manager"], one["deceased_date"], one["contactable"]) == ("Able A.", "2026-12-06", False)


def test_v2_revocation_and_death_block(client, send):
    send(page(member("T-1", last_contact_at="2026-12-18T10:00:00Z"), member("T-2", last_name="Else")))
    # The revocation is older than the v1 contact, and still wins.
    send(v2_file(v2("T-1", consent="REVOKED"), v2("T-2", family_name="Else", deceased_on="2026-12-12")))
    assert get(client, "/v1/members", contactable=True).json()["members"] == []


def test_v2_opt_out_in_a_rejected_row_blocks(client, send):
    send(page(member("T-1")))
    assert send(v2_file(v2("T-1", consent="REVOKED", phone_e164="+44")))["status"] == "halted"
    assert get(client, "/v1/members/T-1").json()["contactable"] is False


@pytest.mark.parametrize("change", [
    {"consent": "REVOKED"}, {"consent": ["REVOKED"]}, {"consent": {"outreach": ["REVOKED"]}},
    {"consent": {"outreach": 5}}, {"consent": {"OUTREACH": "REVOKED"}},
    {"consent": None, "outreach_consent": "revoked"}, {"deceased_date": "2026-12-01"},
])
def test_an_opt_out_in_an_unexpected_place_still_blocks(client, send, change):
    send(page(member("T-1")))
    send(v2_file(v2("T-1") | change))
    assert get(client, "/v1/members/T-1").json()["contactable"] is False


def test_opt_outs_in_a_halted_file_still_block(client, send):
    send(page(member("T-1")))
    assert send(v2_file(v2("T-1", consent="REVOKED"), v2("T-2", risk_level=99)))["status"] == "halted"
    one = get(client, "/v1/members/T-1").json()
    assert (one["contactable"], one["flags"]) == (False, ["held:opt_out_in_halted_file"])


def test_undated_v1_rows_are_refused_not_retried(client):
    for rows in ([v2("T-1"), member("T-2")], [member("T-2")]):
        r = client.post("/v1/ingest/members", json=v2_file(*rows), headers=auth("main-admin"))
        assert r.status_code == 422


def test_a_different_person_under_the_same_id_is_flagged(client, send):
    send(page(member("T-1"), member("T-2", last_name="Else")))
    send(v2_file(v2("T-1", given_name="Zelda", family_name="Other", birth_year=1950),
                 v2("T-2", given_name="Robert", family_name="Married")))
    one = get(client, "/v1/members/T-1").json()
    assert (one["first_name"], one["flags"], one["contactable"]) == ("Zelda", ["identity_mismatch"], True)
    assert get(client, "/v1/members/T-2").json()["flags"] == []
    review = get(client, "/v1/admin/status", "main-admin").json()["review"]
    assert [r["kind"] for r in review] == ["identity_mismatch"]


def test_another_persons_phone_is_never_carried_over(client, send):
    send(page(member("T-1")))
    send(v2_file(v2("T-1", given_name="Zelda", family_name="Other", birth_year=1950, phone_e164=None)))
    assert get(client, "/v1/members/T-1").json()["phone"] is None


def test_a_newer_grant_stays_blocked_and_goes_to_review(client, send):
    send(page(member("T-1", outreach_consent="revoked")))
    grant = {"outreach": "GRANTED", "updated_at": "2026-12-16T00:00:00Z"}
    send(v2_file(v2("T-1") | {"consent": grant}))
    one = get(client, "/v1/members/T-1").json()
    assert (one["contactable"], one["flags"]) == (False, ["newer_grant_needs_approval"])
    review = get(client, "/v1/admin/status", "main-admin").json()["review"]
    assert [r["kind"] for r in review] == ["consent_regrant"]


def test_consent_is_dated_by_its_own_time(client, send):
    send(page(member("T-1", outreach_consent="unknown")))
    old_grant = {"outreach": "GRANTED", "updated_at": "2026-03-01T00:00:00Z"}
    send(v2_file(v2("T-1") | {"consent": old_grant}))
    one = get(client, "/v1/members/T-1").json()
    assert (one["care_manager"], one["outreach_consent"], one["contactable"]) == ("Newer N.", "unknown", True)


def test_unknown_is_contactable_but_an_unrecognised_consent_is_held(client, send):
    rows = [member(f"X-{n}", last_name=f"Person{n}x") for n in range(9)]
    send(page(member("T-1"), *rows))
    send(v2_file(v2("T-1", consent="UNKNOWN")))
    assert get(client, "/v1/members/T-1").json()["contactable"] is True
    send(v2_file(v2("T-1", consent="PAUSED")))
    one = get(client, "/v1/members/T-1").json()
    assert (one["contactable"], one["flags"]) == (False, ["consent_unknown", "held:unrecognised_consent"])
    review = get(client, "/v1/admin/status", "main-admin").json()["review"]
    assert [r["kind"] for r in review] == ["held_from_outreach"]


def test_rule_changes_reprocess_stored_records_once(client, send, monkeypatch):
    send(page(member("T-1"), member("T-2", last_name="Else")))
    with db.system_tx() as conn:  # as if an older release had built this one
        conn.execute("UPDATE mdm.golden_members SET care_manager = 'Stale S.', state_hash = 'old'"
                     " WHERE last_name = 'Else'")
    ingest.reprocess_if_rules_changed()
    assert get(client, "/v1/members/T-2").json()["care_manager"] == "Able A."
    cutover = get(client, "/v1/admin/status", "main-admin").json()["v2_cutover"]
    assert cutover["last_reprocess"]["golden_changed"] == 1
    monkeypatch.setattr(ingest, "_rebuild", None)
    ingest.reprocess_if_rules_changed()  # nothing left to do


def test_rollback_restores_v1_but_keeps_v2_opt_outs(client, send, monkeypatch):
    send(page(member("T-1"), member("T-2", last_name="Else")))
    before = {i: get(client, f"/v1/members/{i}").json() for i in ("T-1", "T-2")}
    send(v2_file(v2("T-1"), v2("T-2", family_name="Else", consent="REVOKED"), v2("T-9", family_name="New")))
    after = get(client, "/v1/members").json()
    monkeypatch.setenv("ACCEPT_V2", "false")
    ingest.reprocess_if_rules_changed()
    one, two = (get(client, f"/v1/members/{i}").json() | {"updated_at": None} for i in ("T-1", "T-2"))
    assert one == before["T-1"] | {"updated_at": None}
    assert (two["care_manager"], two["contactable"], two["flags"]) == ("Able A.", False, ["held:opt_out_in_v2"])
    assert get(client, "/v1/members/T-9").status_code == 404
    assert get(client, "/v1/admin/status", "main-admin").json()["totals"]["source_ids"] == 2
    monkeypatch.setenv("ACCEPT_V2", "true")
    ingest.reprocess_if_rules_changed()
    again = get(client, "/v1/members").json()
    for result in (after, again):
        for m in result["members"]:
            m["updated_at"] = None
    assert again == after


@pytest.mark.parametrize("last", [{"deceased_on": "2026-12-01"}, {"consent": "REVOKED"}, {"consent": "PAUSED"}])
def test_rollback_keeps_blocks_learned_from_another_v2_id(client, send, monkeypatch, last):
    send(page(member("T-5")))
    send(v2_file(v2("T-1")))  # the same person under an ID that only v2 has
    send(v2_file(v2("T-1") | last))
    assert get(client, "/v1/members/T-5").json()["contactable"] is False
    monkeypatch.setenv("ACCEPT_V2", "false")
    ingest.reprocess_if_rules_changed()
    assert get(client, "/v1/members/T-5").json()["contactable"] is False


def test_rollback_keeps_a_block_matched_through_a_v2_phone(client, send, monkeypatch):
    send(page(member("T-1", phone="5005550111"), member("T-2")))
    send(v2_file(v2("T-1", consent="REVOKED")))
    monkeypatch.setenv("ACCEPT_V2", "false")
    ingest.reprocess_if_rules_changed()
    assert get(client, "/v1/members", contactable=True).json()["members"] == []


def test_switch_refuses_v2_and_keeps_v1_working(client, send, monkeypatch):
    monkeypatch.setenv("ACCEPT_V2", "false")
    r = client.post("/v1/ingest/members", json=v2_file(v2()), headers=auth("main-admin"))
    assert r.status_code == 422
    assert send(page(member("T-1")))["status"] == "succeeded"

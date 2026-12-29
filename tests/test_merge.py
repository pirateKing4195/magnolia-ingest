from datetime import date, datetime
from itertools import permutations

from app.merge import Version, compare, content_hash, resolve
from app.validation import parse_time

BASE = {
    "first_name": "Robert", "last_name": "Testerson", "sex": "M", "birth_year": 1960,
    "preferred_language": "en", "phone": "5005550100", "care_manager": "Able A.",
    "risk_tier": 2, "open_gaps": ["COL-E"], "last_contact_at": None,
    "last_contact_outcome": None, "outreach_consent": "granted", "deceased_date": None,
}


def version(id, member="T-1", snapshot="2026-12-14", source="northstar", **changes):
    attributes = BASE | changes
    at = attributes["last_contact_at"]
    return Version(
        id, source, member, content_hash(attributes),
        datetime.fromisoformat(at) if at else None, date.fromisoformat(snapshot), attributes,
    )


def only(versions):
    golden, _ = resolve(versions)
    assert len(golden) == 1
    return golden[0]


def test_newest_event_wins_in_utc_whatever_the_order():
    # 18:00-06:00 is midnight UTC, later than 23:00Z, though it looks earlier as text.
    versions = [
        version(1, last_contact_at=parse_time("2026-10-01T18:00:00-06:00").isoformat(), care_manager="Newer N."),
        version(2, last_contact_at=parse_time("2026-10-01T23:00:00Z").isoformat(), care_manager="Older O."),
        version(3, care_manager="Never N."),
    ]
    results = [only(list(p)) for p in permutations(versions)]
    assert {g.fields["care_manager"] for g in results} == {"Newer N."}
    assert len({g.state_hash for g in results}) == 1


def test_later_export_breaks_a_tie():
    golden = only([version(2, snapshot="2026-12-20", care_manager="New"), version(1, care_manager="Old")])
    assert golden.fields["care_manager"] == "New"
    assert golden.conflicts == []


def test_revoked_survives_a_newer_grant():
    golden = only([
        version(1, outreach_consent="revoked", last_contact_at="2026-01-01T00:00:00+00:00"),
        version(2, outreach_consent="granted", last_contact_at="2026-12-01T00:00:00+00:00"),
    ])
    assert golden.fields["outreach_consent"] == "revoked"
    assert not golden.contactable


def test_death_survives_a_newer_record_without_one():
    golden = only([
        version(1, deceased_date="2026-11-01"),
        version(2, last_contact_at="2026-12-01T00:00:00+00:00"),
    ])
    assert golden.fields["deceased_date"] == "2026-11-01"
    assert not golden.contactable


def test_revoked_on_a_nickname_duplicate_blocks_the_person():
    golden = only([version(1, "T-1"), version(2, "T-2", first_name="Bob", outreach_consent="revoked")])
    assert golden.rule == "nickname"
    assert not golden.contactable


def test_unknown_consent_stays_contactable_and_is_flagged():
    golden = only([version(1, outreach_consent="unknown")])
    assert golden.contactable
    assert golden.flags == ["consent_unknown"]


def test_undated_disagreement_is_flagged_not_hidden():
    golden = only([
        version(1, "T-1", outreach_consent="unknown", care_manager="Able A."),
        version(2, "T-2", first_name="Bob", care_manager="Baker B."),
    ])
    assert golden.fields["care_manager"] == "Able A."
    assert golden.fields["outreach_consent"] == "granted"
    assert "conflict:care_manager" in golden.flags


def test_twins_and_spouses_are_not_merged():
    assert compare(BASE, BASE | {"first_name": "Samuel"}) == "review"
    assert compare(BASE, BASE | {"sex": "F"}) == "review"
    assert compare(BASE, BASE | {"birth_year": 1961}) == "different"
    assert compare(BASE, BASE | {"last_name": "Other"}) == "different"
    golden, review = resolve([version(1, "T-1"), version(2, "T-2", first_name="Samuel")])
    assert len(golden) == 2
    assert review == [(("northstar", "T-1"), ("northstar", "T-2"))]


def test_a_shared_nickname_never_chains_two_people():
    golden, review = resolve([
        version(1, "T-1", first_name="Patrick"),
        version(2, "T-2", first_name="Pat"),
        version(3, "T-3", first_name="Patricia"),
    ])
    assert len(golden) == 3
    assert len(review) == 3


def test_contact_outcome_stays_with_its_contact():
    golden = only([
        version(1, last_contact_at="2026-10-01T00:00:00+00:00", last_contact_outcome="wrong_number"),
        version(2, last_contact_at="2026-11-01T00:00:00+00:00", last_contact_outcome=None),
    ])
    assert golden.fields["last_contact_outcome"] is None

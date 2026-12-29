from datetime import UTC, datetime

import pytest

from app import validation
from tests.conftest import member

NOW = datetime(2026, 12, 20, tzinfo=UTC)


@pytest.mark.parametrize("change", [
    {"member_id": None}, {"member_id": "a b"}, {"first_name": " "}, {"last_name": "--"}, {"sex": 1},
    {"birth_year": "1960"}, {"birth_year": True}, {"birth_year": 1800}, {"phone": "123"}, {"risk_tier": 9},
    {"open_gaps": None}, {"open_gaps": ["NOPE"]}, {"open_gaps": [1]},
    {"last_contact_at": "2026-10-01T10:00:00"}, {"last_contact_at": "soon"},
    {"last_contact_at": "2099-01-01T00:00:00Z"}, {"last_contact_outcome": "ate lunch"},
    {"outreach_consent": None}, {"outreach_consent": "maybe"}, {"deceased_date": "12/01/2026"},
    {"deceased_date": "2099-01-01"},
])
def test_bad_values_are_rejected_without_quoting_them(change):
    attributes, problems = validation.member(member(**change), NOW)
    assert attributes is None
    assert problems[0].startswith(next(iter(change)))
    for value in change.values():
        assert value is None or str(value).strip() == "" or str(value) not in problems[0]


@pytest.mark.parametrize("row", [None, 5, "x", [], {}])
def test_rows_that_are_not_members(row):
    assert validation.member(row, NOW)[0] is None
    assert validation.claim(row, NOW)[0] is None


def test_values_are_normalised():
    attributes, problems = validation.member(
        member(outreach_consent=" Revoked ", phone="+1 500-555-0100", open_gaps=["GSD", "col-e", "GSD"],
               last_contact_at="2026-10-01T18:00:00-06:00"), NOW)
    assert problems == []
    assert attributes["outreach_consent"] == "revoked"
    assert attributes["phone"] == "5005550100"
    assert attributes["open_gaps"] == ["COL-E", "GSD"]
    assert attributes["last_contact_at"] == "2026-10-02T00:00:00+00:00"


def test_name_keys_ignore_accents_case_and_punctuation():
    assert validation.key("Engström K.") == validation.key("engstrom k")

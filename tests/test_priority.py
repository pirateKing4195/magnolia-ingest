from datetime import UTC, date, datetime

from app.priority import gap_checks, rank

AS_OF = date(2026, 12, 20)


def row(id, **changes):
    return {
        "golden_id": id, "sex": "F", "birth_year": 1960, "open_gaps": ["GSD"], "risk_tier": 1,
        "last_contact_at": None, "contactable": True,
    } | changes


def order(*rows):
    return [r["row"]["golden_id"] for r in rank(list(rows), AS_OF)]


def test_order():
    old, older = datetime(2026, 10, 2, tzinfo=UTC), datetime(2026, 9, 1, tzinfo=UTC)
    assert order(
        row("recent", open_gaps=["GSD", "COL-E", "BCS-E"], risk_tier=4,
            last_contact_at=datetime(2026, 12, 18, 6, tzinfo=UTC)),
        row("ineligible", birth_year=1940, open_gaps=["BCS-E"], risk_tier=4),
        row("old", last_contact_at=old),
        row("older", last_contact_at=older),
        row("never"),
        row("risky", risk_tier=4, last_contact_at=old),
        row("two", open_gaps=["GSD", "COL-E"]),
    ) == ["two", "risky", "never", "older", "old", "ineligible", "recent"]


def test_blocked_and_closed_members_are_left_out():
    assert order(row("blocked", contactable=False), row("closed", open_gaps=[])) == []


def test_gap_checks():
    assert gap_checks(row("m", sex="M", open_gaps=["BCS-E", "GSD"]), AS_OF) == ["BCS-E"]
    assert gap_checks(row("74", birth_year=1952, open_gaps=["BCS-E"]), AS_OF) == []
    assert gap_checks(row("75", birth_year=1951, open_gaps=["BCS-E"]), AS_OF) == ["BCS-E"]

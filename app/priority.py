"""Orders one care manager's members. Pure, and every position can be explained."""

from datetime import UTC, date, datetime, time, timedelta

from . import config


def gap_checks(row: dict, as_of: date) -> list[str]:
    """Open gaps that don't fit the measure's usual age or sex. Shown, never hidden."""
    age = as_of.year - row["birth_year"]
    odd = {
        "BCS-E": row["sex"] == "M" or not 40 <= age <= 74,
        "COL-E": not 45 <= age <= 75,
        "GSD": not 18 <= age <= 75,
    }
    return [g for g in row["open_gaps"] if odd.get(g, False)]


def rank(rows: list[dict], as_of: date) -> list[dict]:
    """Contactable members with an open gap, best next call first.

    1. Anyone contacted in the last week goes to the back.
    2. More open gaps first, not counting gaps that look ineligible.
    3. Higher risk tier first.
    4. Longest since last contact first; never contacted counts as longest.
    """
    cooldown_from = datetime.combine(as_of, time.min, UTC) - timedelta(days=config.CONTACT_COOLDOWN_DAYS)
    ranked = []
    for row in rows:
        if not row["contactable"] or not row["open_gaps"]:
            continue
        checks = gap_checks(row, as_of)
        solid = len(row["open_gaps"]) - len(checks)
        last = row["last_contact_at"]
        recent = last is not None and last >= cooldown_from
        reasons = [f"{solid} open gap{'' if solid == 1 else 's'}"] if solid else ["open gap may not apply"]
        reasons.append(f"risk tier {row['risk_tier']}")
        reasons.append(f"last contact {last.astimezone(UTC).date()}" if last else "never contacted")
        if recent:
            reasons.insert(0, f"contacted in the last {config.CONTACT_COOLDOWN_DAYS} days, so moved back")
        if checks:
            reasons.append(f"check eligibility: {', '.join(checks)}")
        order = (recent, -solid, -row["risk_tier"], last or datetime.min.replace(tzinfo=UTC), str(row["golden_id"]))
        ranked.append((order, row, reasons))
    ranked.sort(key=lambda item: item[0])
    return [{"rank": i, "row": row, "reasons": reasons} for i, (_, row, reasons) in enumerate(ranked, start=1)]

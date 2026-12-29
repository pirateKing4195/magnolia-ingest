"""Turns raw export rows into clean attributes, or a list of reasons to reject.

Reasons name the field and the problem, never the value.
"""

import re
import unicodedata
from datetime import UTC, date, datetime, timedelta

CONSENT = {"granted", "revoked", "unknown"}
OUTCOMES = {"reached", "voicemail", "no_answer", "wrong_number"}
MEASURES = {"GSD", "COL-E", "BCS-E"}
MEMBER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,63}")


def key(text: str | None) -> str:
    """Comparison form of a name: no case, accents, spaces or punctuation."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed.casefold() if c.isalnum())


def parse_time(value: str) -> datetime:
    """ISO time with an offset, as UTC. A time without one can't be ordered safely."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("no offset")
    return parsed.astimezone(UTC)


def _text(row: dict, field: str, problems: list[str], *, required=True) -> str | None:
    value = row.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            problems.append(f"{field}: missing")
        return None
    if not isinstance(value, str) or len(value) > 200 or "\x00" in value:
        problems.append(f"{field}: invalid")
        return None
    return unicodedata.normalize("NFC", value.strip())


def _choice(row, field, allowed, problems, *, required=True) -> str | None:
    value = _text(row, field, problems, required=required)
    if value is None:
        return None
    value = value.lower()
    if value not in allowed:
        problems.append(f"{field}: unrecognised value")
    return value


def _integer(row, field, low, high, problems) -> int | None:
    value = row.get(field)
    if type(value) is not int or not low <= value <= high:
        problems.append(f"{field}: missing or out of range")
        return None
    return value


def _date(row, field, problems, *, required, latest: date) -> date | None:
    value = _text(row, field, problems, required=required)
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        problems.append(f"{field}: not a date")
        return None
    if parsed > latest:
        problems.append(f"{field}: in the future")
    return parsed


def _member_id(row, problems) -> str | None:
    value = _text(row, "member_id", problems)
    if value is not None and not MEMBER_ID.fullmatch(value):
        problems.append("member_id: invalid")
    return value


def member(row, now: datetime) -> tuple[dict | None, list[str]]:
    """Returns (attributes, problems). Attributes are JSON-ready; times are UTC."""
    if not isinstance(row, dict):
        return None, ["row: not an object"]
    problems: list[str] = []
    tomorrow = now + timedelta(days=1)

    phone = _text(row, "phone", problems, required=False)
    if phone is not None:
        phone = re.sub(r"\D", "", phone)
        phone = phone[1:] if len(phone) == 11 and phone.startswith("1") else phone
        if len(phone) != 10:
            problems.append("phone: not a 10-digit number")

    gaps = row.get("open_gaps")
    if not isinstance(gaps, list) or not all(isinstance(g, str) for g in gaps):
        problems.append("open_gaps: not a list of codes")
        gaps = []
    gaps = sorted({g.strip().upper() for g in gaps})
    if set(gaps) - MEASURES:
        problems.append("open_gaps: unrecognised measure")

    contact = _text(row, "last_contact_at", problems, required=False)
    if contact is not None:
        try:
            moment = parse_time(contact)
            # A far-future time would win every later conflict for this member.
            if moment > tomorrow:
                problems.append("last_contact_at: in the future")
            contact = moment.isoformat()
        except (ValueError, OverflowError):
            problems.append("last_contact_at: needs a valid time with an offset")

    deceased = _date(row, "deceased_date", problems, required=False, latest=tomorrow.date())
    attributes = {
        "member_id": _member_id(row, problems),
        "first_name": _text(row, "first_name", problems),
        "last_name": _text(row, "last_name", problems),
        "sex": _choice(row, "sex", {"f", "m", "u", "x"}, problems),
        "birth_year": _integer(row, "birth_year", 1900, now.year, problems),
        "preferred_language": (_text(row, "preferred_language", problems) or "").lower(),
        "phone": phone,
        "care_manager": _text(row, "care_manager", problems, required=False),
        "risk_tier": _integer(row, "risk_tier", 1, 4, problems),
        "open_gaps": gaps,
        "last_contact_at": contact,
        "last_contact_outcome": _choice(row, "last_contact_outcome", OUTCOMES, problems, required=False),
        "outreach_consent": _choice(row, "outreach_consent", CONSENT, problems),
        "deceased_date": deceased.isoformat() if deceased else None,
    }
    if attributes["sex"]:
        attributes["sex"] = attributes["sex"].upper()
    if attributes["last_name"] and not key(attributes["last_name"]):
        problems.append("last_name: invalid")
    if attributes["first_name"] and not key(attributes["first_name"]):
        problems.append("first_name: invalid")
    return (None if problems else attributes), problems


def opt_out(row) -> str | None:
    """The member ID, if an otherwise unusable row still says revoked or deceased."""
    if not isinstance(row, dict):
        return None
    member_id, consent = row.get("member_id"), row.get("outreach_consent")
    revoked = isinstance(consent, str) and consent.strip().lower() == "revoked"
    deceased = row.get("deceased_date") not in (None, "", False)
    if isinstance(member_id, str) and MEMBER_ID.fullmatch(member_id.strip()) and (revoked or deceased):
        return member_id.strip()
    return None


def claim(row, now: datetime) -> tuple[dict | None, list[str]]:
    if not isinstance(row, dict):
        return None, ["row: not an object"]
    problems: list[str] = []
    latest = (now + timedelta(days=1)).date()
    code = _text(row, "code", problems)
    service = _date(row, "service_date", problems, required=True, latest=latest)
    received = _date(row, "received_date", problems, required=True, latest=latest)
    if service and received and received < service:
        problems.append("received_date: before service_date")
    attributes = {
        "member_id": _member_id(row, problems),
        "code": code.upper() if code else None,
        "service_date": service,
        "received_date": received,
        "note": _text(row, "note", problems, required=False),
    }
    return (None if problems else attributes), problems

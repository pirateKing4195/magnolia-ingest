"""The merge rules. Pure functions: same records in, same golden record out, in any order.

1. Records are linked only when surname, sex, birth year and phone all match and
   the first names are the same or a known nickname pair.
2. For each field the newest event time wins, compared in UTC.
3. Exception: any "revoked" consent or date of death, from any version, always wins.
"""

import hashlib
import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import combinations

from .validation import key

NAMESPACE = uuid.UUID("7d1f8a52-3c0e-4b7e-9a53-0d6d2f3f6c11")
EARLIEST = datetime.min.replace(tzinfo=UTC)
FIELDS = (
    "first_name", "last_name", "sex", "birth_year", "preferred_language", "phone",
    "care_manager", "risk_tier", "open_gaps", "last_contact_at", "last_contact_outcome",
    "outreach_consent", "deceased_date",
)

# Small on purpose. A name missing here means a missed duplicate, not a wrong merge.
NICKNAMES = [
    {"william", "bill", "billy", "will", "liam"},
    {"clifford", "cliff"},
    {"clifton", "cliff"},
    {"jonathan", "jon"},
    {"john", "johnny", "jack"},
    {"robert", "bob", "bobby", "rob"},
    {"richard", "rick", "dick", "rich"},
    {"james", "jim", "jimmy", "jamie"},
    {"michael", "mike"},
    {"joseph", "joe"},
    {"thomas", "tom", "tommy"},
    {"charles", "charlie", "chuck"},
    {"edward", "ed", "eddie", "ted"},
    {"theodore", "ted", "theo"},
    {"francisco", "paco", "pancho"},
    {"katherine", "kathy", "kate", "katie"},
    {"elizabeth", "liz", "beth", "betty"},
    {"patricia", "pat", "patty"},
    {"patrick", "pat"},
    {"margaret", "peggy", "maggie", "meg"},
    {"beatriz", "bea"},
    {"desmond", "des"},
]


@dataclass(frozen=True)
class Version:
    """One distinct version of one source record."""

    id: int
    source: str
    member_id: str
    content_hash: str
    event_time: datetime | None
    snapshot_date: date
    attributes: dict

    @property
    def member(self) -> tuple[str, str]:
        return (self.source, self.member_id)

    @property
    def recency(self) -> tuple:
        # The export date only breaks ties, e.g. two never-contacted versions.
        return (self.event_time or EARLIEST, self.snapshot_date)


@dataclass
class Golden:
    golden_id: uuid.UUID
    rule: str
    members: list[tuple[str, str]]
    record_ids: list[int]
    fields: dict
    field_sources: dict[str, int]
    flags: list[str]
    contactable: bool
    conflicts: list[str] = field(default_factory=list)

    @property
    def state_hash(self) -> str:
        state = [self.fields, self.members, self.record_ids, self.flags, self.rule, self.field_sources]
        return content_hash(state)


def content_hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def block_key(attributes: dict) -> str:
    """Only records in the same block can ever be linked."""
    return f"{key(attributes['last_name'])}|{attributes['birth_year']}"


def same_first_name(a: str, b: str) -> bool:
    a, b = key(a), key(b)
    return a == b or any(a in group and b in group for group in NICKNAMES)


def compare(a: dict, b: dict) -> str:
    """'match', 'review' or 'different' for two people's current attributes."""
    if block_key(a) != block_key(b):
        return "different"
    name = same_first_name(a["first_name"], b["first_name"])
    phone = a["phone"] is not None and a["phone"] == b["phone"]
    if name and phone and a["sex"] == b["sex"]:
        return "match"
    # One strong signal is missing: could be a twin, a spouse or a changed number.
    return "review" if name or phone else "different"


def newest(versions: Iterable[Version]) -> Version:
    return max(versions, key=lambda v: (*v.recency, v.content_hash))


def cluster(current: dict[tuple, dict]) -> tuple[list[list[tuple]], list[tuple]]:
    """Groups source members into people. Returns (groups, pairs to review)."""
    parent = {m: m for m in current}

    def root(m):
        while parent[m] != m:
            m = parent[m]
        return m

    verdicts = {}
    for a, b in combinations(sorted(current), 2):
        verdicts[a, b] = compare(current[a], current[b])
        if verdicts[a, b] == "match":
            low, high = sorted((root(a), root(b)))
            parent[high] = low

    groups: dict[tuple, list[tuple]] = {}
    for m in sorted(current):
        groups.setdefault(root(m), []).append(m)

    final, review = [], [pair for pair, v in verdicts.items() if v == "review"]
    for members in groups.values():
        pairs = list(combinations(members, 2))
        if all(verdicts[p] == "match" for p in pairs):
            final.append(members)
        else:
            # "Al" can match both Alan and Albert. Never chain two people together through it.
            final.extend([m] for m in members)
            review.extend(p for p in pairs if verdicts[p] == "match")
    return final, sorted(set(review))


def _tie_break(name: str, versions: list[Version]) -> Version:
    """Equally recent versions disagree: pick by a fixed rule, never by arrival."""
    if name == "outreach_consent":  # an answer beats "not yet asked"
        versions = [v for v in versions if v.attributes[name] == "granted"] or versions
    if name == "first_name":  # the full name beats the nickname
        longest = max(len(v.attributes[name]) for v in versions)
        versions = [v for v in versions if len(v.attributes[name]) == longest]
    return min(versions, key=lambda v: (v.source, v.member_id, v.content_hash))


def build(members: list[tuple], versions: list[Version]) -> Golden:
    """Folds every version of one person's records into a golden record."""
    fields, sources, conflicts = {}, {}, []
    for name in FIELDS:
        known = [v for v in versions if v.attributes[name] is not None]
        if name == "last_contact_outcome":
            continue  # always taken with the contact it describes, below
        if not known:
            fields[name] = None
            continue
        if name == "outreach_consent" and any(v.attributes[name] == "revoked" for v in known):
            chosen = _tie_break("", [v for v in known if v.attributes[name] == "revoked"])
        elif name == "deceased_date":
            earliest = min(v.attributes[name] for v in known)
            chosen = _tie_break("", [v for v in known if v.attributes[name] == earliest])
        else:
            top = max(v.recency for v in known)
            tied = [v for v in known if v.recency == top]
            chosen = _tie_break(name, tied)
            if name != "first_name" and any(v.attributes[name] != chosen.attributes[name] for v in tied):
                conflicts.append(name)
        fields[name], sources[name] = chosen.attributes[name], chosen.id
        if name == "last_contact_at":
            fields["last_contact_outcome"] = chosen.attributes["last_contact_outcome"]
            sources["last_contact_outcome"] = chosen.id
    fields.setdefault("last_contact_outcome", None)

    contactable = fields["outreach_consent"] != "revoked" and fields["deceased_date"] is None
    flags = [f"conflict:{name}" for name in conflicts]
    if fields["outreach_consent"] == "unknown":
        flags.append("consent_unknown")
    if fields["last_contact_outcome"] == "wrong_number":
        flags.append("phone_needs_check")

    source, member_id = min(members)
    names = {key(newest(v for v in versions if v.member == m).attributes["first_name"]) for m in members}
    rule = "single_record" if len(members) == 1 else ("same_name" if len(names) == 1 else "nickname")
    return Golden(
        golden_id=uuid.uuid5(NAMESPACE, f"{source}|{member_id}"),
        rule=rule,
        members=sorted(members),
        record_ids=sorted(v.id for v in versions),
        fields=fields,
        field_sources=sources,
        flags=sorted(flags),
        contactable=contactable,
        conflicts=conflicts,
    )


def resolve(versions: list[Version]) -> tuple[list[Golden], list[tuple]]:
    """All golden records, and unclear pairs, for a set of whole blocks."""
    by_member: dict[tuple, list[Version]] = {}
    for v in versions:
        by_member.setdefault(v.member, []).append(v)
    current = {m: newest(vs).attributes for m, vs in by_member.items()}
    groups, review = cluster(current)
    return [build(g, [v for m in g for v in by_member[m]]) for g in groups], review

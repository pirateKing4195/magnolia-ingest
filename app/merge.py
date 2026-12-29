"""The merge rules. Pure functions: same records in, same golden record out, in any order.

1. Records are linked only when surname, sex, birth year and phone all match and
   the first names are the same or a known nickname pair.
2. For each field the newest record wins, compared in UTC. A v2 record is dated by
   `source_updated_at`, a v1 record by its export's snapshot date. Records with the
   same date fall back to `last_contact_at`. Two fields carry their own time: the
   latest contact known always wins, and v2 consent is dated by `consent.updated_at`.
3. Exception: any "revoked" consent or date of death, from any version, always wins.
4. A block outlives a split: anyone whose records ever matched a blocked person's
   stays blocked until someone reviews it.
"""

import hashlib
import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from itertools import combinations

from .validation import key

RULES = "2026-12-v2"  # change this when the rules change: stored records are then rebuilt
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
    snapshot_date: date
    attributes: dict

    @property
    def member(self) -> tuple[str, str]:
        return (self.source, self.member_id)

    @property
    def is_v2(self) -> bool:
        return "source_updated_at" in self.attributes

    @property
    def changed_at(self) -> datetime:
        """When the source record was last known to be true."""
        if self.is_v2:
            return datetime.fromisoformat(self.attributes["source_updated_at"])
        return datetime.combine(self.snapshot_date, time.min, UTC)

    @property
    def contact_at(self) -> datetime:
        value = self.attributes["last_contact_at"]
        return datetime.fromisoformat(value) if value else EARLIEST

    @property
    def consent_at(self) -> datetime:
        value = self.attributes.get("consent_updated_at")
        return datetime.fromisoformat(value) if value else self.changed_at

    @property
    def recency(self) -> tuple:
        return (self.changed_at, self.contact_at)

    @property
    def blocks_contact(self) -> bool:
        return self.attributes["outreach_consent"] == "revoked" or self.attributes["deceased_date"] is not None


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
    block_key: str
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
    versions = list(versions)
    top = max(v.recency for v in versions)
    return min((v for v in versions if v.recency == top), key=lambda v: v.content_hash)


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


def _different_person(a: Version, b: Version) -> bool:
    """First name, surname and birth year all differ. Under one ID: a reused ID, or a big correction."""
    return (
        key(a.attributes["last_name"]) != key(b.attributes["last_name"])
        and a.attributes["birth_year"] != b.attributes["birth_year"]
        and not same_first_name(a.attributes["first_name"], b.attributes["first_name"])
    )


def _tie_break(name: str, versions: list[Version]) -> Version:
    """Equally recent versions disagree: pick by a fixed rule, never by arrival."""
    if name == "outreach_consent":  # an answer beats "not yet asked"
        versions = [v for v in versions if v.attributes[name] == "granted"] or versions
    if name == "first_name":  # the full name beats the nickname
        longest = max(len(v.attributes[name]) for v in versions)
        versions = [v for v in versions if len(v.attributes[name]) == longest]
    return min(versions, key=lambda v: (v.source, v.member_id, v.content_hash))


def build(members: list[tuple], versions: list[Version], held: Iterable[str] = ()) -> Golden:
    """Folds every version of one person's records into a golden record.

    `held` lists reasons from outside these versions to block contact.
    """
    latest = newest(versions)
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
        elif name == "outreach_consent":
            top = max((v.consent_at, v.recency) for v in known)
            tied = [v for v in known if (v.consent_at, v.recency) == top]
            chosen = _tie_break(name, tied)
            if any(v.attributes[name] != chosen.attributes[name] for v in tied):
                conflicts.append(name)
        elif name == "deceased_date":
            earliest = min(v.attributes[name] for v in known)
            chosen = _tie_break("", [v for v in known if v.attributes[name] == earliest])
        else:
            if name == "last_contact_at":
                last = max(v.contact_at for v in known)
                known = [v for v in known if v.contact_at == last]
            if name == "phone":  # never pair one person's name with another's number
                known = [v for v in known if not _different_person(v, latest)]
                if not known:
                    fields[name] = None
                    continue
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

    contactable = not held and fields["outreach_consent"] != "revoked" and fields["deceased_date"] is None
    flags = [f"conflict:{name}" for name in conflicts]
    flags += [f"held:{reason}" for reason in sorted(set(held))]
    if any(a.member == b.member and _different_person(a, b) for a, b in combinations(versions, 2)):
        flags.append("identity_mismatch")
    if fields["outreach_consent"] == "revoked":
        revoked_at = max(v.consent_at for v in versions if v.attributes["outreach_consent"] == "revoked")
        if any(v.attributes["outreach_consent"] == "granted" and v.consent_at > revoked_at for v in versions):
            flags.append("newer_grant_needs_approval")  # still blocked until someone approves it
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
        block_key=block_key(newest(v for v in versions if v.member == min(members)).attributes),
        conflicts=conflicts,
    )


def resolve(
    versions: list[Version], blocks: set[str] | None = None, holds: dict[tuple, str] | None = None,
    history: list[Version] | None = None,
) -> tuple[list[Golden], list[tuple]]:
    """Golden records and unclear pairs for whole blocks (all of them by default).

    `versions` may include members outside `blocks`: they aren't rebuilt, but
    their opt-outs still count under rule 4. So do versions given only in
    `history`, which are otherwise ignored.
    """
    holds = holds or {}
    by_member: dict[tuple, list[Version]] = {}
    for v in versions:
        by_member.setdefault(v.member, []).append(v)
    current = {m: newest(vs).attributes for m, vs in by_member.items()}
    if blocks is not None:
        current = {m: a for m, a in current.items() if block_key(a) in blocks}
    groups, review = cluster(current)
    golden = [build(g, [v for m in g for v in by_member[m]], [holds[m] for m in g if m in holds]) for g in groups]

    past: dict[tuple, list[Version]] = {}
    for v in versions if history is None else history:
        past.setdefault(v.member, []).append(v)
    blocked: dict[str, list[Version]] = {}
    for m, vs in past.items():
        if m in holds or any(v.blocks_contact for v in vs):
            for v in vs:
                blocked.setdefault(block_key(v.attributes), []).append(v)
    for g in golden:
        if g.contactable and any(
            compare(mine.attributes, theirs.attributes) == "match"
            for m in g.members for mine in past[m]
            for theirs in blocked.get(block_key(mine.attributes), []) if theirs.member not in g.members
        ):
            g.contactable = False
            g.flags = sorted([*g.flags, "held:matched_a_blocked_person"])
    return golden, review

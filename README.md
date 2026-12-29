# Magnolia Bay ingest and merge

Takes Northstar member exports and recent claims, merges them into one golden record per person, and serves them by API to care managers and outreach agents.

Live: https://magnolia-ingest.onrender.com ([API docs](https://magnolia-ingest.onrender.com/docs), [status page](https://magnolia-ingest.onrender.com/admin)). It runs on a free plan, so the first request after a quiet spell can take about a minute.

## Run it

```bash
docker compose up --build          # API on :8000, with Postgres
ADMIN_API_KEY=local-admin python scripts/upload_exports.py http://localhost:8000 path/to/members_page_*.json path/to/recent_claims.json
curl -H "Authorization: Bearer local-care-manager" "http://localhost:8000/v1/priorities?care_manager=Alvarez%20R."
```

The script needs `pip install -r requirements.txt`. You can also upload files on `/admin`.

Tests need an empty Postgres database, which they wipe:

```bash
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://... pytest
```

To deploy, point a Render Blueprint at this repo and set `DATABASE_URL`. Render generates the API keys.

## API

Send `Authorization: Bearer <key>`. The key fixes both the tenant and the role.

| Endpoint | Purpose | Roles |
|---|---|---|
| `GET /v1/members/{id}` | Look up by any source ID or golden ID | all |
| `POST /v1/members/lookup` | The same, with the ID kept out of the URL | all |
| `GET /v1/members` | Filter by care manager, gap, language, consent, contactable | all |
| `GET /v1/priorities?care_manager=` | One care manager's prioritised list, with reasons | all |
| `GET /v1/care-managers` | Care managers and their counts | all |
| `POST /v1/ingest/members`, `/v1/ingest/claims` | Queue a file, returns 202 and a job ID | admin |
| `GET /v1/jobs/{id}`, `/v1/admin/status`, `/v1/members/{id}/audit`, `/metrics` | Operations | admin |
| `GET /healthz`, `/readyz` | Liveness; database and migrations ready | open |

Agents and admins get routing fields: gaps, risk, care manager, Spanish flag, consent. Only care managers also get names, phone, birth year and claims.

## How it works

`file → job in Postgres → worker → validate → store versions → rebuild golden records → API`

- **Idempotent at three levels.** A job is unique by idempotency key (the file's hash by default). A record version is unique by content. A golden record is a pure function of the stored versions, so replaying a file changes nothing.
- **Order doesn't matter.** Every distinct version is kept, and each merge starts again from all of them. Tests shuffle pages and compare the results.
- **Retries are safe.** One file is one transaction. Failures back off and stop after five tries. A crashed worker's lease expires and another worker takes over.
- **Bad rows** go to a dead-letter table with reasons. If over 20% of a page fails, the page is halted and nothing is applied except opt-outs.

### Merge rules

1. **Same person:** surname, sex, birth year and phone must match, and first names must be equal or a listed nickname pair. A partial match goes to review. Merges can be undone, because source versions are never changed.
2. **Conflicts:** the newest record wins field by field, compared in UTC. A v2 record is dated by `source_updated_at`, a v1 record by its snapshot date. `last_contact_at` breaks ties. Two fields use their own time: the latest contact always wins, and v2 consent is dated by `consent.updated_at`.
3. **Revoked or deceased always wins**, from any source and any age. It still counts if the row was rejected for another reason, or if the records are later split apart.

4. **A newer grant doesn't lift a revocation.** It is flagged for approval.
5. **An unrecognised consent value** holds the person from outreach and goes to review.

### Priority order

Contactable members with an open gap, sorted by:

1. not contacted in the last 7 days
2. number of open gaps that look eligible
3. risk tier
4. longest since last contact

Each result lists its reasons.

### Why this stack

- **Postgres:** unique keys, transactions and row-level security do the hard parts, and the queue commits together with the data.
- **API keys:** the simplest approach that ties a caller to one tenant and role.
- **One container:** the API and worker share it to keep costs down. The queue already allows several workers.

**Tenant isolation** has two layers: every query filters by the key's tenant, and row-level security enforces it again through a role that can't bypass it. The exports carry no tenant ID, so rows are stamped from the uploading key.

## Export v2 cutover

- **Translation.** `validation.from_v2` renames and flattens v2 rows into the v1 shape. Everything after it, including the API, is unchanged. `left_voicemail` becomes `voicemail`, and phones stay 10 digits.
- **Envelope.** Rows are accepted under `records` or `data`. The field map says the envelope didn't change, but the file uses `records` and has no snapshot date.
- **Records already merged.** On start-up, if the merge rules changed, the worker rebuilds every golden record once from the stored versions. New v2 files update records as they arrive.
- **ID mismatches.** All six IDs that appear in both versions have a different name and birth year. Assumption: the ID still means the same member, so the time rule applies. Each one is flagged `identity_mismatch` and sent to review, and one person's phone is never shown with another's name.
- **Reconciliation.** `v2_cutover` in `/v1/admin/status` counts IDs seen in v1 only, in both, and in v2 only.
- **Rollback.** Set `ACCEPT_V2=false` and restart. v2 files are refused and golden records are rebuilt from v1 alone, but opt-outs and deaths learned from v2 still block. Setting it back to `true` restores v2.

## Data issues found

| Issue | Handling |
|---|---|
| 3 people appear under two IDs, with nicknames | Merged: 115 IDs become 112 people |
| 2 of those pairs disagree on care manager and have no contact date | Lowest ID wins, flagged and sent to review. "Granted" beats "not yet asked" |
| 9 members revoked and 3 deceased, one of them both | 11 people blocked, 101 contactable |
| Timestamps mix `Z`, `-05:00` and `-06:00` | Compared in UTC. A time without an offset is rejected |
| Files say snapshot 14 December, brief says 20 December | Priorities use the 20th, because two contacts are later than the 14th |
| 25 of 48 BCS-E gaps fall outside ages 40–74, 9 of them also male | Kept and flagged, ranked lower |
| Many unrelated people share a phone number | Phone alone never links anyone |
| 14 members have "wrong number" as the last outcome | Flagged `phone_needs_check` |
| Claims are FLU and AWV only | Stored and shown. They close no gaps |
| No full birth date or ZIP | See the first assumption |

The exports themselves are not in this repo. Test data is invented.

## Assumptions

- **Match rule.** The plan was exact name and birth date, plus phone or ZIP. The files only have birth year, so I require sex and phone as well, and allow a short nickname list.
- A v1 record has no change time, so it is dated by its snapshot (14 December), as agreed with Aisha.
- Risk tier 4 is the highest risk.
- "Unknown" consent is contactable but flagged. **Wei to confirm** this and the revoked and deceased rules. The v2 rule lets a newer grant lift a revocation; this service is deliberately stricter until Wei decides.
- Data stewards clear review items within two business days.
- The 20% halt and 7-day contact gap are starting points to tune.

## Cut list

- Screens and endpoints to resolve reviews, release blocks or approve a re-grant.
- Per-person logins. Keys are per role, so a care manager can see other panels in their tenant.
- EHR and claims-feed adapters. `source` is already part of every key.
- Scheduled pulls. `app/pull.py` fetches pages at 3 requests a second and honours 429s, but it is tested only against a mock, and the v2 address isn't known yet.
- The emailed daily summary. The status page shows the same facts.
- Deleting old raw files on a schedule.

## Known limits

- `GET /v1/members/{id}` puts a member ID in the URL. The app logs only the route template, but a proxy may log more. Use the POST lookup for real data.
- The free plan sleeps when idle, and the worker sleeps with it. Queued jobs resume on the next request.
- A hold can't be released through the API yet.

## Scaling to 5 million records per tenant

At 50 records a page, a full sweep is 100,000 pages. At 3 requests a second that takes over nine hours, so I would first ask the vendor for a changes-only feed or bulk files.

**Queue.** Split the API and workers into separate services. Store raw files in object storage and put only references on a queue such as SQS or Kafka, partitioned by tenant and a hash of surname and birth year. Records that could merge then land on the same partition, so workers can run in parallel without today's one-merge-at-a-time lock per tenant.

**Backpressure.** Limit queue depth per tenant. Past the limit, the fetcher pauses at its checkpoint and uploads get a 429 with Retry-After. Workers take only what the database can absorb, watching write latency. Per-tenant quotas stop one large tenant starving the rest. Opt-outs and deaths go on a separate priority queue, so a backlog never delays a block.

**Storage.** Partition tables by tenant, load with COPY, and serve reads from replicas. Consent checks stay on the primary, because a lagging replica could show a revoked member as contactable. Old raw versions move to cheaper storage, and very common names need smaller match groups.

**What Postgres gives up.** Writes go to one primary, so throughput is limited by that machine. A table used as a queue adds vacuum load and tops out well below Kafka. Large analytical scans compete with live lookups, so reporting belongs in a warehouse. In return, a merge, its audit entry and its job status commit together, which matters most while the rules are still changing.

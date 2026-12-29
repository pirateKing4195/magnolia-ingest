-- Tables live in their own schema, which Supabase's public Data API does not expose.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mdm_app') THEN
    CREATE ROLE mdm_app NOLOGIN;
  END IF;
END $$;
GRANT mdm_app TO CURRENT_USER;

-- The queue is a table: a job and its results commit in the same database.
CREATE TABLE mdm.ingest_jobs (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       text NOT NULL,
  kind            text NOT NULL CHECK (kind IN ('members', 'claims')),
  source          text NOT NULL,
  idempotency_key text NOT NULL,
  payload_sha256  text NOT NULL,
  payload         jsonb NOT NULL,
  status          text NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'running', 'succeeded', 'halted', 'dead')),
  attempts        int NOT NULL DEFAULT 0,
  run_after       timestamptz NOT NULL DEFAULT now(),
  lease_until     timestamptz,
  counts          jsonb NOT NULL DEFAULT '{}',
  error_type      text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz,
  UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX ingest_jobs_due ON mdm.ingest_jobs (run_after) WHERE status IN ('queued', 'running');

-- Every distinct version of every source record. Golden records are rebuilt from this.
CREATE TABLE mdm.source_records (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id        text NOT NULL,
  source           text NOT NULL,
  source_member_id text NOT NULL,
  content_hash     text NOT NULL,
  event_time       timestamptz,
  snapshot_date    date NOT NULL,
  block_key        text NOT NULL,
  attributes       jsonb NOT NULL,
  first_job_id     uuid NOT NULL,
  first_seen_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, source, source_member_id, content_hash)
);
CREATE INDEX source_records_block ON mdm.source_records (tenant_id, block_key);

CREATE TABLE mdm.golden_members (
  tenant_id            text NOT NULL,
  golden_id            uuid NOT NULL,
  first_name           text NOT NULL,
  last_name            text NOT NULL,
  sex                  text NOT NULL,
  birth_year           int NOT NULL,
  preferred_language   text NOT NULL,
  phone                text,
  care_manager         text,
  care_manager_key     text,
  risk_tier            int NOT NULL,
  open_gaps            text[] NOT NULL,
  last_contact_at      timestamptz,
  last_contact_outcome text,
  outreach_consent     text NOT NULL,
  deceased_date        date,
  contactable          boolean NOT NULL,
  flags                text[] NOT NULL,
  state_hash           text NOT NULL,
  updated_at           timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, golden_id),
  CHECK (NOT contactable OR (outreach_consent <> 'revoked' AND deceased_date IS NULL))
);
CREATE INDEX golden_by_manager ON mdm.golden_members (tenant_id, care_manager_key, golden_id);

-- Which source IDs belong to which golden record.
CREATE TABLE mdm.member_links (
  tenant_id        text NOT NULL,
  source           text NOT NULL,
  source_member_id text NOT NULL,
  golden_id        uuid NOT NULL,
  rule             text NOT NULL,
  PRIMARY KEY (tenant_id, source, source_member_id)
);
CREATE INDEX links_by_golden ON mdm.member_links (tenant_id, golden_id);
CREATE INDEX links_by_id ON mdm.member_links (tenant_id, source_member_id);

-- Append-only: one row each time a golden record changes.
CREATE TABLE mdm.merge_audit (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id         text NOT NULL,
  golden_id         uuid NOT NULL,
  job_id            uuid NOT NULL,
  action            text NOT NULL CHECK (action IN ('built', 'retired')),
  rule              text,
  source_record_ids bigint[] NOT NULL,
  field_sources     jsonb NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_by_golden ON mdm.merge_audit (tenant_id, golden_id, id);

CREATE TABLE mdm.review_items (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id   text NOT NULL,
  kind        text NOT NULL,
  subject     text NOT NULL,
  block_key   text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, kind, subject)
);

CREATE TABLE mdm.claims (
  tenant_id        text NOT NULL,
  source           text NOT NULL,
  source_member_id text NOT NULL,
  code             text NOT NULL,
  service_date     date NOT NULL,
  received_date    date NOT NULL,
  note             text,
  first_job_id     uuid NOT NULL,
  PRIMARY KEY (tenant_id, source, source_member_id, code, service_date)
);

-- Dead-letter store. A replayed bad row is the same row, so it is stored once.
CREATE TABLE mdm.rejected_records (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id      text NOT NULL,
  kind           text NOT NULL,
  source         text NOT NULL,
  payload_sha256 text NOT NULL,
  payload        jsonb NOT NULL,
  reasons        text[] NOT NULL,
  first_job_id   uuid NOT NULL,
  row_number     int NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, kind, source, payload_sha256)
);

-- Tenant isolation, enforced by the database as well as by every query.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['ingest_jobs', 'source_records', 'golden_members', 'member_links',
                           'merge_audit', 'review_items', 'claims', 'rejected_records']
  LOOP
    EXECUTE format('ALTER TABLE mdm.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY tenant_only ON mdm.%I TO mdm_app'
      ' USING (tenant_id = current_setting(''app.tenant_id'', true))'
      ' WITH CHECK (tenant_id = current_setting(''app.tenant_id'', true))', t);
  END LOOP;
END $$;
GRANT USAGE ON SCHEMA mdm TO mdm_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA mdm TO mdm_app;
REVOKE UPDATE, DELETE ON mdm.merge_audit FROM mdm_app;
REVOKE ALL ON mdm.schema_migrations FROM mdm_app;

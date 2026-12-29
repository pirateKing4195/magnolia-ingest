-- An opt-out or death seen in a row that was rejected for some other reason.
-- The row can't be merged, but the person must still not be contacted.
CREATE TABLE mdm.holds (
  tenant_id        text NOT NULL,
  source           text NOT NULL,
  source_member_id text NOT NULL,
  first_job_id     uuid NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, source, source_member_id)
);
ALTER TABLE mdm.holds ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON mdm.holds TO mdm_app
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT ON mdm.holds TO mdm_app;

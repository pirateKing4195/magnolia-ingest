ALTER TABLE mdm.holds ADD COLUMN reason text NOT NULL DEFAULT 'opt_out_in_rejected_row';

-- Which merge rules each tenant's golden records were last built with.
-- When the rules change, the worker rebuilds them from the stored versions.
CREATE TABLE mdm.rule_state (
  tenant_id      text PRIMARY KEY,
  rules          text NOT NULL,
  golden_changed int NOT NULL,
  rebuilt_at     timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE mdm.rule_state ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON mdm.rule_state TO mdm_app
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE ON mdm.rule_state TO mdm_app;
GRANT UPDATE ON mdm.holds TO mdm_app;

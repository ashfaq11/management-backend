-- Memberships bought before the app was used: entered by hand with the sessions already taken.
ALTER TABLE customer_plans ADD COLUMN IF NOT EXISTS imported BOOLEAN NOT NULL DEFAULT false;
COMMENT ON COLUMN customer_plans.imported IS 'Entered from old records (bought before using the app); created_at is the purchase date.';
CREATE TABLE IF NOT EXISTS plan_past_usage (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  plan_id BIGINT NOT NULL REFERENCES customer_plans(id) ON DELETE CASCADE,
  spa_id BIGINT NOT NULL REFERENCES spas(id),
  used_on DATE NOT NULL,
  amount NUMERIC(12,2) NOT NULL CHECK (amount > 0),
  note TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS plan_past_usage_plan_idx ON plan_past_usage (plan_id);
COMMENT ON TABLE plan_past_usage IS 'Sessions taken on a membership before it was entered in the app (no appointment row).';
COMMENT ON COLUMN plan_past_usage.amount IS 'Hours (or rupees) used in that session, in the plan''s unit.';

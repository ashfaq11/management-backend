-- Request-level idempotency for money-changing operations. The response is committed atomically
-- with the payment, refund or invoice so retries cannot duplicate a financial mutation.
CREATE TABLE api_idempotency_keys (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  spa_id BIGINT NOT NULL REFERENCES spas(id),
  user_id BIGINT NOT NULL REFERENCES users(id),
  endpoint TEXT NOT NULL CHECK (length(endpoint) BETWEEN 1 AND 160),
  idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
  request_hash CHAR(64) NOT NULL,
  response JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '7 days'),
  CONSTRAINT api_idempotency_scope_key UNIQUE (spa_id,user_id,endpoint,idempotency_key)
);
CREATE INDEX api_idempotency_expiry_idx ON api_idempotency_keys(expires_at);
COMMENT ON TABLE api_idempotency_keys IS 'Seven-day idempotency cache for financial API mutations; response and financial write commit in the same transaction.';
COMMENT ON COLUMN api_idempotency_keys.request_hash IS 'SHA-256 of the canonical request body; a key cannot be reused for a different payload.';
COMMENT ON COLUMN api_idempotency_keys.response IS 'Successful JSON response replayed for an identical retry.';

COMMENT ON COLUMN api_idempotency_keys.id IS 'Surrogate primary key for the idempotency record.';
COMMENT ON COLUMN api_idempotency_keys.spa_id IS 'Spa tenant scope; idempotency keys are isolated between spas.';
COMMENT ON COLUMN api_idempotency_keys.user_id IS 'Authenticated user scope for the submitted mutation.';
COMMENT ON COLUMN api_idempotency_keys.endpoint IS 'HTTP operation scope, including the resource identifier where applicable.';
COMMENT ON COLUMN api_idempotency_keys.idempotency_key IS 'Client-generated retry token supplied in the Idempotency-Key header.';
COMMENT ON COLUMN api_idempotency_keys.created_at IS 'Time at which the first request using this key was accepted.';
COMMENT ON COLUMN api_idempotency_keys.expires_at IS 'After this timestamp the key may be safely reused.';

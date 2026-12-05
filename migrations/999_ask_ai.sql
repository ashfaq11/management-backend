-- One Gemini key per business. The key is never returned by the API.
CREATE TABLE spa_ai_settings (
  spa_id BIGINT PRIMARY KEY REFERENCES spas(id) ON DELETE CASCADE,
  gemini_api_key TEXT NOT NULL CHECK (length(btrim(gemini_api_key)) BETWEEN 1 AND 200),
  updated_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

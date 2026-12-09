-- Brute-force protection for sign-in and an idle timeout for sessions.
CREATE TABLE login_throttle (
  throttle_key TEXT PRIMARY KEY CHECK (length(throttle_key) BETWEEN 1 AND 200),
  failures INTEGER NOT NULL DEFAULT 0 CHECK (failures >= 0),
  window_started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  locked_until TIMESTAMPTZ
);
CREATE INDEX login_throttle_window_idx ON login_throttle (window_started_at);
COMMENT ON TABLE login_throttle IS 'Failed sign-in counters per username ("u:<name>") and per client address ("ip:<addr>"); a key is locked for a while after too many failures in a window.';
COMMENT ON COLUMN login_throttle.throttle_key IS 'What is being throttled: u:<lower-case username> or ip:<client address>.';
COMMENT ON COLUMN login_throttle.failures IS 'Failed attempts counted since window_started_at.';
COMMENT ON COLUMN login_throttle.window_started_at IS 'Start of the current counting window; the counter restarts once the window has passed.';
COMMENT ON COLUMN login_throttle.locked_until IS 'While in the future, further sign-in attempts for this key are refused with 429.';

ALTER TABLE sessions ADD COLUMN last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now();
COMMENT ON COLUMN sessions.last_seen_at IS 'Last request made with this session (updated at most once a minute); a session idle for too long is rejected.';

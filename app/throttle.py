"""Brute-force protection backed by the database, so it holds across several API processes and restarts.

Counters are written on their own connection: a failed sign-in answers 401, which rolls back the request's
transaction, and the counter must survive that."""
import math

from fastapi import HTTPException

WINDOW_SECONDS = 15 * 60
LOCK_SECONDS = 15 * 60
# (key prefix, failures allowed per window). A username is limited per client address first, so a stranger cannot lock
# the real owner out from elsewhere; the looser per-username and per-address caps stop distributed guessing.
LIMITS = {"ui": 5, "u": 25, "ip": 40, "pw": 5}


def keys_for(username: str, ip: str) -> dict[str, str]:
    name = (username or "").strip().lower()[:80]
    return {"ui": f"ui:{name}|{ip}", "u": f"u:{name}", "ip": f"ip:{ip}"}


def check(db, keys: dict[str, str]) -> None:
    """Raise 429 while any of the keys is locked."""
    row = db.one("""SELECT max(EXTRACT(EPOCH FROM locked_until - now())) AS wait FROM login_throttle
                    WHERE throttle_key = ANY(%s) AND locked_until > now()""", (list(keys.values()),))
    if row and row["wait"]:
        wait = max(1, math.ceil(row["wait"]))
        raise HTTPException(429, f"Too many failed attempts. Try again in {math.ceil(wait / 60)} minute(s).",
                            headers={"Retry-After": str(wait)})


def record_failure(db, keys: dict[str, str]) -> None:
    with db.autonomous() as t:
        for kind, key in keys.items():
            row = t.one(
                """INSERT INTO login_throttle(throttle_key, failures, window_started_at) VALUES (%s, 1, now())
                   ON CONFLICT (throttle_key) DO UPDATE SET
                     failures = CASE WHEN login_throttle.window_started_at < now() - make_interval(secs => %s)
                                     THEN 1 ELSE login_throttle.failures + 1 END,
                     window_started_at = CASE WHEN login_throttle.window_started_at < now() - make_interval(secs => %s)
                                     THEN now() ELSE login_throttle.window_started_at END
                   RETURNING failures""", (key, WINDOW_SECONDS, WINDOW_SECONDS))
            if row["failures"] >= LIMITS[kind]:
                t.run("UPDATE login_throttle SET locked_until = now() + make_interval(secs => %s) WHERE throttle_key=%s",
                      (LOCK_SECONDS, key))


def record_success(db, keys: dict[str, str]) -> None:
    """A good password clears the username counters (the address-wide counter keeps counting)."""
    with db.autonomous() as t:
        t.run("DELETE FROM login_throttle WHERE throttle_key = ANY(%s)", ([keys["ui"], keys["u"]],))


def hit(db, key: str, limit: int, window_seconds: int = 3600) -> None:
    """Count one use of an action (for example public sign-up) and raise 429 past `limit` in the window."""
    with db.autonomous() as t:
        row = t.one(
            """INSERT INTO login_throttle(throttle_key, failures, window_started_at) VALUES (%s, 1, now())
               ON CONFLICT (throttle_key) DO UPDATE SET
                 failures = CASE WHEN login_throttle.window_started_at < now() - make_interval(secs => %s)
                                 THEN 1 ELSE login_throttle.failures + 1 END,
                 window_started_at = CASE WHEN login_throttle.window_started_at < now() - make_interval(secs => %s)
                                 THEN now() ELSE login_throttle.window_started_at END
               RETURNING failures""", (key, window_seconds, window_seconds))
    if row["failures"] > limit:
        raise HTTPException(429, "Too many requests. Please try again later.", headers={"Retry-After": str(window_seconds)})

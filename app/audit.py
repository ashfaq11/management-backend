"""Audit log: a pure ASGI middleware that records every successful change (POST/PUT/PATCH/DELETE under /api).

It reads the caller that `current_user` stored in scope state, so it never re-checks tokens. Bodies are kept with
secrets removed. Mutations and their audit rows commit in one request-scoped database transaction."""
import json
import logging
import re


log = logging.getLogger("spa.audit")
SECRET = re.compile(r"pass|token|secret", re.I)
SKIP = {"/api/auth/logout"}
# These financial ledger mutations are audited by PostgreSQL triggers in the same transaction.
TRANSACTIONAL_AUDIT = re.compile(
    r"^/api/(?:payments(?:/\d+/refunds)?|pos/checkout|expenses(?:/\d+)?|"
    r"customers/\d+/plans/\d+/topup)$"
)

ENTITY = {
    "appointments": "appointment", "customers": "customer", "therapists": "therapist", "services": "service",
    "users": "user", "spas": "spa", "payments": "payment", "refunds": "refund", "expenses": "expense",
    "recurring": "regular expense", "bonuses": "extra incentive", "plans": "plan", "plan-packages": "plan package",
    "plan-topups": "top-up", "topup": "top-up", "shifts": "shift", "shift-assignments": "shift assignment",
    "onboarding": "customer (onboarding)", "status": "status", "paid": "payment status", "assign": "plan",
    "logo": "logo", "settings": "settings", "password": "password", "auth": "login",
}


# path resource -> table, to snapshot the row before an edit so the log can show "old -> new"
TABLES = {"appointments": "appointments", "customers": "customers", "therapists": "therapists", "services": "services",
          "users": "users", "plans": "customer_plans", "plan-packages": "plan_packages", "shifts": "shifts",
          "expenses": "expenses", "recurring": "recurring_expenses", "payments": "payments", "spas": "spas",
          "deductions": "therapist_deductions", "absences": "therapist_absences"}
BEFORE_SKIP = {"id", "spa_id", "created_at", "updated_at", "password_hash", "logo"}


def target_of(path: str):
    segs = path.split("/")[2:]
    hit = None
    for i in range(len(segs) - 1):
        if segs[i] in TABLES and segs[i + 1].isdigit():
            hit = (TABLES[segs[i]], int(segs[i + 1]))
    return hit


def _plain(v):
    return None if v is None else str(v)[:200]


def action_for(method: str, path: str) -> str:
    parts = [p for p in path.split("/")[2:] if p and not p.isdigit()]
    if path.startswith("/api/auth/login"):
        return "Sign in"
    noun = ENTITY.get(parts[-1], parts[-1].replace("-", " ")) if parts else "record"
    verb = {"POST": "Add", "PUT": "Edit", "PATCH": "Change", "DELETE": "Delete"}.get(method, method)
    if parts and parts[-1] in ("status", "paid", "password"):
        verb = "Change"
    if parts and parts[-1] == "refunds":
        verb = "Refund"
        noun = "payment"
    if parts and parts[-1] in ("assign", "topup"):
        verb = "Assign" if parts[-1] == "assign" else "Top up"
        noun = "plan"
    return f"{verb} {noun}"


def clean(v):
    if isinstance(v, dict):
        return {k: ("***" if SECRET.search(k) else clean(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [clean(x) for x in v[:50]]
    return v


class _RollbackRequest(Exception):
    """Roll back writes when the route returns a non-success HTTP response."""


class AuditMiddleware:
    def __init__(self, app, db):
        self.app, self.db = app, db

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH", "DELETE") \
                or not scope["path"].startswith("/api/") or scope["path"] in SKIP \
                or (scope["method"] == "POST" and TRANSACTIONAL_AUDIT.fullmatch(scope["path"])):
            return await self.app(scope, receive, send)

        chunks, status, messages = [], {"code": 0}, []

        async def rec():
            msg = await receive()
            if msg["type"] == "http.request" and sum(map(len, chunks)) < 20000:
                chunks.append(msg.get("body", b""))
            return msg

        async def snd(msg):
            if msg["type"] == "http.response.start":
                status["code"] = msg["status"]
            # Do not expose a success response until its audit row commits.
            messages.append(msg)

        try:
            with self.db.request_tx():
                before = None
                tgt = target_of(scope["path"]) if scope["method"] in ("PUT", "PATCH", "DELETE") else None
                if tgt:
                    try:
                        before = self.db.one(f"SELECT * FROM {tgt[0]} WHERE id=%s", (tgt[1],))
                    except Exception:  # noqa: BLE001 - a missing snapshot must not block a valid mutation
                        before = None

                await self.app(scope, rec, snd)
                if not (200 <= status["code"] < 300):
                    raise _RollbackRequest()

                user = (scope.get("state") or {}).get("audit_user")
                body = b"".join(chunks)
                details = None
                ctype = dict(scope.get("headers") or []).get(b"content-type", b"")
                if body and b"json" in ctype:
                    try:
                        details = clean(json.loads(body))
                    except ValueError:
                        details = None
                elif body:
                    details = {"upload": f"{len(body)} bytes"}

                if before:
                    if scope["method"] == "DELETE":
                        details = {**(details or {}), "_removed": {
                            k: _plain(v) for k, v in before.items()
                            if k not in BEFORE_SKIP and v not in (None, "")
                        }}
                    elif isinstance(details, dict):
                        changes = {
                            k: [_plain(before[k]), _plain(v)]
                            for k, v in details.items()
                            if k in before and k not in BEFORE_SKIP
                            and not isinstance(v, (dict, list))
                            and _plain(before[k]) != _plain(v)
                            and not (before[k] is not None and v is not None and _num_eq(before[k], v))
                        }
                        if changes:
                            details["_changes"] = changes

                if scope["path"].startswith("/api/auth/login") and isinstance(details, dict):
                    user = user or {"username": details.get("username")}
                client = scope.get("client") or ("", 0)
                row = (
                    user.get("spa") if user else None,
                    user.get("id") if user else None,
                    user.get("username") if user else None,
                    user.get("role") if user else None,
                    action_for(scope["method"], scope["path"]),
                    scope["method"], scope["path"], status["code"],
                    json.dumps(details, default=str) if details is not None else None,
                    _ip(scope, client),
                )
                self.db.run(
                    """INSERT INTO audit_log(spa_id,user_id,username,role,action,method,path,status,details,ip)
                       VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", row
                )
        except _RollbackRequest:
            # The route returned 4xx/5xx: discard any partial database writes.
            pass
        except Exception:  # noqa: BLE001 - a successful mutation must never be returned without its audit row
            log.exception("request transaction or audit write failed; mutation rolled back")
            messages = [
                {"type": "http.response.start", "status": 503,
                 "headers": [(b"content-type", b"application/json")]},
                {"type": "http.response.body",
                 "body": b'{"detail":"The change could not be safely recorded. No changes were committed; please retry."}'},
            ]

        for msg in messages:
            await send(msg)


def _ip(scope, client):
    for k, v in scope.get("headers") or []:
        if k == b"x-forwarded-for":
            return v.decode(errors="ignore").split(",")[0].strip()
    return client[0]


def _num_eq(a, b):
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a)[:10] == str(b)[:10] and len(str(b)) == 10  # a date given as YYYY-MM-DD

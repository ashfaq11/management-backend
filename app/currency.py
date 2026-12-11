"""The currency the current business shows amounts in (display only; amounts are never converted).

A small ASGI middleware looks up the caller's business currency once per request and puts it in a
context variable, so PDF builders and messages can call sym() without every route passing it along.
"""
import contextvars
import time

from .security import fingerprint

SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "AED": "AED ", "SAR": "SAR ",
           "SGD": "S$", "AUD": "A$", "CAD": "C$"}
_code = contextvars.ContextVar("currency", default="INR")
_extra = contextvars.ContextVar("spa_settings", default={})
_version = [0]  # bumped when a business changes its currency, so cached lookups refresh at once


def changed():
    _version[0] += 1


def code() -> str:
    return _code.get()


def sym() -> str:
    return SYMBOLS.get(_code.get(), "₹")


def tz() -> str:
    return _extra.get().get("timezone") or "Asia/Kolkata"


def tax_label() -> str:
    return _extra.get().get("tax_label") or "Tax"


def money(v) -> str:
    return sym() + "{:,.2f}".format(float(v or 0))


class CurrencyMiddleware:
    """Sets the currency for authenticated /api/ requests (cached briefly per session and chosen business)."""
    TTL = 60

    def __init__(self, app, db):
        self.app, self.db, self.cache = app, db, {}

    def _lookup(self, token: str, spa_header: str | None) -> str:
        key = (fingerprint(token), spa_header)
        hit = self.cache.get(key)
        if hit and hit[1] > time.monotonic() and hit[2] == _version[0]:
            return hit[0]
        row = self.db.one("""SELECT u.role, p.currency, p.timezone, p.tax_label FROM sessions s JOIN users u ON u.id=s.user_id
                             LEFT JOIN spas p ON p.id=u.spa_id
                             WHERE s.token_hash=%s AND s.expires_at > now()""", (key[0],))
        if row and row["role"] == "superadmin":
            row = self.db.one("SELECT currency, timezone, tax_label FROM spas WHERE id=%s",
                              (int(spa_header),)) if spa_header and spa_header.isdigit() else None
        cur = (row or {}).get("currency") or "INR"
        extra = {"timezone": (row or {}).get("timezone"), "tax_label": (row or {}).get("tax_label")}
        if len(self.cache) > 5000:
            self.cache.clear()
        self.cache[key] = ((cur, extra), time.monotonic() + self.TTL, _version[0])
        return cur, extra

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            return await self.app(scope, receive, send)
        from starlette.concurrency import run_in_threadpool
        try:
            cur, extra = await run_in_threadpool(self._lookup, token, headers.get("x-spa-id"))
        except Exception:
            cur, extra = "INR", {}
        reset, reset2 = _code.set(cur), _extra.set(extra)
        try:
            await self.app(scope, receive, send)
        finally:
            _code.reset(reset)
            _extra.reset(reset2)

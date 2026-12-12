"""deps routes."""
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from .. import security


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db

    def current_user(request: Request, authorization: str = Header(default=""), x_spa_id: Optional[int] = Header(default=None)):
        """The caller, with `spa` = the spa they are working in: their own for admin/staff; for a superadmin the
        one chosen with the X-Spa-Id header (None when none is chosen). A deactivated spa signs its users out."""
        tok = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        u = db.one("""SELECT u.id,u.username,u.role,u.spa_id,p.name AS spa_name, p.currency, p.timezone, p.phone_code, p.tax_label, p.default_tax_rate, p.date_format, p.plan_end, p.is_trial,
                             (p.plan_end IS NOT NULL AND p.plan_end < CURRENT_DATE) AS spa_expired FROM sessions s
                      JOIN users u ON u.id=s.user_id LEFT JOIN spas p ON p.id=u.spa_id
                      WHERE s.token_hash=%s AND s.expires_at>now() AND u.is_active
                        AND s.last_seen_at > now() - make_interval(mins => %s)
                        AND (u.spa_id IS NULL OR p.is_active)""",
                   (security.fingerprint(tok), security.idle_minutes())) if tok else None
        if not u:
            raise HTTPException(401, "Not authenticated")
        # sliding idle timeout: note activity, at most once a minute per session
        db.run("UPDATE sessions SET last_seen_at=now() WHERE token_hash=%s AND last_seen_at < now() - interval '1 minute'",
               (security.fingerprint(tok),))
        u["spa"] = u["spa_id"]
        if u["role"] == "superadmin" and x_spa_id is not None:
            p = db.one("SELECT id,name,currency,timezone,phone_code,tax_label,default_tax_rate,date_format FROM spas WHERE id=%s", (x_spa_id,))
            if not p:
                raise HTTPException(404, "Business not found")
            u["spa"], u["spa_name"] = p["id"], p["name"]
            u.update({k: p[k] for k in ("currency", "timezone", "phone_code", "tax_label", "default_tax_rate", "date_format")})
        request.state.audit_user = {k: u.get(k) for k in ("id", "username", "role", "spa")}
        return u

    def member(u=Depends(current_user)):
        """Anyone working inside one spa (a superadmin must pick one first). An expired spa's users get 402."""
        if u["spa"] is None:
            raise HTTPException(400, "Choose a business first")
        if u["role"] != "superadmin" and u.get("spa_expired"):
            raise HTTPException(402, "Your subscription has ended. Please renew to continue.")
        return u

    def admin(u=Depends(member)):
        if u["role"] not in ("admin", "superadmin"):
            raise HTTPException(403, "Admin only")
        return u

    def superadmin(u=Depends(current_user)):
        if u["role"] != "superadmin":
            raise HTTPException(403, "Superadmin only")
        return u

    def payment_due(t, appointment: dict, spa: int) -> float:
        prepaid = t.one("SELECT covered FROM plan_redemptions WHERE appointment_id=%s AND spa_id=%s AND reversed_at IS NULL",
                        (appointment["id"], spa))
        paid = t.one("""SELECT COALESCE(SUM(p.amount-COALESCE((SELECT SUM(r.amount) FROM payment_refunds r
                              WHERE r.payment_id=p.id AND r.spa_id=p.spa_id),0)),0) AS total
                         FROM payments p WHERE p.appointment_id=%s AND p.spa_id=%s""",
                     (appointment["id"], spa))["total"]
        covered = float(appointment["price"]) if prepaid and prepaid["covered"] is None else float(prepaid["covered"]) if prepaid else 0.0
        gross = float(appointment["price"]) + float(appointment.get("tax_amount") or 0) - float(appointment.get("waived_amount") or 0)
        return max(round(gross-covered-float(paid), 2), 0.0)

    ctx.admin = admin
    ctx.current_user = current_user
    ctx.member = member
    ctx.payment_due = payment_due
    ctx.superadmin = superadmin
    return router

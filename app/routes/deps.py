"""deps routes."""
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from .. import security


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db

    def current_user(request: Request, authorization: str = Header(default=""), x_management_id: Optional[int] = Header(default=None)):
        """The caller, with `management` = the management they are working in: their own for admin/staff; for a superadmin the
        one chosen with the X-Management-Id header (None when none is chosen). A deactivated management signs its users out."""
        tok = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        u = db.one("""SELECT u.id,u.username,u.role,u.management_id,p.name AS management_name, p.plan_end, p.is_trial,
                             (p.plan_end IS NOT NULL AND p.plan_end < CURRENT_DATE) AS management_expired FROM sessions s
                      JOIN users u ON u.id=s.user_id LEFT JOIN managements p ON p.id=u.management_id
                      WHERE s.token_hash=%s AND s.expires_at>now() AND u.is_active
                        AND s.last_seen_at > now() - make_interval(mins => %s)
                        AND (u.management_id IS NULL OR p.is_active)""",
                   (security.fingerprint(tok), security.idle_minutes())) if tok else None
        if not u:
            raise HTTPException(401, "Not authenticated")
        # sliding idle timeout: note activity, at most once a minute per session
        db.run("UPDATE sessions SET last_seen_at=now() WHERE token_hash=%s AND last_seen_at < now() - interval '1 minute'",
               (security.fingerprint(tok),))
        u["management"] = u["management_id"]
        if u["role"] == "superadmin" and x_management_id is not None:
            p = db.one("SELECT id,name FROM managements WHERE id=%s", (x_management_id,))
            if not p:
                raise HTTPException(404, "Business not found")
            u["management"], u["management_name"] = p["id"], p["name"]
        request.state.audit_user = {k: u.get(k) for k in ("id", "username", "role", "management")}
        return u

    def member(u=Depends(current_user)):
        """Anyone working inside one management (a superadmin must pick one first). An expired management's users get 402."""
        if u["management"] is None:
            raise HTTPException(400, "Choose a business first")
        if u["role"] != "superadmin" and u.get("management_expired"):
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

    def payment_due(t, appointment: dict, management: int) -> float:
        prepaid = t.one("SELECT covered FROM plan_redemptions WHERE appointment_id=%s AND management_id=%s AND reversed_at IS NULL",
                        (appointment["id"], management))
        paid = t.one("""SELECT COALESCE(SUM(p.amount-COALESCE((SELECT SUM(r.amount) FROM payment_refunds r
                              WHERE r.payment_id=p.id AND r.management_id=p.management_id),0)),0) AS total
                         FROM payments p WHERE p.appointment_id=%s AND p.management_id=%s""",
                     (appointment["id"], management))["total"]
        covered = float(appointment["price"]) if prepaid and prepaid["covered"] is None else float(prepaid["covered"]) if prepaid else 0.0
        gross = float(appointment["price"]) + float(appointment.get("tax_amount") or 0)
        return max(round(gross-covered-float(paid), 2), 0.0)

    ctx.admin = admin
    ctx.current_user = current_user
    ctx.member = member
    ctx.payment_due = payment_due
    ctx.superadmin = superadmin
    return router

"""Management (tenant) routes."""
import datetime as dt
import json
import re

from fastapi import APIRouter, Depends, HTTPException
from psycopg import errors as pgerr

from .. import security
from ..schemas import (
    PROFILE,
    ManagementCreate,
    ManagementLogoUpdate,
    ManagementProfile,
    ManagementReceiptDetailsUpdate,
    ManagementUpdate,
    profile_values,
)


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    current_user = ctx.current_user
    member = ctx.member
    superadmin = ctx.superadmin

    @router.get("/api/managements")
    def managements(u=Depends(current_user)):
        """Superadmin: every management with its people and this month's revenue. Others: just their own management."""
        sql = """SELECT p.id, p.name, p.is_active, p.created_at, p.plan_start, p.plan_end, p.is_trial, p.contact_phone,
                        p.contact_email, p.address, p.city, p.pincode, p.rooms, p.therapist_count, p.license_number, p.gstin,
                        p.owner_name, p.owner_phone, p.manager_name, p.manager_phone,
                        (p.plan_end IS NOT NULL AND p.plan_end < CURRENT_DATE) AS expired,
                        (SELECT COUNT(*) FROM users x WHERE x.management_id=p.id AND x.role='admin' AND x.is_active) AS admins,
                        (SELECT COUNT(*) FROM users x WHERE x.management_id=p.id AND x.role='staff' AND x.is_active) AS staff,
                        (SELECT COUNT(*) FROM customers c WHERE c.management_id=p.id) AS customers,
                        (SELECT COALESCE(SUM(a.price),0) FROM appointments a WHERE a.management_id=p.id AND a.status='completed'
                           AND a.start_at >= date_trunc('month', localtimestamp)) AS revenue_this_month
                 FROM managements p"""
        if u["role"] != "superadmin":
            return db.all(sql + " WHERE p.id=%s", (u["management_id"],))
        return db.all(sql + " ORDER BY lower(p.name)")

    @router.post("/api/managements", status_code=201)
    def add_management(b: ManagementCreate, _=Depends(superadmin)):
        with db.tx() as t:
            try:
                sid = t.insert(f"""INSERT INTO managements(name, plan_start, plan_end, is_trial, {",".join(PROFILE)})
                                  VALUES(%s,%s,%s,%s,{",".join(["%s"] * len(PROFILE))})""",
                               (b.name.strip(), b.plan_start or dt.date.today(), b.plan_end, b.is_trial, *profile_values(b)))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "A business with this name already exists")
            try:
                uid = t.insert("INSERT INTO users(username,password_hash,role,management_id) VALUES(%s,%s,'admin',%s)",
                               (b.admin_username.strip(), security.hash_password(b.admin_password), sid))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "Username taken")
        return {"id": sid, "admin_id": uid}

    @router.put("/api/managements/{sid}")
    def edit_management(sid: int, b: ManagementUpdate, _=Depends(superadmin)):
        with db.tx() as t:
            try:
                if b.plan_start and b.plan_end and b.plan_end < b.plan_start:
                    raise HTTPException(422, "End date must be after the start date")
                if not t.run("""UPDATE managements SET name=%s, is_active=%s, plan_start=%s, plan_end=%s, is_trial=%s WHERE id=%s""",
                             (b.name.strip(), b.is_active, b.plan_start, b.plan_end, b.is_trial, sid)):
                    raise HTTPException(404, "Business not found")
            except pgerr.UniqueViolation:
                raise HTTPException(409, "A business with this name already exists")
            if not b.is_active:
                t.run("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE management_id=%s)", (sid,))
        return {"id": sid}

    @router.get("/api/management/logo")
    def get_management_logo(u=Depends(member)):
        row = db.one("SELECT logo_data_url FROM managements WHERE id=%s", (u["management"],))
        if not row:
            raise HTTPException(404, "Business not found")
        return {"logo_data_url": row["logo_data_url"]}

    @router.put("/api/management/logo")
    def set_management_logo(b: ManagementLogoUpdate, u=Depends(admin)):
        value = b.logo_data_url
        if value is not None and not re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}", value):
            raise HTTPException(422, "Logo must be a PNG, JPEG or WebP image")
        if not db.run("UPDATE managements SET logo_data_url=%s WHERE id=%s", (value, u["management"])):
            raise HTTPException(404, "Business not found")
        return {"logo_data_url": value}

    @router.get("/api/management/profile")
    def get_management_profile(u=Depends(member)):
        row = db.one(f"SELECT name, {','.join(PROFILE)} FROM managements WHERE id=%s", (u["management"],))
        if not row:
            raise HTTPException(404, "Business not found")
        row["complete"] = all(row.get(k) not in (None, "") for k in ("contact_phone", "address", "rooms", "therapist_count", "owner_name", "owner_phone"))
        return row

    @router.get("/api/management/templates")
    def get_templates(u=Depends(member)):
        r = db.one("SELECT wa_templates FROM managements WHERE id=%s", (u["management"],))
        t = (r or {}).get("wa_templates") or {}
        return json.loads(t) if isinstance(t, str) else t

    @router.put("/api/management/templates")
    def set_templates(b: dict[str, str], u=Depends(admin)):
        keep = {k: v.strip()[:1000] for k, v in b.items() if k in ("reminder", "receipt", "topup", "renew", "hello") and v and v.strip()}
        db.run("UPDATE managements SET wa_templates=%s::jsonb WHERE id=%s", (json.dumps(keep), u["management"]))
        return keep

    @router.put("/api/management/profile")
    def set_management_profile(b: ManagementProfile, u=Depends(admin)):
        """Admin (or superadmin inside a management): the management's audit details."""
        db.run(f"UPDATE managements SET {', '.join(k + '=%s' for k in PROFILE)} WHERE id=%s", (*profile_values(b), u["management"]))
        return get_management_profile(u)

    @router.get("/api/management/receipt-details")
    def get_management_receipt_details(u=Depends(member)):
        row = db.one("SELECT address FROM managements WHERE id=%s", (u["management"],))
        if not row:
            raise HTTPException(404, "Business not found")
        return {"address": row["address"]}

    @router.put("/api/management/receipt-details")
    def set_management_receipt_details(b: ManagementReceiptDetailsUpdate, u=Depends(admin)):
        address = (b.address or "").strip() or None
        if not db.run("UPDATE managements SET address=%s WHERE id=%s", (address, u["management"])):
            raise HTTPException(404, "Business not found")
        return {"address": address}

    return router

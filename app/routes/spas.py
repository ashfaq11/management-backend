"""spas routes."""
import datetime as dt
import json
import re
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from psycopg import errors as pgerr

from .. import currency, security
from ..schemas import (
    PROFILE,
    CurrencyIn,
    SpaCreate,
    SpaLogoUpdate,
    SpaProfile,
    SpaReceiptDetailsUpdate,
    SpaSettingsIn,
    SpaUpdate,
    profile_values,
)


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    current_user = ctx.current_user
    member = ctx.member
    superadmin = ctx.superadmin

    @router.get("/api/spas")
    def spas(u=Depends(current_user)):
        """Superadmin: every spa with its people and this month's revenue. Others: just their own spa."""
        sql = """SELECT p.id, p.name, p.is_active, p.created_at, p.plan_start, p.plan_end, p.is_trial, p.contact_phone,
                        p.contact_email, p.address, p.city, p.pincode, p.rooms, p.therapist_count, p.license_number, p.gstin, p.currency,
                        p.owner_name, p.owner_phone, p.manager_name, p.manager_phone,
                        (p.plan_end IS NOT NULL AND p.plan_end < CURRENT_DATE) AS expired,
                        (SELECT COUNT(*) FROM users x WHERE x.spa_id=p.id AND x.role='admin' AND x.is_active) AS admins,
                        (SELECT COUNT(*) FROM users x WHERE x.spa_id=p.id AND x.role='staff' AND x.is_active) AS staff,
                        (SELECT COUNT(*) FROM customers c WHERE c.spa_id=p.id) AS customers,
                        (SELECT COALESCE(SUM(a.price),0) FROM appointments a WHERE a.spa_id=p.id AND a.status='completed'
                           AND a.start_at >= date_trunc('month', localtimestamp)) AS revenue_this_month
                 FROM spas p"""
        if u["role"] != "superadmin":
            return db.all(sql + " WHERE p.id=%s", (u["spa_id"],))
        return db.all(sql + " ORDER BY lower(p.name)")

    @router.post("/api/spas", status_code=201)
    def add_spa(b: SpaCreate, _=Depends(superadmin)):
        with db.tx() as t:
            try:
                sid = t.insert(f"""INSERT INTO spas(name, plan_start, plan_end, is_trial, {",".join(PROFILE)})
                                  VALUES(%s,%s,%s,%s,{",".join(["%s"] * len(PROFILE))})""",
                               (b.name.strip(), b.plan_start or dt.date.today(), b.plan_end, b.is_trial, *profile_values(b)))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "A business with this name already exists")
            try:
                uid = t.insert("INSERT INTO users(username,password_hash,role,spa_id) VALUES(%s,%s,'admin',%s)",
                               (b.admin_username.strip(), security.hash_password(b.admin_password), sid))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "Username taken")
        return {"id": sid, "admin_id": uid}

    @router.put("/api/spas/{sid}")
    def edit_spa(sid: int, b: SpaUpdate, _=Depends(superadmin)):
        with db.tx() as t:
            try:
                if b.plan_start and b.plan_end and b.plan_end < b.plan_start:
                    raise HTTPException(422, "End date must be after the start date")
                if not t.run("""UPDATE spas SET name=%s, is_active=%s, plan_start=%s, plan_end=%s, is_trial=%s WHERE id=%s""",
                             (b.name.strip(), b.is_active, b.plan_start, b.plan_end, b.is_trial, sid)):
                    raise HTTPException(404, "Business not found")
            except pgerr.UniqueViolation:
                raise HTTPException(409, "A business with this name already exists")
            if not b.is_active:
                t.run("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE spa_id=%s)", (sid,))
        return {"id": sid}

    @router.get("/api/spa/logo")
    def get_spa_logo(u=Depends(member)):
        row = db.one("SELECT logo_data_url FROM spas WHERE id=%s", (u["spa"],))
        if not row:
            raise HTTPException(404, "Business not found")
        return {"logo_data_url": row["logo_data_url"]}

    @router.put("/api/spa/logo")
    def set_spa_logo(b: SpaLogoUpdate, u=Depends(admin)):
        value = b.logo_data_url
        if value is not None and not re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}", value):
            raise HTTPException(422, "Logo must be a PNG, JPEG or WebP image")
        if not db.run("UPDATE spas SET logo_data_url=%s WHERE id=%s", (value, u["spa"])):
            raise HTTPException(404, "Business not found")
        return {"logo_data_url": value}

    @router.get("/api/spa/profile")
    def get_spa_profile(u=Depends(member)):
        row = db.one(f"SELECT name, {','.join(PROFILE)} FROM spas WHERE id=%s", (u["spa"],))
        if not row:
            raise HTTPException(404, "Business not found")
        row["complete"] = all(row.get(k) not in (None, "") for k in ("contact_phone", "address", "rooms", "therapist_count", "owner_name", "owner_phone"))
        return row

    @router.get("/api/spa/templates")
    def get_templates(u=Depends(member)):
        r = db.one("SELECT wa_templates FROM spas WHERE id=%s", (u["spa"],))
        t = (r or {}).get("wa_templates") or {}
        return json.loads(t) if isinstance(t, str) else t

    @router.put("/api/spa/templates")
    def set_templates(b: dict[str, str], u=Depends(admin)):
        keep = {k: v.strip()[:1000] for k, v in b.items() if k in ("reminder", "receipt", "topup", "renew", "hello", "dues", "confirmation", "thankyou") and v and v.strip()}
        db.run("UPDATE spas SET wa_templates=%s::jsonb WHERE id=%s", (json.dumps(keep), u["spa"]))
        return keep

    @router.put("/api/spa/profile")
    def set_spa_profile(b: SpaProfile, u=Depends(admin)):
        """Admin (or superadmin inside a spa): the spa's audit details."""
        db.run(f"UPDATE spas SET {', '.join(k + '=%s' for k in PROFILE)} WHERE id=%s", (*profile_values(b), u["spa"]))
        return get_spa_profile(u)

    @router.get("/api/spa/currency")
    def get_spa_currency(u=Depends(member)):
        r = db.one("SELECT currency FROM spas WHERE id=%s", (u["spa"],))
        return {"currency": (r or {}).get("currency") or "INR", "choices": list(currency.SYMBOLS)}

    @router.put("/api/spa/currency")
    def set_spa_currency(b: CurrencyIn, u=Depends(admin)):
        """Admin: the currency this business shows amounts in. Display only: amounts are not converted."""
        db.run("UPDATE spas SET currency=%s WHERE id=%s", (b.currency, u["spa"]))
        currency.changed()
        return get_spa_currency(u)

    SETTINGS = ("currency", "timezone", "phone_code", "tax_label", "default_tax_rate", "date_format")

    @router.get("/api/spa/settings")
    def get_spa_settings(u=Depends(member)):
        r = db.one(f"SELECT {','.join(SETTINGS)} FROM spas WHERE id=%s", (u["spa"],)) or {}
        r["default_tax_rate"] = float(r.get("default_tax_rate") or 0)
        return {**r, "currencies": list(currency.SYMBOLS)}

    @router.put("/api/spa/settings")
    def set_spa_settings(b: SpaSettingsIn, u=Depends(admin)):
        """Admin: currency, time zone, WhatsApp country code, tax name and default rate, date format."""
        try:
            ZoneInfo(b.timezone)
        except Exception:
            raise HTTPException(422, "Unknown time zone")
        db.run(f"UPDATE spas SET {', '.join(k + '=%s' for k in SETTINGS)} WHERE id=%s",
               (b.currency, b.timezone, b.phone_code, b.tax_label.strip(), b.default_tax_rate, b.date_format, u["spa"]))
        currency.changed()
        return get_spa_settings(u)

    @router.get("/api/spa/receipt-details")
    def get_spa_receipt_details(u=Depends(member)):
        row = db.one("SELECT address FROM spas WHERE id=%s", (u["spa"],))
        if not row:
            raise HTTPException(404, "Business not found")
        return {"address": row["address"]}

    @router.put("/api/spa/receipt-details")
    def set_spa_receipt_details(b: SpaReceiptDetailsUpdate, u=Depends(admin)):
        address = (b.address or "").strip() or None
        if not db.run("UPDATE spas SET address=%s WHERE id=%s", (address, u["spa"])):
            raise HTTPException(404, "Business not found")
        return {"address": address}

    return router

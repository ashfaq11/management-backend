"""users routes."""

from fastapi import APIRouter, Depends, HTTPException
from psycopg import errors as pgerr

from .. import security
from ..schemas import PasswordReset, UserIn, UserUpdate


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    current_user = ctx.current_user

    def user_in_scope(t, me, uid, lock=False):
        row = t.one("SELECT id,role,management_id,is_active FROM users WHERE id=%s" + (" FOR UPDATE" if lock else ""), (uid,))
        # an admin sees only their own management's logins, and changes only staff (and themselves for passwords)
        if not row or (me["role"] != "superadmin" and row["management_id"] != me["management_id"]):
            raise HTTPException(404, "User not found")
        return row

    @router.get("/api/users")
    def users(me=Depends(current_user)):
        if me["role"] == "staff":
            raise HTTPException(403, "Admin only")
        sql = """SELECT u.id,u.username,u.role,u.is_active,u.management_id,p.name AS management,u.last_login_at,u.login_count FROM users u
                 LEFT JOIN managements p ON p.id=u.management_id"""
        if me["role"] == "superadmin":
            return db.all(sql + " ORDER BY p.name NULLS FIRST, lower(u.username)")
        return db.all(sql + " WHERE u.management_id=%s ORDER BY lower(u.username)", (me["management_id"],))

    @router.post("/api/users", status_code=201)
    def add_user(b: UserIn, me=Depends(current_user)):
        if me["role"] == "staff":
            raise HTTPException(403, "Admin only")
        if me["role"] == "admin":
            if b.role != "staff":
                raise HTTPException(403, "An admin can create staff logins only; ask the superadmin for an admin")
            management = me["management_id"]
        else:
            management = None if b.role == "superadmin" else (b.management_id or me["management"])
            if b.role != "superadmin" and (not management or not db.one("SELECT 1 FROM managements WHERE id=%s", (management,))):
                raise HTTPException(422, "Choose the business for this login")
        try:
            return {"id": db.insert("INSERT INTO users(username,password_hash,role,management_id) VALUES(%s,%s,%s,%s)",
                                    (b.username.strip(), security.hash_password(b.password), b.role, management))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "Username taken")

    @router.put("/api/users/{uid}")
    def edit_user(uid: int, b: UserUpdate, me=Depends(current_user)):
        if me["role"] == "staff":
            raise HTTPException(403, "Admin only")
        with db.tx() as t:
            row = user_in_scope(t, me, uid, lock=True)
            if uid == me["id"]:
                raise HTTPException(400, "You cannot deactivate or demote your own account")
            if row["role"] == "superadmin":
                raise HTTPException(400, "A superadmin cannot be changed here")
            if me["role"] == "admin" and (row["role"] != "staff" or b.role != "staff"):
                raise HTTPException(403, "An admin can change staff logins only")
            t.run("UPDATE users SET role=%s, is_active=%s WHERE id=%s", (b.role, b.is_active, uid))
            if not b.is_active:
                t.run("DELETE FROM sessions WHERE user_id=%s", (uid,))
        return {"id": uid, "role": b.role, "is_active": b.is_active}

    @router.post("/api/users/{uid}/password", status_code=204)
    def reset_password(uid: int, b: PasswordReset, me=Depends(current_user)):
        if me["role"] == "staff":
            raise HTTPException(403, "Admin only")
        with db.tx() as t:
            row = user_in_scope(t, me, uid)
            if me["role"] == "admin" and row["role"] != "staff" and uid != me["id"]:
                raise HTTPException(403, "An admin can reset staff passwords only")
            t.run("UPDATE users SET password_hash=%s WHERE id=%s", (security.hash_password(b.password), uid))
            t.run("DELETE FROM sessions WHERE user_id=%s", (uid,))

    return router

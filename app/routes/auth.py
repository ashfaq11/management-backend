"""auth routes."""

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from psycopg import errors as pgerr

from .. import security, throttle
from ..netutil import client_ip
from ..schemas import (
    PROFILE,
    SESSION_HOURS,
    Login,
    PasswordChange,
    PlatformIn,
    SignupIn,
    profile_values,
)


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    current_user = ctx.current_user
    superadmin = ctx.superadmin

    @router.post("/api/auth/login")
    def login(b: Login, request: Request):
        keys = throttle.keys_for(b.username, client_ip(request.headers.raw, request.client.host if request.client else None))
        throttle.check(db, keys)
        u = db.one("""SELECT u.* FROM users u LEFT JOIN managements p ON p.id=u.management_id
                      WHERE lower(u.username)=lower(%s) AND u.is_active AND (u.management_id IS NULL OR p.is_active)""",
                   (b.username,))
        if not u:
            security.verify_dummy(b.password)  # same cost as a wrong password
        if not u or not security.verify_password(b.password, u["password_hash"]):
            throttle.record_failure(db, keys)
            raise HTTPException(401, "Invalid username or password")
        throttle.record_success(db, keys)
        if security.needs_rehash(u["password_hash"]):  # move old PBKDF2 hashes to scrypt while we hold the password
            db.run("UPDATE users SET password_hash=%s WHERE id=%s", (security.hash_password(b.password), u["id"]))
        tok = security.new_token()
        db.run("UPDATE users SET last_login_at=now(), login_count=login_count+1 WHERE id=%s", (u["id"],))
        db.run("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(%s,%s,now()+make_interval(hours=>%s))",
               (security.fingerprint(tok), u["id"], SESSION_HOURS))
        management = db.one("SELECT name FROM managements WHERE id=%s", (u["management_id"],)) if u["management_id"] else None
        return {"token": tok, "username": u["username"], "role": u["role"], "management_id": u["management_id"],
                "management_name": management["name"] if management else None}

    @router.get("/api/platform/contact")
    def platform_contact():
        """Public: who to contact for renewal, and whether sign-up is open."""
        return db.one("SELECT renewal_name, renewal_phone, renewal_email, renewal_message, trial_days, allow_signup FROM platform_settings WHERE id=1")

    @router.put("/api/platform/settings")
    def platform_settings(b: PlatformIn, _=Depends(superadmin)):
        db.run("""UPDATE platform_settings SET renewal_name=%s, renewal_phone=%s, renewal_email=%s, renewal_message=%s,
                  trial_days=%s, allow_signup=%s, updated_at=now() WHERE id=1""",
               (b.renewal_name, b.renewal_phone, b.renewal_email, b.renewal_message, b.trial_days, b.allow_signup))
        return platform_contact()

    @router.post("/api/auth/register", status_code=201)
    def register(b: SignupIn, request: Request):
        """Public sign-up: a new management on a free trial with its first admin, signed in straight away."""
        throttle.hit(db, "signup:" + client_ip(request.headers.raw, request.client.host if request.client else None), limit=10)
        cfg = platform_contact()
        if not cfg["allow_signup"]:
            raise HTTPException(403, "Sign-up is closed. Please contact us.")
        with db.tx() as t:
            try:
                sid = t.insert(f"""INSERT INTO managements(name, plan_start, plan_end, is_trial, {",".join(PROFILE)})
                                  VALUES(%s, CURRENT_DATE, CURRENT_DATE + %s, true, {",".join(["%s"] * len(PROFILE))})""",
                               (b.management_name.strip(), cfg["trial_days"], *profile_values(b)))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "A business with this name already exists")
            try:
                t.insert("INSERT INTO users(username,password_hash,role,management_id) VALUES(%s,%s,'admin',%s)",
                         (b.username.strip(), security.hash_password(b.password), sid))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "Username taken")
        return login(Login(username=b.username, password=b.password), request)

    @router.post("/api/auth/logout", status_code=204)
    def logout(authorization: str = Header(default=""), u=Depends(current_user)):
        db.run("DELETE FROM sessions WHERE token_hash=%s", (security.fingerprint(authorization[7:]),))

    @router.get("/api/auth/me")
    def me(u=Depends(current_user)):
        return u

    @router.post("/api/auth/password", status_code=204)
    def change_password(b: PasswordChange, authorization: str = Header(default=""), u=Depends(current_user)):
        key = f"pw:{u['id']}"  # a stolen session must not be able to guess the current password
        throttle.check(db, {"pw": key})
        row = db.one("SELECT password_hash FROM users WHERE id=%s", (u["id"],))
        if not security.verify_password(b.current_password, row["password_hash"]):
            throttle.record_failure(db, {"pw": key})
            raise HTTPException(400, "Current password is wrong")
        with db.tx() as t:
            t.run("UPDATE users SET password_hash=%s WHERE id=%s", (security.hash_password(b.new_password), u["id"]))
            # sign out every other device, keep this one
            t.run("DELETE FROM sessions WHERE user_id=%s AND token_hash<>%s",
                  (u["id"], security.fingerprint(authorization[7:])))

    ctx.me = me
    return router

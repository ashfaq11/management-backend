"""StudioDesk API: app factory, bootstrap accounts and middleware. Endpoints live in app/routes/*."""
import asyncio
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import security
from .audit import AuditMiddleware
from .db import Database, default_dsn
from .headers import SecurityHeaders
from .routes import (
    ai,
    analytics,
    appointments,
    auditlog,
    auth,
    customers,
    dashboard,
    deps,
    expenses,
    managements,
    onboarding,
    payments,
    payroll,
    plans,
    pos,
    products,
    reports,
    staff,
    support,
    system,
    users,
)


def create_app(dsn: Optional[str] = None, schema: Optional[str] = None) -> FastAPI:
    db = Database(dsn or default_dsn(), schema or os.environ.get("MANAGEMENT_PG_SCHEMA", "management"),
                  tz=os.environ.get("MANAGEMENT_TZ", "Asia/Kolkata"),
                  pool_max=int(os.environ.get("PG_POOL_MAX", "10")))
    # The first management (created by migration 004) takes MANAGEMENT_NAME until a superadmin renames it.
    db.run("UPDATE managements SET name=%s WHERE id=(SELECT min(id) FROM managements) AND name='My Management'",
           (os.environ.get("MANAGEMENT_NAME", "Serenity Management"),))
    # Never create bootstrap accounts with public, predictable fallback passwords.
    # Existing installations keep working without bootstrap secrets once accounts exist.
    admin_password = os.environ.get("ADMIN_PASSWORD")
    if not db.one("SELECT EXISTS(SELECT 1 FROM users) AS present")["present"]:
        if not admin_password:
            raise RuntimeError("ADMIN_PASSWORD must be configured before creating the initial admin account")
        db.run("""INSERT INTO users(username,password_hash,role,management_id)
                  SELECT %s,%s,'admin',(SELECT min(id) FROM managements) WHERE NOT EXISTS (SELECT 1 FROM users)""",
               (os.environ.get("ADMIN_USER", "admin"), security.hash_password(admin_password)))
    superadmin_user = os.environ.get("SUPERADMIN_USER", "superadmin")
    has_superadmin = db.one("SELECT EXISTS(SELECT 1 FROM users WHERE role='superadmin') AS present")["present"]
    username_taken = db.one("SELECT EXISTS(SELECT 1 FROM users WHERE lower(username)=lower(%s)) AS present",
                            (superadmin_user,))["present"]
    superadmin_password = os.environ.get("SUPERADMIN_PASSWORD")
    if not has_superadmin and not username_taken and not superadmin_password:
        # A superadmin is optional for running a management, so never refuse to start (that would take existing
        # installs down on upgrade). Skip seeding it and say how to enable it.
        import logging
        logging.getLogger("management").warning(
            "No superadmin account exists and SUPERADMIN_PASSWORD is not set: skipping superadmin creation. "
            "Set SUPERADMIN_PASSWORD (and optionally SUPERADMIN_USER) and restart to create one.")
    elif not has_superadmin and not username_taken:
        db.run("""INSERT INTO users(username,password_hash,role,management_id)
                  SELECT %s,%s,'superadmin',NULL WHERE NOT EXISTS (SELECT 1 FROM users WHERE role='superadmin')
                  AND NOT EXISTS (SELECT 1 FROM users WHERE lower(username)=lower(%s))""",
               (superadmin_user, security.hash_password(superadmin_password), superadmin_user))

    @asynccontextmanager
    async def lifespan(_app):
        async def housekeeping():
            while True:
                try:
                    await asyncio.to_thread(db.cleanup)
                except Exception:  # noqa: BLE001 - housekeeping must never stop the API
                    logging.getLogger("management").exception("housekeeping failed")
                await asyncio.sleep(15 * 60)

        task = asyncio.create_task(housekeeping())
        yield
        task.cancel()
        db.close()

    app = FastAPI(title="StudioDesk API", lifespan=lifespan)
    app.state.db = db
    origins = [o.strip() for o in os.environ.get("MANAGEMENT_CORS_ORIGINS", "http://localhost:4200").split(",") if o.strip()]
    @app.exception_handler(Exception)
    async def readable_error(request, exc):  # noqa: ARG001
        """Unexpected errors: say what went wrong instead of a bare 500, and log the full traceback."""
        import logging
        logging.getLogger("management").exception("unhandled error on %s %s", request.method, request.url.path)
        from fastapi.responses import JSONResponse
        msg = str(exc).strip().splitlines()[0][:200] if str(exc).strip() else ""
        return JSONResponse(status_code=500, content={"detail": f"Server error: {type(exc).__name__}" + (f" - {msg}" if msg else "")
                                                      + ". Please report this if it keeps happening."})

    app.add_middleware(AuditMiddleware, db=db)
    app.add_middleware(SecurityHeaders)
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"],
                       allow_headers=["Authorization", "Content-Type", "X-Management-Id", "Idempotency-Key"],
                       expose_headers=["Content-Disposition", "X-Total-Count", "Retry-After"],
                       max_age=3600)  # browsers reuse the preflight answer, so a cross-origin UI pays it once an hour


    # Route modules, registered in this order (it matters only where two paths could overlap).
    ctx = SimpleNamespace(app=app, db=db)
    for module in (deps, ai, auth, managements, users, customers, staff, appointments, dashboard, products, pos, payments, plans, onboarding, reports, payroll, expenses, system, analytics, auditlog, support):
        app.include_router(module.build(ctx))
    return app

import json
import csv
import io
import datetime as dt
from decimal import Decimal
import os
import re
from contextlib import asynccontextmanager
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from psycopg import errors as pgerr
from pydantic import field_validator, BaseModel, Field

from . import payroll, security, ai as ai_service
from .audit import AuditMiddleware
from . import insights
from .idempotency import begin as begin_idempotency, finish as finish_idempotency
from .db import Database, default_dsn

MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
SESSION_HOURS = 12
SLOT_TAKEN = "Therapist already has an appointment at that time"
Status = Literal["booked", "completed", "cancelled", "no_show"]


# ---- request models -------------------------------------------------------
class SupportTicketIn(BaseModel):
    subject: str = Field(min_length=4, max_length=160)
    category: Literal["technical", "billing", "account", "feature_request", "other"] = "other"
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    message: str = Field(min_length=1, max_length=5000)


class SupportMessageIn(BaseModel):
    message: str = Field(min_length=1, max_length=5000)


class SupportTicketUpdate(BaseModel):
    status: Literal["open", "in_progress", "waiting_on_user", "resolved", "closed"]
    priority: Optional[Literal["low", "normal", "high", "urgent"]] = None
    resolution: Optional[str] = Field(default=None, max_length=5000)
    assigned_to: Optional[int] = None


class Login(BaseModel):
    username: str
    password: str


def search_terms(q: str) -> tuple[str, str]:
    """Case-insensitive name/phone pattern (trimmed, wildcards escaped) and the digits alone, so '98450 11122'
    is found by '9845011122' and the other way round."""
    q = (q or "").strip()
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return like, re.sub(r"\D", "", q)


class CustomerIn(BaseModel):
    name: str = Field(min_length=1)
    phone: str = Field(min_length=5)
    email: Optional[str] = None
    gender: Optional[str] = None
    dob: Optional[dt.date] = None
    address: Optional[str] = None
    notes: Optional[str] = None
    preferred_payment_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None


class PaymentIn(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    method: Literal["cash", "upi", "card", "bank_transfer", "other"]
    reference: Optional[str] = Field(default=None, max_length=120)
    note: Optional[str] = Field(default=None, max_length=500)


class ProductIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    sku: Optional[str] = Field(default=None, max_length=60)
    category: Optional[str] = Field(default=None, max_length=80)
    price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    cost_price: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)
    stock_qty: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=3)
    low_stock_qty: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=3)
    is_active: bool = True


class ProductStockIn(BaseModel):
    quantity_delta: Decimal = Field(max_digits=12, decimal_places=3)
    reason: str = Field(min_length=2, max_length=200)


class PosProductLine(BaseModel):
    product_id: int
    quantity: Decimal = Field(gt=0, le=10000, max_digits=12, decimal_places=3)


class PosPackageLine(BaseModel):
    package_id: int
    quantity: int = Field(default=1, ge=1, le=10)


class PosCheckoutIn(BaseModel):
    customer_id: Optional[int] = None
    appointment_id: Optional[int] = None
    products: list[PosProductLine] = Field(default_factory=list, max_length=50)
    packages: list[PosPackageLine] = Field(default_factory=list, max_length=20)
    discount_type: Literal["none", "amount", "percent"] = "none"
    discount_value: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)
    tax_rate: Decimal = Field(default=Decimal("0"), ge=0, le=28, max_digits=5, decimal_places=2)
    tip_amount: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)
    payments: list[PaymentIn] = Field(default_factory=list, max_length=10)
    notes: Optional[str] = Field(default=None, max_length=500)


class RefundIn(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    reason: Optional[str] = Field(default=None, max_length=500)


class TherapistIn(BaseModel):
    name: str = Field(min_length=1)
    phone: Optional[str] = None
    fixed_salary: float = Field(ge=0)
    incentive_percent: float = Field(ge=0, le=100)
    is_active: bool = True
    joined_on: Optional[dt.date] = None
    email: Optional[str] = None
    gender: Optional[str] = None
    dob: Optional[dt.date] = None
    address: Optional[str] = None
    specialities: Optional[str] = None
    experience_years: Optional[float] = None
    notes: Optional[str] = None
    emergency_name: Optional[str] = None
    emergency_phone: Optional[str] = None
    id_proof_type: Optional[str] = None
    id_proof_number: Optional[str] = None
    bank_name: Optional[str] = None
    bank_account_name: Optional[str] = None
    bank_account_number: Optional[str] = None
    bank_ifsc: Optional[str] = None
    upi_id: Optional[str] = None


THERAPIST_DETAILS = ("email", "gender", "dob", "address", "specialities", "experience_years", "notes", "emergency_name", "emergency_phone", "id_proof_type", "id_proof_number", "bank_name", "bank_account_name", "bank_account_number", "bank_ifsc", "upi_id")


def details(b) -> tuple:
    return tuple((v.strip() or None) if isinstance(v, str) else v for v in (getattr(b, n) for n in THERAPIST_DETAILS))


class ShiftIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    start_time: dt.time
    end_time: dt.time
    is_active: bool = True


class ShiftAssignmentIn(BaseModel):
    therapist_id: int
    shift_id: int
    day_of_week: int = Field(ge=0, le=6)  # Monday=0 through Sunday=6


class PlanPackageIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    plan_type: Literal["hours", "rupees"]
    amount: float = Field(gt=0, le=1_000_000)
    price: float = Field(ge=0, le=10_000_000)
    validity_days: Optional[int] = Field(default=None, gt=0, le=3650)
    is_active: bool = True


class AssignPlanIn(BaseModel):
    package_id: int
    paid: bool = True
    payment_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None
    notes: Optional[str] = Field(default=None, max_length=500)


class AbsenceIn(BaseModel):
    therapist_id: int
    on_date: dt.date
    to_date: Optional[dt.date] = None  # mark a range in one go
    kind: Literal["leave", "sick", "absent", "holiday"] = "leave"
    half_day: bool = False
    note: Optional[str] = Field(default=None, max_length=300)


class DeductionIn(BaseModel):
    therapist_id: int
    kind: Literal["advance", "leave", "damage", "fine", "loan", "other"]
    amount: float = Field(gt=0, le=10_000_000)
    reason: str = Field(min_length=3, max_length=500)
    on_date: dt.date


class ServiceIn(BaseModel):
    name: str = Field(min_length=1)
    price: float = Field(ge=0)
    duration_min: int = Field(default=60, gt=0)
    is_active: bool = True


class AppointmentIn(BaseModel):
    customer_id: int
    therapist_id: int
    service_id: int
    start_at: str  # local wall-clock "YYYY-MM-DDTHH:MM"
    notes: Optional[str] = None
    price: Optional[float] = Field(default=None, ge=0)  # override list price
    duration_min: Optional[int] = Field(default=None, gt=0, le=720)  # override the service's length
    plan_type: Optional[Literal["hours", "rupees"]] = None  # pay from a plan: deducted at booking
    deduct_amount: Optional[float] = Field(default=None, gt=0, le=1000)
    plan_id: Optional[int] = None  # the membership to deduct from (with plan_type)
    discount_type: Optional[Literal["amount", "percent", "none"]] = None  # None on edit = keep as it was
    discount_value: Optional[float] = Field(default=None, ge=0, le=1000000)
    # Create-only fields let appointment, package sale, redemption, completion and collection commit atomically.
    sell_package_id: Optional[int] = None
    sell_package_paid: bool = True
    sell_package_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None
    use_sold_package: bool = False
    complete_now: bool = False
    collect_amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    collect_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None
    # Tax is opt-in per appointment; None on edit means preserve the saved setting.
    apply_tax: Optional[bool] = None
    tax_rate: Optional[Decimal] = Field(default=None, ge=0, le=28, max_digits=5, decimal_places=2)


def apply_discount(base, b: "AppointmentIn"):
    """(final price, rupees off, type, value) for a list price and the booking's discount."""
    base = float(base)
    if b.discount_type in ("amount", "percent") and b.discount_value:
        v = float(b.discount_value)
        if b.discount_type == "percent" and v > 100:
            raise HTTPException(422, "A percentage discount cannot be over 100")
        off = round(min(base, base * v / 100 if b.discount_type == "percent" else v), 2)
        return round(base - off, 2), off, b.discount_type, v
    return base, 0, None, None


class CustomerPastVisitIn(BaseModel):
    """A general historical service visit entered from a customer's Past History."""
    on_date: dt.date
    time: dt.time = dt.time(10, 0)
    therapist_id: int
    service_id: int
    duration_min: Optional[int] = Field(default=None, gt=0, le=720)
    price: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    notes: Optional[str] = Field(default=None, max_length=500)


class PastSession(BaseModel):
    used_on: dt.date
    amount: float = Field(gt=0, le=100000)
    note: Optional[str] = Field(default=None, max_length=200)
    therapist_id: Optional[int] = None  # with service_id: saved as a completed visit in the history
    service_id: Optional[int] = None
    time: Optional[str] = Field(default=None, pattern=r"^\d{2}:\d{2}$")


class PastPlanIn(BaseModel):
    """A membership bought before the app: what was bought, when, and the sessions already taken."""
    package_id: Optional[int] = None
    name: Optional[str] = Field(default=None, max_length=120)
    plan_type: Optional[Literal["hours", "rupees"]] = None
    purchased_amount: Optional[float] = Field(default=None, gt=0, le=100000)
    purchased_on: dt.date
    expires_on: Optional[dt.date] = None
    price_paid: Optional[float] = Field(default=None, ge=0)
    payment_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None  # None = pending
    sessions: list[PastSession] = []
    used_before: float = Field(default=0, ge=0)  # lump of usage with no dates


class StatusIn(BaseModel):
    status: Status
    plan_type: Optional[Literal["hours", "rupees"]] = None
    deduct_amount: Optional[float] = Field(default=None, gt=0, le=1000)  # override hours (or rupees) taken from the plan
    partial: bool = False  # balance short: take what is left, the rest is collected as a payment
    plan_id: Optional[int] = None  # deduct from this membership (else the oldest one with enough balance)
    keep_plan: bool = False  # cancel / no-show without returning the deduction
    collect_amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    collect_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None


class CustomerPlanIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    plan_type: Literal["hours", "rupees"]
    amount: float = Field(gt=0, le=1_000_000)
    expires_on: Optional[dt.date] = None
    notes: Optional[str] = Field(default=None, max_length=500)
    price_paid: Optional[float] = Field(default=None, ge=0, le=10_000_000)  # INR; rupee plans default to amount
    paid: bool = True  # False = sold on credit, payment pending
    payment_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None  # required when paid


class CustomerPlanUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    expires_on: Optional[dt.date] = None
    notes: Optional[str] = Field(default=None, max_length=500)
    balance: Optional[float] = Field(default=None, ge=0, le=100000)  # admin correction of what is left
    purchased_on: Optional[dt.date] = None  # correct the purchase date (old records)


def paid_for(plan_type: str, amount: float, price_paid: Optional[float]) -> float:
    """Money received for a plan or top-up: given, or the amount itself for a rupee plan."""
    if price_paid is not None:
        return price_paid
    if plan_type == "rupees":
        return amount
    return 0.0  # an hours plan given free or with an unknown price


class PlanTopUp(BaseModel):
    amount: float = Field(gt=0, le=1_000_000)
    price_paid: Optional[float] = Field(default=None, ge=0, le=10_000_000)
    note: Optional[str] = Field(default=None, max_length=500)
    paid: bool = True
    payment_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None


class PaidIn(BaseModel):
    paid: bool
    payment_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None


def need_method(paid: bool, method) -> Optional[str]:
    """Money received must say how: cash, UPI, card, bank transfer or other."""
    if paid and not method:
        raise HTTPException(422, "Choose how it was paid (cash, UPI, card, bank transfer or other)")
    return method if paid else None


class ExpenseIn(BaseModel):
    on_date: dt.date
    payment_method: Literal["cash", "upi", "card", "bank_transfer", "other"]
    category: str = Field(default="Other", min_length=1, max_length=60)
    amount: float = Field(gt=0, le=100_000_000)
    note: Optional[str] = Field(default=None, max_length=500)


class RecurringExpenseIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    category: str = Field(default="Other", min_length=1, max_length=60)
    amount: float = Field(gt=0, le=100_000_000)
    day_of_month: int = Field(default=1, ge=1, le=28)
    payment_method: Literal["cash", "upi", "card", "bank_transfer", "other"] = "cash"
    starts_on: dt.date
    ends_on: Optional[dt.date] = None
    notes: Optional[str] = Field(default=None, max_length=500)


def expenses_in(db, spa: int, lo: dt.date, hi: dt.date) -> list[dict]:
    """Every cost falling in [lo, hi): one-off expenses on their date, and each regular expense once per month on
    its due day while it is active."""
    rows = [{**r, "kind": "one-off"} for r in db.all(
        """SELECT id, on_date, category, note AS name, amount, payment_method FROM expenses
           WHERE spa_id=%s AND on_date >= %s AND on_date < %s""", (spa, lo, hi))]
    for r in db.all("SELECT * FROM recurring_expenses WHERE spa_id=%s AND starts_on < %s AND (ends_on IS NULL OR ends_on >= %s)",
                    (spa, hi, lo)):
        start = dt.date.fromisoformat(str(r["starts_on"])[:10])
        end = dt.date.fromisoformat(str(r["ends_on"])[:10]) if r["ends_on"] else None
        y, m = lo.year, lo.month
        while dt.date(y, m, 1) < hi:
            due = dt.date(y, m, r["day_of_month"])
            if lo <= due < hi and start <= due and (end is None or due <= end):
                rows.append({"id": r["id"], "on_date": due.isoformat(), "category": r["category"], "name": r["name"],
                             "amount": r["amount"], "kind": "regular", "payment_method": r.get("payment_method") or "cash"})
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return sorted(rows, key=lambda x: (str(x["on_date"]), x["kind"], x["id"]))


def assign_package(t, cid: int, spa: int, b: "AssignPlanIn") -> int:
    """Create a customer plan from a package: its amount, price and validity, nothing typed by hand."""
    pk = t.one("SELECT * FROM plan_packages WHERE id=%s AND spa_id=%s AND is_active", (b.package_id, spa))
    if not pk:
        raise HTTPException(404, "Plan package not found")
    expires = dt.date.today() + dt.timedelta(days=pk["validity_days"]) if pk["validity_days"] else None
    return t.insert("""INSERT INTO customer_plans(customer_id,spa_id,name,plan_type,purchased_amount,balance,expires_on,notes,
                                                  price_paid,paid_at,package_id,payment_method)
                       VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s,%s)""",
                    (cid, spa, pk["name"], pk["plan_type"], pk["amount"], pk["amount"], expires,
                     (b.notes or "").strip() or None, pk["price"], b.paid, pk["id"], need_method(b.paid, b.payment_method)))


class OnboardIn(CustomerIn):
    first_appointment: Optional[AppointmentIn] = None  # customer_id ignored
    plan: Optional[CustomerPlanIn] = None  # custom plan: admins only
    package: Optional[AssignPlanIn] = None  # a plan package: anyone


class BonusIn(BaseModel):
    therapist_id: int
    on_date: dt.date
    amount: float = Field(gt=0, le=1_000_000)
    note: Optional[str] = Field(default=None, max_length=200)
    appointment_id: Optional[int] = None


class UserUpdate(BaseModel):
    role: Literal["admin", "staff"]
    is_active: bool


class SpaIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


PROFILE = ("contact_phone", "contact_email", "address", "city", "pincode", "rooms", "therapist_count", "license_number",
           "gstin", "owner_name", "owner_phone", "manager_name", "manager_phone")


class SpaProfile(BaseModel):
    """Audit details for a spa. Phone, address, rooms, therapist count and owner are required."""
    contact_phone: str = Field(min_length=10, max_length=20, pattern=r"^[0-9+ -]+$")
    contact_email: Optional[str] = Field(default=None, max_length=120)
    address: str = Field(min_length=5, max_length=500)
    city: Optional[str] = Field(default=None, max_length=80)
    pincode: Optional[str] = Field(default=None, max_length=10)
    rooms: int = Field(ge=1, le=500)
    therapist_count: int = Field(ge=0, le=1000)
    license_number: Optional[str] = Field(default=None, max_length=60)
    gstin: Optional[str] = Field(default=None, max_length=20)
    owner_name: str = Field(min_length=2, max_length=120)
    owner_phone: str = Field(min_length=10, max_length=20, pattern=r"^[0-9+ -]+$")
    manager_name: Optional[str] = Field(default=None, max_length=120)
    manager_phone: Optional[str] = Field(default=None, max_length=20)


def profile_values(b) -> tuple:
    return tuple(((getattr(b, k) or "").strip() or None) if isinstance(getattr(b, k), str) or getattr(b, k) is None
                 else getattr(b, k) for k in PROFILE)


class SpaPlan(BaseModel):
    plan_start: Optional[dt.date] = None
    plan_end: Optional[dt.date] = None
    is_trial: bool = False
    contact_phone: Optional[str] = Field(default=None, max_length=30)
    contact_email: Optional[str] = Field(default=None, max_length=120)


def strong_password(v: str) -> str:
    """Every password: 8+ characters with at least one letter and one number."""
    if len(v) < 8 or not (re.search(r"[A-Za-z]", v) and re.search(r"\d", v)):
        raise ValueError("password must have at least 8 characters with letters and numbers")
    return v


class SpaCreate(SpaIn, SpaPlan, SpaProfile):
    """A new spa and its first admin, created together."""
    admin_username: str = Field(min_length=3)
    admin_password: str = Field(min_length=8)
    _pw = field_validator("admin_password")(classmethod(lambda cls, v: strong_password(v)))


class SpaUpdate(SpaIn, SpaPlan):
    is_active: bool = True


class SignupIn(SpaProfile):
    spa_name: str = Field(min_length=2, max_length=120)
    username: str = Field(min_length=3, max_length=60)
    password: str = Field(min_length=8, max_length=200)

    _pw = field_validator("password")(classmethod(lambda cls, v: strong_password(v)))


class PlatformIn(BaseModel):
    renewal_name: Optional[str] = Field(default=None, max_length=120)
    renewal_phone: Optional[str] = Field(default=None, max_length=40)
    renewal_email: Optional[str] = Field(default=None, max_length=120)
    renewal_message: Optional[str] = Field(default=None, max_length=500)
    trial_days: int = Field(default=30, ge=1, le=365)
    allow_signup: bool = True


class SpaLogoUpdate(BaseModel):
    logo_data_url: Optional[str] = Field(default=None, max_length=1500000)

class SpaReceiptDetailsUpdate(BaseModel):
    address: Optional[str] = Field(default=None, max_length=500)


class PasswordReset(BaseModel):
    password: str = Field(min_length=8)
    _pw = field_validator("password")(classmethod(lambda cls, v: strong_password(v)))


class PasswordChange(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)
    _pw = field_validator("new_password")(classmethod(lambda cls, v: strong_password(v)))


class UserIn(BaseModel):
    username: str = Field(min_length=3)
    password: str = Field(min_length=8)
    role: Literal["superadmin", "admin", "staff"] = "staff"
    spa_id: Optional[int] = None  # superadmin only: which spa an admin/staff login belongs to
    _pw = field_validator("password")(classmethod(lambda cls, v: strong_password(v)))


def create_app(dsn: Optional[str] = None, schema: Optional[str] = None) -> FastAPI:
    db = Database(dsn or default_dsn(), schema or os.environ.get("SPA_PG_SCHEMA", "spa"),
                  tz=os.environ.get("SPA_TZ", "Asia/Kolkata"),
                  pool_max=int(os.environ.get("PG_POOL_MAX", "10")))
    # The first spa (created by migration 004) takes SPA_NAME until a superadmin renames it.
    db.run("UPDATE spas SET name=%s WHERE id=(SELECT min(id) FROM spas) AND name='My Spa'",
           (os.environ.get("SPA_NAME", "Serenity Spa"),))
    # Never create bootstrap accounts with public, predictable fallback passwords.
    # Existing installations keep working without bootstrap secrets once accounts exist.
    admin_password = os.environ.get("ADMIN_PASSWORD")
    if not db.one("SELECT EXISTS(SELECT 1 FROM users) AS present")["present"]:
        if not admin_password:
            raise RuntimeError("ADMIN_PASSWORD must be configured before creating the initial admin account")
        db.run("""INSERT INTO users(username,password_hash,role,spa_id)
                  SELECT %s,%s,'admin',(SELECT min(id) FROM spas) WHERE NOT EXISTS (SELECT 1 FROM users)""",
               (os.environ.get("ADMIN_USER", "admin"), security.hash_password(admin_password)))
    superadmin_user = os.environ.get("SUPERADMIN_USER", "superadmin")
    has_superadmin = db.one("SELECT EXISTS(SELECT 1 FROM users WHERE role='superadmin') AS present")["present"]
    username_taken = db.one("SELECT EXISTS(SELECT 1 FROM users WHERE lower(username)=lower(%s)) AS present",
                            (superadmin_user,))["present"]
    superadmin_password = os.environ.get("SUPERADMIN_PASSWORD")
    if not has_superadmin and not username_taken and not superadmin_password:
        # A superadmin is optional for running a spa, so never refuse to start (that would take existing
        # installs down on upgrade). Skip seeding it and say how to enable it.
        import logging
        logging.getLogger("spa").warning(
            "No superadmin account exists and SUPERADMIN_PASSWORD is not set: skipping superadmin creation. "
            "Set SUPERADMIN_PASSWORD (and optionally SUPERADMIN_USER) and restart to create one.")
    elif not has_superadmin and not username_taken:
        db.run("""INSERT INTO users(username,password_hash,role,spa_id)
                  SELECT %s,%s,'superadmin',NULL WHERE NOT EXISTS (SELECT 1 FROM users WHERE role='superadmin')
                  AND NOT EXISTS (SELECT 1 FROM users WHERE lower(username)=lower(%s))""",
               (superadmin_user, security.hash_password(superadmin_password), superadmin_user))

    @asynccontextmanager
    async def lifespan(_app):
        yield
        db.close()

    app = FastAPI(title="StudioDesk API", lifespan=lifespan)
    app.state.db = db
    origins = [o.strip() for o in os.environ.get("SPA_CORS_ORIGINS", "http://localhost:4200").split(",") if o.strip()]
    @app.exception_handler(Exception)
    async def readable_error(request, exc):  # noqa: ARG001
        """Unexpected errors: say what went wrong instead of a bare 500, and log the full traceback."""
        import logging
        logging.getLogger("spa").exception("unhandled error on %s %s", request.method, request.url.path)
        from fastapi.responses import JSONResponse
        msg = str(exc).strip().splitlines()[0][:200] if str(exc).strip() else ""
        return JSONResponse(status_code=500, content={"detail": f"Server error: {type(exc).__name__}" + (f" - {msg}" if msg else "")
                                                      + ". Please report this if it keeps happening."})

    app.add_middleware(AuditMiddleware, db=db)
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"],
                       allow_headers=["Authorization", "Content-Type", "X-Spa-Id", "Idempotency-Key"],
                       expose_headers=["Content-Disposition"],
                       max_age=3600)  # browsers reuse the preflight answer, so a cross-origin UI pays it once an hour

    # ---- auth ---------------------------------------------------------
    def current_user(request: Request, authorization: str = Header(default=""), x_spa_id: Optional[int] = Header(default=None)):
        """The caller, with `spa` = the spa they are working in: their own for admin/staff; for a superadmin the
        one chosen with the X-Spa-Id header (None when none is chosen). A deactivated spa signs its users out."""
        tok = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        u = db.one("""SELECT u.id,u.username,u.role,u.spa_id,p.name AS spa_name, p.plan_end, p.is_trial,
                             (p.plan_end IS NOT NULL AND p.plan_end < CURRENT_DATE) AS spa_expired FROM sessions s
                      JOIN users u ON u.id=s.user_id LEFT JOIN spas p ON p.id=u.spa_id
                      WHERE s.token_hash=%s AND s.expires_at>now() AND u.is_active
                        AND (u.spa_id IS NULL OR p.is_active)""",
                   (security.fingerprint(tok),)) if tok else None
        if not u:
            raise HTTPException(401, "Not authenticated")
        u["spa"] = u["spa_id"]
        if u["role"] == "superadmin" and x_spa_id is not None:
            p = db.one("SELECT id,name FROM spas WHERE id=%s", (x_spa_id,))
            if not p:
                raise HTTPException(404, "Business not found")
            u["spa"], u["spa_name"] = p["id"], p["name"]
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

    # ---- Ask AI: business-scoped Gemini assistant -----------------------
    @app.get("/api/ai/status")
    def ai_status(u=Depends(member)):
        configured = db.one("SELECT 1 FROM spa_ai_settings WHERE spa_id=%s", (u["spa"],))
        return {"enabled": bool(configured)}

    @app.put("/api/ai/settings")
    def set_ai_settings(b: ai_service.AiKeyIn, u=Depends(admin)):
        key = (b.gemini_api_key or "").strip() or None
        if key:
            db.run(
                """INSERT INTO spa_ai_settings(spa_id,gemini_api_key,updated_by,updated_at)
                   VALUES(%s,%s,%s,now())
                   ON CONFLICT(spa_id) DO UPDATE SET gemini_api_key=EXCLUDED.gemini_api_key,
                     updated_by=EXCLUDED.updated_by,updated_at=now()""",
                (u["spa"], key, u["id"]),
            )
        else:
            db.run("DELETE FROM spa_ai_settings WHERE spa_id=%s", (u["spa"],))
        return {"enabled": key is not None}

    @app.post("/api/ai/ask")
    def ask_ai(b: ai_service.AskIn, u=Depends(member)):
        setting = db.one("SELECT gemini_api_key FROM spa_ai_settings WHERE spa_id=%s", (u["spa"],))
        if not setting:
            raise HTTPException(404, "Ask AI is not configured. An admin can add the Gemini API key in Account settings.")
        # Per-user sliding window: 20 questions in ten minutes.
        now = dt.datetime.now().timestamp()
        attempts = getattr(app.state, "ai_attempts", {})
        recent = [stamp for stamp in attempts.get(u["id"], []) if now - stamp < 600]
        if len(recent) >= 20:
            raise HTTPException(429, "Too many questions in a short time. Try again in a few minutes.")
        recent.append(now)
        attempts[u["id"]] = recent
        app.state.ai_attempts = attempts
        context = ai_service.business_context(db, u["spa"])
        answer = ai_service.answer_question(
            key=setting["gemini_api_key"], question=b.question,
            history=b.history, context=context,
        )
        return {"answer": answer}

    def superadmin(u=Depends(current_user)):
        if u["role"] != "superadmin":
            raise HTTPException(403, "Superadmin only")
        return u

    @app.post("/api/auth/login")
    def login(b: Login):
        u = db.one("""SELECT u.* FROM users u LEFT JOIN spas p ON p.id=u.spa_id
                      WHERE lower(u.username)=lower(%s) AND u.is_active AND (u.spa_id IS NULL OR p.is_active)""",
                   (b.username,))
        if not u or not security.verify_password(b.password, u["password_hash"]):
            raise HTTPException(401, "Invalid username or password")
        tok = security.new_token()
        db.run("UPDATE users SET last_login_at=now(), login_count=login_count+1 WHERE id=%s", (u["id"],))
        db.run("DELETE FROM sessions WHERE expires_at<now()")  # housekeeping
        db.run("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(%s,%s,now()+make_interval(hours=>%s))",
               (security.fingerprint(tok), u["id"], SESSION_HOURS))
        spa = db.one("SELECT name FROM spas WHERE id=%s", (u["spa_id"],)) if u["spa_id"] else None
        return {"token": tok, "username": u["username"], "role": u["role"], "spa_id": u["spa_id"],
                "spa_name": spa["name"] if spa else None}

    @app.get("/api/platform/contact")
    def platform_contact():
        """Public: who to contact for renewal, and whether sign-up is open."""
        return db.one("SELECT renewal_name, renewal_phone, renewal_email, renewal_message, trial_days, allow_signup FROM platform_settings WHERE id=1")

    @app.put("/api/platform/settings")
    def platform_settings(b: PlatformIn, _=Depends(superadmin)):
        db.run("""UPDATE platform_settings SET renewal_name=%s, renewal_phone=%s, renewal_email=%s, renewal_message=%s,
                  trial_days=%s, allow_signup=%s, updated_at=now() WHERE id=1""",
               (b.renewal_name, b.renewal_phone, b.renewal_email, b.renewal_message, b.trial_days, b.allow_signup))
        return platform_contact()

    @app.post("/api/auth/register", status_code=201)
    def register(b: SignupIn):
        """Public sign-up: a new spa on a free trial with its first admin, signed in straight away."""
        cfg = platform_contact()
        if not cfg["allow_signup"]:
            raise HTTPException(403, "Sign-up is closed. Please contact us.")
        with db.tx() as t:
            try:
                sid = t.insert(f"""INSERT INTO spas(name, plan_start, plan_end, is_trial, {",".join(PROFILE)})
                                  VALUES(%s, CURRENT_DATE, CURRENT_DATE + %s, true, {",".join(["%s"] * len(PROFILE))})""",
                               (b.spa_name.strip(), cfg["trial_days"], *profile_values(b)))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "A business with this name already exists")
            try:
                t.insert("INSERT INTO users(username,password_hash,role,spa_id) VALUES(%s,%s,'admin',%s)",
                         (b.username.strip(), security.hash_password(b.password), sid))
            except pgerr.UniqueViolation:
                raise HTTPException(409, "Username taken")
        return login(Login(username=b.username, password=b.password))

    @app.post("/api/auth/logout", status_code=204)
    def logout(authorization: str = Header(default=""), u=Depends(current_user)):
        db.run("DELETE FROM sessions WHERE token_hash=%s", (security.fingerprint(authorization[7:]),))

    @app.get("/api/auth/me")
    def me(u=Depends(current_user)):
        return u

    @app.post("/api/auth/password", status_code=204)
    def change_password(b: PasswordChange, authorization: str = Header(default=""), u=Depends(current_user)):
        row = db.one("SELECT password_hash FROM users WHERE id=%s", (u["id"],))
        if not security.verify_password(b.current_password, row["password_hash"]):
            raise HTTPException(400, "Current password is wrong")
        with db.tx() as t:
            t.run("UPDATE users SET password_hash=%s WHERE id=%s", (security.hash_password(b.new_password), u["id"]))
            # sign out every other device, keep this one
            t.run("DELETE FROM sessions WHERE user_id=%s AND token_hash<>%s",
                  (u["id"], security.fingerprint(authorization[7:])))

    # ---- spas (superadmin) ------------------------------------------------
    @app.get("/api/spas")
    def spas(u=Depends(current_user)):
        """Superadmin: every spa with its people and this month's revenue. Others: just their own spa."""
        sql = """SELECT p.id, p.name, p.is_active, p.created_at, p.plan_start, p.plan_end, p.is_trial, p.contact_phone,
                        p.contact_email, p.address, p.city, p.pincode, p.rooms, p.therapist_count, p.license_number, p.gstin,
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

    @app.post("/api/spas", status_code=201)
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

    @app.put("/api/spas/{sid}")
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

    @app.get("/api/spa/logo")
    def get_spa_logo(u=Depends(member)):
        row = db.one("SELECT logo_data_url FROM spas WHERE id=%s", (u["spa"],))
        if not row:
            raise HTTPException(404, "Business not found")
        return {"logo_data_url": row["logo_data_url"]}

    @app.put("/api/spa/logo")
    def set_spa_logo(b: SpaLogoUpdate, u=Depends(admin)):
        value = b.logo_data_url
        if value is not None and not re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}", value):
            raise HTTPException(422, "Logo must be a PNG, JPEG or WebP image")
        if not db.run("UPDATE spas SET logo_data_url=%s WHERE id=%s", (value, u["spa"])):
            raise HTTPException(404, "Business not found")
        return {"logo_data_url": value}

    @app.get("/api/spa/profile")
    def get_spa_profile(u=Depends(member)):
        row = db.one(f"SELECT name, {','.join(PROFILE)} FROM spas WHERE id=%s", (u["spa"],))
        if not row:
            raise HTTPException(404, "Business not found")
        row["complete"] = all(row.get(k) not in (None, "") for k in ("contact_phone", "address", "rooms", "therapist_count", "owner_name", "owner_phone"))
        return row

    @app.get("/api/spa/templates")
    def get_templates(u=Depends(member)):
        r = db.one("SELECT wa_templates FROM spas WHERE id=%s", (u["spa"],))
        t = (r or {}).get("wa_templates") or {}
        return json.loads(t) if isinstance(t, str) else t

    @app.put("/api/spa/templates")
    def set_templates(b: dict[str, str], u=Depends(admin)):
        keep = {k: v.strip()[:1000] for k, v in b.items() if k in ("reminder", "receipt", "topup", "renew", "hello") and v and v.strip()}
        db.run("UPDATE spas SET wa_templates=%s::jsonb WHERE id=%s", (json.dumps(keep), u["spa"]))
        return keep

    @app.put("/api/spa/profile")
    def set_spa_profile(b: SpaProfile, u=Depends(admin)):
        """Admin (or superadmin inside a spa): the spa's audit details."""
        db.run(f"UPDATE spas SET {', '.join(k + '=%s' for k in PROFILE)} WHERE id=%s", (*profile_values(b), u["spa"]))
        return get_spa_profile(u)

    @app.get("/api/spa/receipt-details")
    def get_spa_receipt_details(u=Depends(member)):
        row = db.one("SELECT address FROM spas WHERE id=%s", (u["spa"],))
        if not row:
            raise HTTPException(404, "Business not found")
        return {"address": row["address"]}

    @app.put("/api/spa/receipt-details")
    def set_spa_receipt_details(b: SpaReceiptDetailsUpdate, u=Depends(admin)):
        address = (b.address or "").strip() or None
        if not db.run("UPDATE spas SET address=%s WHERE id=%s", (address, u["spa"])):
            raise HTTPException(404, "Business not found")
        return {"address": address}

    # ---- users: superadmin manages everyone; an admin manages the staff of their own spa ----
    def user_in_scope(t, me, uid, lock=False):
        row = t.one("SELECT id,role,spa_id,is_active FROM users WHERE id=%s" + (" FOR UPDATE" if lock else ""), (uid,))
        # an admin sees only their own spa's logins, and changes only staff (and themselves for passwords)
        if not row or (me["role"] != "superadmin" and row["spa_id"] != me["spa_id"]):
            raise HTTPException(404, "User not found")
        return row

    @app.get("/api/users")
    def users(me=Depends(current_user)):
        if me["role"] == "staff":
            raise HTTPException(403, "Admin only")
        sql = """SELECT u.id,u.username,u.role,u.is_active,u.spa_id,p.name AS spa,u.last_login_at,u.login_count FROM users u
                 LEFT JOIN spas p ON p.id=u.spa_id"""
        if me["role"] == "superadmin":
            return db.all(sql + " ORDER BY p.name NULLS FIRST, lower(u.username)")
        return db.all(sql + " WHERE u.spa_id=%s ORDER BY lower(u.username)", (me["spa_id"],))

    @app.post("/api/users", status_code=201)
    def add_user(b: UserIn, me=Depends(current_user)):
        if me["role"] == "staff":
            raise HTTPException(403, "Admin only")
        if me["role"] == "admin":
            if b.role != "staff":
                raise HTTPException(403, "An admin can create staff logins only; ask the superadmin for an admin")
            spa = me["spa_id"]
        else:
            spa = None if b.role == "superadmin" else (b.spa_id or me["spa"])
            if b.role != "superadmin" and (not spa or not db.one("SELECT 1 FROM spas WHERE id=%s", (spa,))):
                raise HTTPException(422, "Choose the business for this login")
        try:
            return {"id": db.insert("INSERT INTO users(username,password_hash,role,spa_id) VALUES(%s,%s,%s,%s)",
                                    (b.username.strip(), security.hash_password(b.password), b.role, spa))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "Username taken")

    @app.put("/api/users/{uid}")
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

    @app.post("/api/users/{uid}/password", status_code=204)
    def reset_password(uid: int, b: PasswordReset, me=Depends(current_user)):
        if me["role"] == "staff":
            raise HTTPException(403, "Admin only")
        with db.tx() as t:
            row = user_in_scope(t, me, uid)
            if me["role"] == "admin" and row["role"] != "staff" and uid != me["id"]:
                raise HTTPException(403, "An admin can reset staff passwords only")
            t.run("UPDATE users SET password_hash=%s WHERE id=%s", (security.hash_password(b.password), uid))
            t.run("DELETE FROM sessions WHERE user_id=%s", (uid,))

    # ---- customers ----------------------------------------------------
    PHONE_TAKEN = "A customer with this phone already exists"

    def insert_customer(t, b: CustomerIn, spa: int) -> int:
        try:
            return t.insert("""INSERT INTO customers(name,phone,email,gender,dob,address,notes,preferred_payment_method,spa_id)
                               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (b.name.strip(), b.phone.strip(), b.email, b.gender, b.dob, b.address, b.notes,
                             b.preferred_payment_method, spa))
        except pgerr.UniqueViolation:
            raise HTTPException(409, PHONE_TAKEN)

    @app.get("/api/customers")
    def customers(q: str = "", u=Depends(member)):
        like, digits = search_terms(q)
        return db.all("""SELECT * FROM customers WHERE spa_id=%s AND (name ILIKE %s OR phone ILIKE %s OR (%s <> '' AND regexp_replace(phone,'\\D','','g') LIKE %s))
                         ORDER BY lower(name) LIMIT 200""", (u["spa"], like, like, digits, "%" + digits + "%"))

    @app.post("/api/customers", status_code=201)
    def add_customer(b: CustomerIn, u=Depends(member)):
        with db.tx() as t:
            return {"id": insert_customer(t, b, u["spa"])}

    @app.get("/api/customers/page")
    def customer_page(q: str = "", page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
                      u=Depends(member)):
        like, digits = search_terms(q)
        total = db.one("""SELECT COUNT(*) AS n FROM customers
                          WHERE spa_id=%s AND (name ILIKE %s OR phone ILIKE %s OR (%s <> '' AND regexp_replace(phone,'\\D','','g') LIKE %s))""",
                       (u["spa"], like, like, digits, "%" + digits + "%"))["n"]
        items = db.all("""SELECT c.*, m.hours_left, m.rupees_left FROM customers c LEFT JOIN LATERAL (
                            SELECT SUM(balance) FILTER (WHERE plan_type='hours') AS hours_left,
                                   SUM(balance) FILTER (WHERE plan_type='rupees') AS rupees_left
                            FROM customer_plans p WHERE p.customer_id=c.id AND p.spa_id=c.spa_id AND p.balance > 0
                              AND (p.expires_on IS NULL OR p.expires_on >= CURRENT_DATE)) m ON true
                          WHERE c.spa_id=%s AND (name ILIKE %s OR phone ILIKE %s OR (%s <> '' AND regexp_replace(phone,'\\D','','g') LIKE %s))
                          ORDER BY lower(name), id LIMIT %s OFFSET %s""",
                       (u["spa"], like, like, digits, "%" + digits + "%", page_size, (page - 1) * page_size))
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    @app.get("/api/customers/{cid}")
    def customer(cid: int, u=Depends(member)):
        c = db.one("SELECT * FROM customers WHERE id=%s AND spa_id=%s", (cid, u["spa"]))
        if not c:
            raise HTTPException(404, "Customer not found")
        c["appointments"] = db.all(
            """SELECT a.*, s.name AS service, t.name AS therapist,
                      p.name AS plan_name, r.amount AS plan_deducted, r.unit AS plan_unit,
                      r.created_at AS plan_deducted_at, r.reversed_at AS plan_reversed_at,
                      COALESCE(pay.paid_amount,0) AS paid_amount,
                      CASE WHEN r.reversed_at IS NULL AND r.id IS NOT NULL THEN 0
                           ELSE GREATEST(a.price-COALESCE(pay.paid_amount,0),0) END AS balance_due,
                      CASE WHEN r.reversed_at IS NULL AND r.id IS NOT NULL THEN 'prepaid'
                           WHEN a.price+COALESCE(a.tax_amount,0)=0 OR COALESCE(pay.paid_amount,0) >= a.price+COALESCE(a.tax_amount,0) THEN 'paid'
                           WHEN COALESCE(pay.paid_amount,0) > 0 THEN 'partial'
                           ELSE 'pending' END AS payment_status
               FROM appointments a
               JOIN services s ON s.id=a.service_id JOIN therapists t ON t.id=a.therapist_id
               LEFT JOIN LATERAL (
                   SELECT * FROM plan_redemptions x
                   WHERE x.appointment_id=a.id AND x.spa_id=a.spa_id
                   ORDER BY x.created_at DESC, x.id DESC LIMIT 1
               ) r ON TRUE
               LEFT JOIN customer_plans p ON p.id=r.plan_id
               LEFT JOIN LATERAL (
                   SELECT SUM(pm.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                                  WHERE rf.payment_id=pm.id AND rf.spa_id=pm.spa_id),0)) AS paid_amount
                   FROM payments pm WHERE pm.appointment_id=a.id AND pm.spa_id=a.spa_id
               ) pay ON TRUE
               WHERE a.customer_id=%s AND a.spa_id=%s ORDER BY a.start_at DESC""", (cid, u["spa"]))
        # earlier visits entered as usage notes (old records, no therapist) appear in the visit history too
        old = db.all("""SELECT -x.id AS id, x.used_on::timestamp AS start_at, COALESCE(x.note, 'Earlier visit') AS service,
                               '—' AS therapist, CASE WHEN p.plan_type='hours' THEN (x.amount*60)::int ELSE NULL END AS duration_min,
                               0 AS price, 'completed' AS status, p.name AS plan_name, x.amount AS plan_deducted,
                               p.plan_type AS plan_unit, NULL AS plan_reversed_at, 0 AS paid_amount, 0 AS balance_due,
                               'prepaid' AS payment_status, true AS old_record
                        FROM plan_past_usage x JOIN customer_plans p ON p.id=x.plan_id
                        WHERE p.customer_id=%s AND x.spa_id=%s""", (cid, u["spa"]))
        if old:
            c["appointments"] = sorted(c["appointments"] + old, key=lambda r: str(r["start_at"]), reverse=True)
        c["plans"] = db.all(
            """SELECT p.*, COALESCE((SELECT SUM(r.amount) FROM plan_redemptions r
                                      WHERE r.plan_id=p.id AND r.reversed_at IS NULL),0) AS used_amount,
                      COALESCE((SELECT json_agg(json_build_object('id',x.id,'amount',x.amount,'price_paid',x.price_paid,
                                                                  'created_at',x.created_at) ORDER BY x.id)
                                FROM plan_topups x WHERE x.plan_id=p.id AND x.paid_at IS NULL),'[]'::json) AS pending_topups
               FROM customer_plans p WHERE p.customer_id=%s AND p.spa_id=%s
               ORDER BY p.created_at DESC, p.id DESC""", (cid, u["spa"]))
        c["payments"] = db.all(
             """SELECT p.id, p.appointment_id, p.pos_sale_id, ps.invoice_number, p.amount, p.method, p.reference, p.note, p.received_at,
                       COALESCE(r.amount,0) AS refunded_amount, p.amount-COALESCE(r.amount,0) AS net_amount
                FROM payments p LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.spa_id=p.spa_id
                LEFT JOIN LATERAL (
                    SELECT SUM(amount) AS amount FROM payment_refunds WHERE payment_id=p.id AND spa_id=p.spa_id
                ) r ON TRUE
                WHERE p.customer_id=%s AND p.spa_id=%s ORDER BY p.received_at DESC, p.id DESC""", (cid, u["spa"]))
        # money paid for memberships (bought / old records) -- shown with the visit payments
        c["plan_payments"] = db.all(
            """SELECT * FROM (SELECT id, name, plan_type, purchased_amount, price_paid, payment_method, paid_at, created_at,
                      imported, 'plan' AS receipt_kind, NULL::text AS note, NULL::bigint AS plan_id
               FROM customer_plans WHERE customer_id=%s AND spa_id=%s AND (COALESCE(price_paid,0) > 0 OR paid_at IS NOT NULL)
               UNION ALL
               SELECT x.id, 'Top-up · ' || p.name AS name, p.plan_type, x.amount AS purchased_amount,
                      x.price_paid, x.payment_method, x.paid_at, x.created_at, false AS imported,
                      'topup' AS receipt_kind, x.note, p.id AS plan_id
               FROM plan_topups x JOIN customer_plans p ON p.id=x.plan_id AND p.spa_id=x.spa_id
               WHERE p.customer_id=%s AND x.spa_id=%s AND (COALESCE(x.price_paid,0) > 0 OR x.paid_at IS NOT NULL)
               ) m ORDER BY COALESCE(paid_at, created_at) DESC, id DESC""",
            (cid, u["spa"], cid, u["spa"]))
        return c

    def record_past_visit(t, cid: int, pid: int, unit: str, x: "PastSession", u):
        """An earlier visit on a membership. With therapist and service it becomes a real completed appointment
        (shows in the visit history and therapist reports) paid from the membership; otherwise a usage note."""
        if x.used_on > dt.date.today():
            raise HTTPException(422, "A visit date cannot be in the future")
        note = (x.note or "").strip() or None
        if not (x.therapist_id and x.service_id):
            t.run("INSERT INTO plan_past_usage(plan_id,spa_id,used_on,amount,note) VALUES(%s,%s,%s,%s,%s)",
                  (pid, u["spa"], x.used_on, x.amount, note))
            return
        th = t.one("SELECT id FROM therapists WHERE id=%s AND spa_id=%s", (x.therapist_id, u["spa"]))
        sv = t.one("SELECT * FROM services WHERE id=%s AND spa_id=%s", (x.service_id, u["spa"]))
        if not th or not sv:
            raise HTTPException(404, "Therapist or service not found")
        minutes = int(round(x.amount * 60)) if unit == "hours" else int(sv["duration_min"])
        start = dt.datetime.combine(x.used_on, dt.time.fromisoformat(x.time or "10:00"))
        try:
            aid = t.insert("""INSERT INTO appointments(customer_id,therapist_id,service_id,start_at,duration_min,price,notes,
                                                       spa_id,status)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'completed')""",
                           (cid, th["id"], sv["id"], start, max(minutes, 5), sv["price"],
                            ("Old records" + (f" · {note}" if note else "")), u["spa"]))
        except Exception as e:  # noqa: BLE001 -- the therapist-overlap rule
            if "overlap" in str(e).lower() or "exclu" in str(e).lower():
                raise HTTPException(409, f"{x.used_on} {start:%H:%M}: the therapist already has a visit then; pick another time")
            raise
        t.insert("""INSERT INTO plan_redemptions(plan_id,appointment_id,spa_id,amount,unit,at_booking,created_by)
                    VALUES(%s,%s,%s,%s,%s,false,%s)""", (pid, aid, u["spa"], x.amount, unit, u["id"]))

    @app.post("/api/customers/{cid}/past-visits", status_code=201)
    def add_customer_past_visits(cid: int, visits: list[CustomerPastVisitIn], u=Depends(admin)):
        """Add multiple general completed visits to customer history in one transaction; no membership is changed."""
        if not visits:
            raise HTTPException(422, "Add at least one past visit")
        if len(visits) > 100:
            raise HTTPException(422, "Add at most 100 past visits at a time")
        ids: list[int] = []
        try:
            with db.tx() as t:
                if not t.one("SELECT 1 FROM customers WHERE id=%s AND spa_id=%s FOR UPDATE", (cid, u["spa"])):
                    raise HTTPException(404, "Customer not found")
                for x in visits:
                    if x.on_date > dt.date.today():
                        raise HTTPException(422, "A past visit cannot be dated in the future")
                    th = t.one("SELECT id FROM therapists WHERE id=%s AND spa_id=%s", (x.therapist_id, u["spa"]))
                    sv = t.one("SELECT * FROM services WHERE id=%s AND spa_id=%s", (x.service_id, u["spa"]))
                    if not th or not sv:
                        raise HTTPException(404, "Therapist or service not found for this business")
                    start = dt.datetime.combine(x.on_date, x.time)
                    minutes = x.duration_min or int(sv["duration_min"])
                    price = sv["price"] if x.price is None else x.price
                    note = (x.notes or "").strip() or "Past visit"
                    ids.append(t.insert(
                        """INSERT INTO appointments(customer_id,therapist_id,service_id,start_at,duration_min,price,notes,spa_id,status)
                           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'completed')""",
                        (cid, th["id"], sv["id"], start, minutes, price, note, u["spa"])))
        except pgerr.ExclusionViolation:
            raise HTTPException(409, "One of these past visits overlaps another appointment for the therapist. No visits were saved.")
        return {"created": len(ids), "appointment_ids": ids}

    @app.post("/api/customers/{cid}/plans/import", status_code=201)
    def import_plan(cid: int, b: PastPlanIn, u=Depends(admin)):
        with db.tx() as t:
            if not t.one("SELECT 1 FROM customers WHERE id=%s AND spa_id=%s", (cid, u["spa"])):
                raise HTTPException(404, "Customer not found")
            name, ptype, total, price, exp = b.name, b.plan_type, b.purchased_amount, b.price_paid, b.expires_on
            if b.package_id:
                k = t.one("SELECT * FROM plan_packages WHERE id=%s AND spa_id=%s", (b.package_id, u["spa"]))
                if not k:
                    raise HTTPException(404, "Membership plan not found")
                name, ptype = name or k["name"], ptype or k["plan_type"]
                total = total or float(k["amount"])
                price = k["price"] if price is None else price
                if exp is None and k["validity_days"]:
                    exp = b.purchased_on + dt.timedelta(days=int(k["validity_days"]))
            if not (name and ptype and total):
                raise HTTPException(422, "Pick a membership plan, or give its name, type and amount")
            if b.purchased_on > dt.date.today():
                raise HTTPException(422, "The purchase date cannot be in the future")
            used = round(b.used_before + sum(x.amount for x in b.sessions), 2)
            if used > total + 0.001:
                raise HTTPException(422, f"Sessions taken ({used}) are more than the membership ({total})")
            pid = t.insert("""INSERT INTO customer_plans(customer_id,spa_id,name,plan_type,purchased_amount,balance,expires_on,
                                  notes,created_at,price_paid,paid_at,payment_method,package_id,imported)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true)""",
                           (cid, u["spa"], name.strip(), ptype, total, round(total - used, 2), exp, "Entered from old records",
                            b.purchased_on, price, b.purchased_on if b.payment_method else None, b.payment_method,
                            b.package_id))
            if b.used_before:
                t.run("INSERT INTO plan_past_usage(plan_id,spa_id,used_on,amount,note) VALUES(%s,%s,%s,%s,%s)",
                      (pid, u["spa"], b.purchased_on, b.used_before, "Used before entry (no dates)"))
            for x in b.sessions:
                record_past_visit(t, cid, pid, ptype, x, u)
            return {"id": pid, "balance": round(total - used, 2)}

    @app.post("/api/customers/{cid}/plans/{pid}/past-sessions", status_code=201)
    def add_past_sessions(cid: int, pid: int, b: list[PastSession], u=Depends(admin)):
        """Earlier visits on an existing membership (taken before the app): each one lowers the balance."""
        with db.tx() as t:
            p = t.one("SELECT * FROM customer_plans WHERE id=%s AND customer_id=%s AND spa_id=%s FOR UPDATE",
                      (pid, cid, u["spa"]))
            if not p:
                raise HTTPException(404, "Membership not found")
            used = round(sum(x.amount for x in b), 2)
            if used > float(p["balance"]) + 0.001:
                raise HTTPException(422, f"Only {float(p['balance'])} left on this membership; these sessions use {used}")
            for x in b:
                if x.used_on > dt.date.today():
                    raise HTTPException(422, "A session date cannot be in the future")
                record_past_visit(t, cid, pid, p["plan_type"], x, u)
            t.run("UPDATE customer_plans SET balance=balance-%s WHERE id=%s", (used, pid))
            return {"balance": round(float(p["balance"]) - used, 2)}

    @app.get("/api/customers/{cid}/plan-history")
    def plan_history(cid: int, u=Depends(member)):
        """Every membership deduction for a customer, newest first."""
        return db.all("""SELECT r.id, r.created_at, p.name AS plan, s.name AS service, a.start_at, r.amount, r.unit,
                                r.covered, r.reversed_at, us.username AS done_by
                         FROM plan_redemptions r JOIN customer_plans p ON p.id=r.plan_id
                         JOIN appointments a ON a.id=r.appointment_id JOIN services s ON s.id=a.service_id
                         LEFT JOIN users us ON us.id=r.created_by
                         WHERE p.customer_id=%s AND r.spa_id=%s
                         UNION ALL
                         SELECT -x.id, x.used_on::timestamptz, p.name, COALESCE(x.note, 'Earlier session'), x.used_on::timestamp,
                                x.amount, p.plan_type, NULL, NULL, 'old records'
                         FROM plan_past_usage x JOIN customer_plans p ON p.id=x.plan_id
                         WHERE p.customer_id=%s AND x.spa_id=%s
                         ORDER BY 2 DESC, 1 DESC""", (cid, u["spa"], cid, u["spa"]))

    @app.put("/api/customers/{cid}")
    def edit_customer(cid: int, b: CustomerIn, u=Depends(member)):
        try:
            n = db.run("""UPDATE customers SET name=%s,phone=%s,email=%s,gender=%s,dob=%s,address=%s,notes=%s,
                          preferred_payment_method=%s,updated_at=now() WHERE id=%s AND spa_id=%s""",
                       (b.name.strip(), b.phone.strip(), b.email, b.gender, b.dob, b.address, b.notes,
                        b.preferred_payment_method, cid, u["spa"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, PHONE_TAKEN)
        if not n:
            raise HTTPException(404, "Customer not found")
        return {"id": cid}

    # ---- therapists & services (admin-managed) -------------------------
    @app.get("/api/therapists")
    def therapists(u=Depends(member)):
        return db.all("SELECT * FROM therapists WHERE spa_id=%s ORDER BY lower(name)", (u["spa"],))

    @app.post("/api/therapists", status_code=201)
    def add_therapist(b: TherapistIn, u=Depends(admin)):
        cols = ",".join(THERAPIST_DETAILS)
        marks = ",".join(["%s"] * len(THERAPIST_DETAILS))
        return {"id": db.insert(f"""INSERT INTO therapists(name,phone,fixed_salary,incentive_percent,is_active,joined_on,spa_id,
                                                         {cols}) VALUES(%s,%s,%s,%s,%s,%s,%s,{marks})""",
                                (b.name.strip(), b.phone, b.fixed_salary, b.incentive_percent, b.is_active, b.joined_on,
                                 u["spa"], *details(b)))}

    @app.put("/api/therapists/{tid}")
    def edit_therapist(tid: int, b: TherapistIn, u=Depends(admin)):
        sets = ",".join(f"{n}=%s" for n in THERAPIST_DETAILS)
        if not db.run(f"""UPDATE therapists SET name=%s,phone=%s,fixed_salary=%s,incentive_percent=%s,is_active=%s,
                          joined_on=%s,{sets} WHERE id=%s AND spa_id=%s""",
                      (b.name.strip(), b.phone, b.fixed_salary, b.incentive_percent, b.is_active, b.joined_on,
                       *details(b), tid, u["spa"])):
            raise HTTPException(404, "Therapist not found")
        return {"id": tid}

    # ---- weekly therapist shifts (admin-managed) -------------------------
    @app.get("/api/shifts")
    def shifts(u=Depends(member)):
        return db.all("SELECT * FROM shifts WHERE spa_id=%s ORDER BY start_time, lower(name)", (u["spa"],))

    @app.post("/api/shifts", status_code=201)
    def add_shift(b: ShiftIn, u=Depends(admin)):
        if not b.name.strip():
            raise HTTPException(422, "Shift name cannot be blank")
        if b.start_time.tzinfo is not None or b.end_time.tzinfo is not None:
            raise HTTPException(422, "Shift times must be local times without a timezone")
        if b.end_time <= b.start_time:
            raise HTTPException(422, "Shift end time must be later than start time")
        try:
            return {"id": db.insert(
                "INSERT INTO shifts(spa_id,name,start_time,end_time,is_active) VALUES(%s,%s,%s,%s,%s)",
                (u["spa"], b.name.strip(), b.start_time, b.end_time, b.is_active))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A shift with this name already exists")

    @app.put("/api/shifts/{sid}")
    def edit_shift(sid: int, b: ShiftIn, u=Depends(admin)):
        if not b.name.strip():
            raise HTTPException(422, "Shift name cannot be blank")
        if b.start_time.tzinfo is not None or b.end_time.tzinfo is not None:
            raise HTTPException(422, "Shift times must be local times without a timezone")
        if b.end_time <= b.start_time:
            raise HTTPException(422, "Shift end time must be later than start time")
        try:
            n = db.run(
                "UPDATE shifts SET name=%s,start_time=%s,end_time=%s,is_active=%s WHERE id=%s AND spa_id=%s",
                (b.name.strip(), b.start_time, b.end_time, b.is_active, sid, u["spa"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A shift with this name already exists")
        if not n:
            raise HTTPException(404, "Shift not found")
        return {"id": sid}

    @app.get("/api/shift-assignments")
    def shift_assignments(therapist_id: int | None = Query(None), u=Depends(member)):
        sql = """SELECT a.id, a.therapist_id, t.name AS therapist, a.shift_id, s.name AS shift_name,
                        s.start_time, s.end_time, s.is_active AS shift_is_active, a.day_of_week
                 FROM therapist_shift_assignments a
                 JOIN therapists t ON t.id=a.therapist_id AND t.spa_id=a.spa_id
                 JOIN shifts s ON s.id=a.shift_id AND s.spa_id=a.spa_id
                 WHERE a.spa_id=%s"""
        args: list = [u["spa"]]
        if therapist_id is not None:
            sql += " AND a.therapist_id=%s"; args.append(therapist_id)
        return db.all(sql + " ORDER BY t.name, a.day_of_week", args)

    @app.post("/api/shift-assignments", status_code=201)
    def assign_shift(b: ShiftAssignmentIn, u=Depends(admin)):
        with db.tx() as t:
            if not t.one("SELECT 1 FROM therapists WHERE id=%s AND spa_id=%s",
                         (b.therapist_id, u["spa"])):
                raise HTTPException(404, "Therapist not found")
            if not t.one("SELECT 1 FROM shifts WHERE id=%s AND spa_id=%s AND is_active",
                         (b.shift_id, u["spa"])):
                raise HTTPException(404, "Active shift not found")
            aid = t.insert(
                """INSERT INTO therapist_shift_assignments(spa_id,therapist_id,shift_id,day_of_week)
                   VALUES(%s,%s,%s,%s)
                   ON CONFLICT (spa_id,therapist_id,day_of_week)
                   DO UPDATE SET shift_id=EXCLUDED.shift_id""",
                (u["spa"], b.therapist_id, b.shift_id, b.day_of_week))
        return {"id": aid}

    @app.delete("/api/shift-assignments/{aid}", status_code=204)
    def remove_shift_assignment(aid: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_shift_assignments WHERE id=%s AND spa_id=%s",
                      (aid, u["spa"])):
            raise HTTPException(404, "Shift assignment not found")
        return Response(status_code=204)

    @app.get("/api/services")
    def services(u=Depends(member)):
        return db.all("SELECT * FROM services WHERE spa_id=%s ORDER BY lower(name)", (u["spa"],))

    @app.post("/api/services", status_code=201)
    def add_service(b: ServiceIn, u=Depends(admin)):
        try:
            return {"id": db.insert("INSERT INTO services(name,price,duration_min,is_active,spa_id) VALUES(%s,%s,%s,%s,%s)",
                                    (b.name.strip(), b.price, b.duration_min, b.is_active, u["spa"]))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A service with this name and duration already exists")

    @app.put("/api/services/{sid}")
    def edit_service(sid: int, b: ServiceIn, u=Depends(admin)):
        try:
            n = db.run("UPDATE services SET name=%s,price=%s,duration_min=%s,is_active=%s WHERE id=%s AND spa_id=%s",
                       (b.name.strip(), b.price, b.duration_min, b.is_active, sid, u["spa"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A service with this name and duration already exists")
        if not n:
            raise HTTPException(404, "Service not found")
        return {"id": sid}

    # ---- appointments ---------------------------------------------------
    # Double-booking is refused by the database itself (appointments_no_overlap), so it holds even
    # with several API processes; we only translate that error into a 409.
    def resolve_slot(t, b: AppointmentIn, spa: int):
        """Validate a booking request; returns (therapist, service, start). Shared by create and edit."""
        try:
            start = dt.datetime.fromisoformat(b.start_at).replace(tzinfo=None, second=0, microsecond=0)
        except ValueError:
            raise HTTPException(422, "start_at must be YYYY-MM-DDTHH:MM")
        if not t.one("SELECT 1 FROM customers WHERE id=%s AND spa_id=%s", (b.customer_id, spa)):
            raise HTTPException(404, "Customer not found")
        th = t.one("SELECT * FROM therapists WHERE id=%s AND spa_id=%s AND is_active", (b.therapist_id, spa))
        sv = t.one("SELECT * FROM services WHERE id=%s AND spa_id=%s AND is_active", (b.service_id, spa))
        if not th or not sv:
            raise HTTPException(404, "Therapist or service not found (or inactive)")
        if th["joined_on"] and start.date() < dt.date.fromisoformat(str(th["joined_on"])[:10]):
            raise HTTPException(422, "Appointment cannot be before the therapist's joining date")

        # Once a weekly roster exists, the date must have an active shift and the
        # full appointment (including its duration override) must fit within it.
        has_roster = t.one(
            "SELECT 1 FROM therapist_shift_assignments WHERE spa_id=%s AND therapist_id=%s LIMIT 1",
            (spa, th["id"]))
        if has_roster:
            assignment = t.one(
                """SELECT s.start_time, s.end_time, s.name FROM therapist_shift_assignments a
                   JOIN shifts s ON s.id=a.shift_id AND s.spa_id=a.spa_id
                   WHERE a.spa_id=%s AND a.therapist_id=%s AND a.day_of_week=%s AND s.is_active""",
                (spa, th["id"], start.weekday()))
            if not assignment:
                raise HTTPException(409, "Therapist is not assigned to a shift on this weekday")
            duration = b.duration_min or sv["duration_min"]
            finish = start + dt.timedelta(minutes=duration)
            if (start.date() != finish.date() or start.time() < assignment["start_time"]
                    or finish.time() > assignment["end_time"]):
                raise HTTPException(
                    409, f"Appointment must fit within {assignment['name']} "
                         f"({assignment['start_time']:%H:%M}-{assignment['end_time']:%H:%M})")
        return th, sv, start

    def insert_appointment(t, b: AppointmentIn, spa: int) -> int:
        th, sv, start = resolve_slot(t, b, spa)
        try:
            price, off, dtype, dval = apply_discount(sv["price"] if b.price is None else b.price, b)
            apply_tax = bool(b.apply_tax)
            tax_rate = b.tax_rate if b.tax_rate is not None else Decimal("0")
            if not apply_tax and tax_rate:
                raise HTTPException(422, "Set apply_tax=true to charge appointment tax")
            tax_amount = (Decimal(str(price)) * tax_rate / Decimal("100")).quantize(Decimal("0.01")) if apply_tax else Decimal("0.00")
            return t.insert("""INSERT INTO appointments(customer_id,therapist_id,service_id,start_at,duration_min,price,notes,
                                                        spa_id,discount,discount_type,discount_value,tax_applied,tax_rate,tax_amount)
                               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (b.customer_id, th["id"], sv["id"], start, b.duration_min or sv["duration_min"],
                             price, b.notes, spa, off, dtype, dval, apply_tax, tax_rate if apply_tax else Decimal("0"), tax_amount))
        except pgerr.ExclusionViolation:
            raise HTTPException(409, SLOT_TAKEN)

    @app.get("/api/appointments")
    def appointments(date: Optional[dt.date] = None, date_from: Optional[dt.date] = Query(None, alias="from"),
                     date_to: Optional[dt.date] = Query(None, alias="to"), therapist_id: Optional[int] = None,
                     status: Optional[Status] = None, u=Depends(member)):
        sql = """SELECT a.*, c.name AS customer, c.phone, c.preferred_payment_method,
                         s.name AS service, t.name AS therapist,
                         COALESCE(pay.paid_amount,0) AS paid_amount,
                         GREATEST(a.price+COALESCE(a.tax_amount,0)-COALESCE(pay.paid_amount,0)-COALESCE((SELECT COALESCE(r.covered,a.price)
                                  FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id
                                  AND r.reversed_at IS NULL LIMIT 1),0),0) AS balance_due,
                         CASE WHEN a.price+COALESCE(a.tax_amount,0)=0 OR COALESCE(pay.paid_amount,0) >= a.price+COALESCE(a.tax_amount,0)
                              THEN 'paid'
                              WHEN EXISTS (SELECT 1 FROM plan_redemptions r WHERE r.appointment_id=a.id
                                           AND r.spa_id=a.spa_id AND r.reversed_at IS NULL)
                                   AND COALESCE(a.tax_amount,0)=0 THEN 'prepaid'
                              WHEN COALESCE(pay.paid_amount,0) > 0 OR EXISTS (
                                   SELECT 1 FROM plan_redemptions r WHERE r.appointment_id=a.id
                                   AND r.spa_id=a.spa_id AND r.reversed_at IS NULL) THEN 'partial'
                              ELSE 'pending' END AS payment_status,
                         (SELECT r.unit FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id
                           AND r.reversed_at IS NULL ORDER BY r.created_at DESC,r.id DESC LIMIT 1) AS plan_unit
                 FROM appointments a JOIN customers c ON c.id=a.customer_id
                 JOIN services s ON s.id=a.service_id JOIN therapists t ON t.id=a.therapist_id
                 LEFT JOIN LATERAL (
                   SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                                  WHERE rf.payment_id=p.id AND rf.spa_id=p.spa_id),0)) AS paid_amount
                   FROM payments p WHERE p.appointment_id=a.id AND p.spa_id=a.spa_id
                 ) pay ON TRUE WHERE a.spa_id=%s"""
        args = [u["spa"]]
        if date_from or date_to:
            if not (date_from and date_to) or date_to < date_from:
                raise HTTPException(422, "give a valid from and to date range")
            if (date_to - date_from).days > 366:
                raise HTTPException(422, "at most one year at a time")
            sql += " AND a.start_at >= %s AND a.start_at < %s"
            args += [date_from, date_to + dt.timedelta(days=1)]
        elif date:
            sql += " AND a.start_at >= %s AND a.start_at < %s"
            args += [date, date + dt.timedelta(days=1)]
        if therapist_id:
            sql += " AND a.therapist_id=%s"; args.append(therapist_id)
        if status:
            sql += " AND a.status=%s"; args.append(status)
        return db.all(sql + " ORDER BY a.start_at, a.id LIMIT 1500", args)

    @app.get("/api/operations/alerts")
    def operations_alerts(u=Depends(admin)):
        """Operational exceptions and financial reconciliation signals for the active spa."""
        low_stock = db.one("""SELECT COUNT(*) AS count FROM products
                              WHERE spa_id=%s AND is_active AND stock_qty <= low_stock_qty""", (u["spa"],))
        appointment_dues = db.one("""WITH due_rows AS (
            SELECT GREATEST(a.price + COALESCE(a.tax_amount,0)
                     - COALESCE(red.covered,0) - COALESCE(pay.net_paid,0),0) AS due
            FROM appointments a
            LEFT JOIN LATERAL (
              SELECT CASE WHEN r.covered IS NULL THEN a.price ELSE r.covered END AS covered
              FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id
                AND r.reversed_at IS NULL ORDER BY r.id DESC LIMIT 1
            ) red ON TRUE
            LEFT JOIN LATERAL (
              SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                    WHERE rf.payment_id=p.id AND rf.spa_id=p.spa_id),0)) AS net_paid
              FROM payments p WHERE p.appointment_id=a.id AND p.spa_id=a.spa_id
            ) pay ON TRUE
            WHERE a.spa_id=%s AND a.status='completed'
          )
          SELECT COUNT(*) FILTER (WHERE due > 0.01) AS count,
                 COALESCE(SUM(due),0) AS amount FROM due_rows""", (u["spa"],))
        membership_dues = db.one("""SELECT
            (SELECT COUNT(*) FROM customer_plans WHERE spa_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0)
            + (SELECT COUNT(*) FROM plan_topups WHERE spa_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0) AS count,
            COALESCE((SELECT SUM(price_paid) FROM customer_plans WHERE spa_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0),0)
            + COALESCE((SELECT SUM(price_paid) FROM plan_topups WHERE spa_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0),0) AS amount""",
            (u["spa"],u["spa"],u["spa"],u["spa"]))
        expiring = db.one("""SELECT COUNT(*) AS count FROM customer_plans
                             WHERE spa_id=%s AND balance > 0 AND expires_on BETWEEN CURRENT_DATE AND CURRENT_DATE+7""",
                          (u["spa"],))
        invoice_mismatches = db.one("""SELECT COUNT(*) AS count,
             COALESCE(SUM(ABS(ps.total-COALESCE(tenders.gross,0))),0) AS difference
             FROM pos_sales ps
             LEFT JOIN LATERAL (SELECT SUM(p.amount) AS gross FROM payments p
                                WHERE p.pos_sale_id=ps.id AND p.spa_id=ps.spa_id) tenders ON TRUE
             WHERE ps.spa_id=%s AND ABS(ps.total-COALESCE(tenders.gross,0)) > 0.01""", (u["spa"],))
        refund_exceptions = db.one("""SELECT COUNT(*) AS count FROM (
             SELECT p.id FROM payments p
             JOIN payment_refunds r ON r.payment_id=p.id AND r.spa_id=p.spa_id
             WHERE p.spa_id=%s GROUP BY p.id,p.amount
             HAVING SUM(r.amount) > p.amount + 0.01
          ) exceptions""", (u["spa"],))
        tickets = db.one("""SELECT COUNT(*) AS count FROM support_tickets
                            WHERE spa_id=%s AND status NOT IN ('resolved','closed')""", (u["spa"],))
        return {
            "low_stock": int(low_stock["count"]),
            "appointment_dues": {"count": int(appointment_dues["count"]), "amount": float(appointment_dues["amount"])},
            "membership_dues": {"count": int(membership_dues["count"]), "amount": float(membership_dues["amount"])},
            "expiring_memberships": int(expiring["count"]),
            "invoice_mismatches": {"count": int(invoice_mismatches["count"]), "difference": float(invoice_mismatches["difference"])},
            "refund_exceptions": int(refund_exceptions["count"]),
            "open_support_tickets": int(tickets["count"])
        }

    @app.get("/api/dashboard")
    def dashboard(u=Depends(member)):
        today_row = db.one("""SELECT COUNT(*) AS total,
                                      COUNT(*) FILTER (WHERE status='booked') AS booked,
                                      COUNT(*) FILTER (WHERE status='completed') AS completed,
                                      COUNT(*) FILTER (WHERE status='cancelled') AS cancelled,
                                      COUNT(*) FILTER (WHERE status='no_show') AS no_show,
                                      COALESCE(SUM(price) FILTER (WHERE status='completed'),0) AS completed_value
                               FROM appointments WHERE spa_id=%s AND start_at::date=CURRENT_DATE""", (u["spa"],))
        collections = db.one("""SELECT COALESCE(SUM(p.amount),0) AS gross,
                                       COALESCE((SELECT SUM(r.amount) FROM payment_refunds r
                                                 WHERE r.spa_id=%s AND r.refunded_at::date=CURRENT_DATE),0) AS refunds
                                FROM payments p WHERE p.spa_id=%s AND p.received_at::date=CURRENT_DATE""",
                             (u["spa"], u["spa"]))
        customers_today = db.one("SELECT COUNT(*) AS n FROM customers WHERE spa_id=%s AND created_at::date=CURRENT_DATE",
                                 (u["spa"],))["n"]
        total_customers = db.one("SELECT COUNT(*) AS n FROM customers WHERE spa_id=%s", (u["spa"],))["n"]
        monthly = db.all("""WITH months AS (
                               SELECT generate_series(date_trunc('month',CURRENT_DATE)-interval '5 months',
                                                      date_trunc('month',CURRENT_DATE),interval '1 month') AS m),
                             visits AS (
                               SELECT date_trunc('month',start_at) AS m,
                                      COUNT(*) FILTER (WHERE status='completed') AS completed,
                                      COALESCE(SUM(price) FILTER (WHERE status='completed'),0) AS revenue
                               FROM appointments WHERE spa_id=%s AND start_at >= date_trunc('month',CURRENT_DATE)-interval '5 months'
                                 AND start_at < date_trunc('month',CURRENT_DATE)+interval '1 month'
                               GROUP BY 1),
                             customers_month AS (
                               SELECT date_trunc('month',created_at AT TIME ZONE current_setting('TimeZone')) AS m, COUNT(*) AS new_customers
                               FROM customers WHERE spa_id=%s AND created_at >= date_trunc('month',CURRENT_DATE)-interval '5 months'
                                 AND created_at < date_trunc('month',CURRENT_DATE)+interval '1 month'
                               GROUP BY 1)
                             SELECT to_char(months.m,'YYYY-MM') AS month,
                                    COALESCE(visits.completed,0) AS completed,
                                    COALESCE(visits.revenue,0) AS revenue,
                                    COALESCE(customers_month.new_customers,0) AS new_customers
                             FROM months LEFT JOIN visits USING(m) LEFT JOIN customers_month USING(m)
                             ORDER BY months.m""", (u["spa"],u["spa"]))
        upcoming = db.all("""SELECT a.id, a.start_at, a.duration_min, a.price, a.status,
                                    c.name AS customer, c.phone, s.name AS service, t.name AS therapist,
                                    COALESCE(pay.paid_amount,0) AS paid_amount,
                                    CASE WHEN EXISTS (SELECT 1 FROM plan_redemptions r WHERE r.appointment_id=a.id
                                                      AND r.spa_id=a.spa_id AND r.reversed_at IS NULL)
                                         THEN 0 ELSE GREATEST(a.price-COALESCE(pay.paid_amount,0),0) END AS balance_due
                             FROM appointments a JOIN customers c ON c.id=a.customer_id
                             JOIN services s ON s.id=a.service_id JOIN therapists t ON t.id=a.therapist_id
                             LEFT JOIN LATERAL (SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                WHERE rf.payment_id=p.id AND rf.spa_id=p.spa_id),0)) AS paid_amount
                                FROM payments p WHERE p.appointment_id=a.id AND p.spa_id=a.spa_id) pay ON TRUE
                             WHERE a.spa_id=%s AND a.status='booked' AND a.start_at::date=CURRENT_DATE
                               AND a.start_at >= localtimestamp ORDER BY a.start_at LIMIT 10""", (u["spa"],))
        on_shift = db.one("""SELECT COUNT(*) AS n FROM therapists t
                             WHERE t.spa_id=%s AND t.is_active AND (
                               (NOT EXISTS (SELECT 1 FROM therapist_shift_assignments a WHERE a.spa_id=t.spa_id AND a.therapist_id=t.id)
                                AND localtime >= TIME '09:00' AND localtime < TIME '21:00')
                               OR EXISTS (SELECT 1 FROM therapist_shift_assignments a
                                          JOIN shifts sh ON sh.id=a.shift_id AND sh.spa_id=a.spa_id AND sh.is_active
                                          WHERE a.spa_id=t.spa_id AND a.therapist_id=t.id
                                            AND a.day_of_week=((EXTRACT(ISODOW FROM CURRENT_DATE)::int)-1)
                                            AND localtime >= sh.start_time AND localtime < sh.end_time)
                             )""", (u["spa"],))["n"]
        today_shifts = db.all("""SELECT t.id AS therapist_id, t.name AS therapist, t.phone, sh.name AS shift,
                                         to_char(sh.start_time,'HH24:MI') AS start_time, to_char(sh.end_time,'HH24:MI') AS end_time,
                                         (localtime >= sh.start_time AND localtime < sh.end_time) AS on_duty,
                                         (SELECT COUNT(*) FROM appointments ap WHERE ap.spa_id=t.spa_id AND ap.therapist_id=t.id
                                            AND ap.start_at::date=CURRENT_DATE AND ap.status IN ('booked','completed')) AS bookings
                                  FROM therapist_shift_assignments a
                                  JOIN therapists t ON t.id=a.therapist_id AND t.spa_id=a.spa_id AND t.is_active
                                  JOIN shifts sh ON sh.id=a.shift_id AND sh.spa_id=a.spa_id AND sh.is_active
                                  WHERE a.spa_id=%s AND a.day_of_week=((EXTRACT(ISODOW FROM CURRENT_DATE)::int)-1)
                                  ORDER BY sh.start_time, lower(t.name)""", (u["spa"],))
        team_performance = db.all("""SELECT t.id AS therapist_id, t.name AS therapist,
                                             COUNT(a.id) FILTER (WHERE a.status='booked') AS booked,
                                             COUNT(a.id) FILTER (WHERE a.status='completed') AS completed,
                                             COUNT(a.id) FILTER (WHERE a.status='cancelled') AS cancelled,
                                             COUNT(a.id) FILTER (WHERE a.status='no_show') AS no_show,
                                             COALESCE(SUM(a.price) FILTER (WHERE a.status='completed'),0) AS revenue
                                      FROM therapists t
                                      LEFT JOIN appointments a ON a.therapist_id=t.id AND a.spa_id=t.spa_id
                                           AND a.start_at::date=CURRENT_DATE
                                      WHERE t.spa_id=%s AND t.is_active
                                      GROUP BY t.id, t.name
                                      HAVING COUNT(a.id) > 0
                                      ORDER BY revenue DESC, completed DESC, lower(t.name)""", (u["spa"],))
        return {"date": db.one("SELECT CURRENT_DATE AS day")["day"], "today": today_row,
                "today_shifts": today_shifts, "team_performance": team_performance,
                "collections": {"gross": float(collections["gross"]), "refunds": float(collections["refunds"]),
                                "net": float(collections["gross"]-collections["refunds"])},
                "customers_today": customers_today, "total_customers": total_customers,
                "therapists_on_shift": on_shift, "monthly": monthly, "upcoming": upcoming}

    @app.post("/api/appointments", status_code=201)
    def add_appointment(b: AppointmentIn, u=Depends(member)):
        if b.use_sold_package and not b.sell_package_id:
            raise HTTPException(422, "Choose a membership package before using it for this appointment")
        if b.sell_package_id and (b.plan_type or b.plan_id):
            raise HTTPException(422, "Sell a new package or deduct an existing membership, not both")
        if b.collect_amount is not None and not b.complete_now:
            raise HTTPException(422, "A payment can only be collected when completing the appointment")
        if (b.collect_amount is None) != (b.collect_method is None):
            raise HTTPException(422, "Choose both the amount and payment method, or neither")
        if b.use_sold_package and not b.complete_now and b.collect_amount is not None:
            raise HTTPException(422, "A membership-covered appointment cannot collect a separate amount here")
        try:
            with db.tx() as t:
                aid = insert_appointment(t, b, u["spa"])
                a = t.one("SELECT * FROM appointments WHERE id=%s", (aid,))
                deduction = None
                package_id = None
                if b.sell_package_id:
                    package_id = assign_package(t, b.customer_id, u["spa"], AssignPlanIn(
                        package_id=b.sell_package_id, paid=b.sell_package_paid,
                        payment_method=b.sell_package_method))
                    if b.use_sold_package:
                        pkg = t.one("SELECT plan_type FROM customer_plans WHERE id=%s AND customer_id=%s AND spa_id=%s",
                                    (package_id, b.customer_id, u["spa"]))
                        deduction = deduct_plan(t, a, pkg["plan_type"], None, u["spa"], True,
                                                by=u["id"], plan_id=package_id)
                elif b.plan_type:
                    deduction = deduct_plan(t, a, b.plan_type, b.deduct_amount, u["spa"], True,
                                            by=u["id"], plan_id=b.plan_id)

                if b.complete_now:
                    t.run("UPDATE appointments SET status='completed', updated_at=now() WHERE id=%s", (aid,))

                payment = None
                if b.collect_amount is not None:
                    due = payment_due(t, a, u["spa"])
                    if float(b.collect_amount) - due > 0.005:
                        raise HTTPException(409, f"Payment exceeds the outstanding balance of Rs {due:.2f}")
                    pid = t.insert("""INSERT INTO payments(spa_id,appointment_id,customer_id,amount,method,received_by)
                                      VALUES(%s,%s,%s,%s,%s,%s)""",
                                   (u["spa"], aid, b.customer_id, b.collect_amount, b.collect_method, u["id"]))
                    payment = {"id": pid, "receipt_number": f"SP-{pid:06d}",
                               "balance_due": round(due - float(b.collect_amount), 2)}
                return {"id": aid, "plan_deduction": deduction, "membership_id": package_id, "payment": payment}
        except pgerr.ExclusionViolation:
            raise HTTPException(409, SLOT_TAKEN)

    @app.put("/api/appointments/{aid}")
    def edit_appointment(aid: int, b: AppointmentIn, u=Depends(member)):
        """Reschedule / change an appointment. Only while still 'booked': completed ones feed payroll."""
        with db.tx() as t:
            a = t.one("SELECT * FROM appointments WHERE id=%s AND spa_id=%s FOR UPDATE", (aid, u["spa"]))
            if not a:
                raise HTTPException(404, "Appointment not found")
            if a["status"] != "booked":
                raise HTTPException(409, "Only booked appointments can be edited; change the status first")
            th, sv, start = resolve_slot(t, b, u["spa"])
            # explicit price wins; a different service takes its list price; otherwise keep what was agreed
            price = b.price if b.price is not None else (sv["price"] if sv["id"] != a["service_id"] else a["price"])
            off, dtype, dval = a.get("discount") or 0, a.get("discount_type"), a.get("discount_value")
            if b.discount_type is not None:  # discount changed: work from the list (or typed) price again
                base = b.price if b.price is not None else (sv["price"] if sv["id"] != a["service_id"]
                                                            else float(a["price"]) + float(off))
                price, off, dtype, dval = apply_discount(base, b)
            # the same rule for the length
            minutes = b.duration_min or (sv["duration_min"] if sv["id"] != a["service_id"] else a["duration_min"])
            collected = t.one("""SELECT COALESCE(SUM(p.amount-COALESCE((SELECT SUM(r.amount) FROM payment_refunds r
                                  WHERE r.payment_id=p.id AND r.spa_id=p.spa_id),0)),0) AS paid
                                  FROM payments p WHERE p.appointment_id=%s AND p.spa_id=%s""", (aid,u["spa"]))["paid"]
            apply_tax = bool(a.get("tax_applied")) if b.apply_tax is None else b.apply_tax
            if b.apply_tax is False and b.tax_rate not in (None, Decimal("0")):
                raise HTTPException(422, "A tax rate cannot be supplied when apply_tax=false")
            if b.apply_tax is None and b.tax_rate not in (None, Decimal("0")) and not a.get("tax_applied"):
                raise HTTPException(422, "Set apply_tax=true to enable appointment tax")
            tax_rate = (Decimal(str(a.get("tax_rate") or 0)) if b.tax_rate is None else b.tax_rate) if apply_tax else Decimal("0")
            tax_amount = (Decimal(str(price)) * tax_rate / Decimal("100")).quantize(Decimal("0.01")) if apply_tax else Decimal("0.00")
            if float(collected) - (float(price) + float(tax_amount)) > 0.005:
                raise HTTPException(409, "Refund the excess payment before reducing this appointment total")
            try:
                t.run("""UPDATE appointments SET customer_id=%s,therapist_id=%s,service_id=%s,start_at=%s,
                         duration_min=%s,price=%s,notes=%s,discount=%s,discount_type=%s,discount_value=%s,
                         tax_applied=%s,tax_rate=%s,tax_amount=%s,updated_at=now() WHERE id=%s""",
                      (b.customer_id, th["id"], sv["id"], start, minutes, price, b.notes, off, dtype, dval,
                       apply_tax, tax_rate if apply_tax else Decimal("0"), tax_amount, aid))
            except pgerr.ExclusionViolation:
                raise HTTPException(409, SLOT_TAKEN)
            # a membership taken at booking follows the edit: the old amount goes back and the new one is taken,
            # unless staff had typed their own amount (then it is left alone)
            r = t.one("""SELECT * FROM plan_redemptions WHERE appointment_id=%s AND spa_id=%s AND reversed_at IS NULL""",
                      (aid, u["spa"]))
            if r:
                auto = round(a["duration_min"] / 60.0, 2) if r["unit"] == "hours" else round(float(a["price"]), 2)
                new = round(minutes / 60.0, 2) if r["unit"] == "hours" else round(float(price), 2)
                changed_customer = b.customer_id != a["customer_id"]
                if changed_customer or (round(float(r["amount"]), 2) == auto and new != auto):
                    reverse_plan(t, aid, u["spa"])
                    fresh = t.one("SELECT * FROM appointments WHERE id=%s", (aid,))
                    deduct_plan(t, fresh, r["unit"], None if changed_customer or round(float(r["amount"]), 2) == auto else float(r["amount"]),
                                u["spa"], r["at_booking"], plan_id=None if changed_customer else r["plan_id"])
        return {"id": aid}

    def deduct_plan(t, a: dict, plan_type: str, deduct_amount, spa: int, at_booking: bool = False,
                    partial: bool = False, by=None, plan_id=None) -> dict:
        """Take the visit's hours (or rupees) from the customer's oldest active plan with enough balance."""
        already_paid = t.one("""SELECT 1 FROM payments p WHERE p.appointment_id=%s AND p.spa_id=%s
                                 AND p.amount > COALESCE((SELECT SUM(r.amount) FROM payment_refunds r
                                                          WHERE r.payment_id=p.id AND r.spa_id=p.spa_id),0)
                                 LIMIT 1""", (a["id"], spa))
        if already_paid:
            raise HTTPException(409, "Payment has already been collected; refund it before using a prepaid plan")
        amount = round(a["duration_min"] / 60.0, 2) if plan_type == "hours" else round(float(a["price"]), 2)
        if deduct_amount is not None:
            amount = round(deduct_amount, 2)
        covered = None
        if plan_id:  # the membership staff picked
            plan = t.one("SELECT * FROM customer_plans WHERE id=%s AND customer_id=%s AND spa_id=%s FOR UPDATE",
                         (plan_id, a["customer_id"], spa))
            if not plan:
                raise HTTPException(404, "That membership does not belong to this customer")
            if plan["expires_on"] and dt.date.fromisoformat(str(plan["expires_on"])[:10]) < dt.date.today():
                raise HTTPException(409, f"{plan['name']} expired on {plan['expires_on']}")
            if not plan["paid_at"]:
                raise HTTPException(409, f"Payment for {plan['name']} is still pending; collect it before using this membership")
            if plan["plan_type"] != plan_type:
                plan_type = plan["plan_type"]
                amount = round(a["duration_min"] / 60.0, 2) if plan_type == "hours" else round(float(a["price"]), 2)
                if deduct_amount is not None and plan_type == "hours":
                    amount = round(deduct_amount, 2)
            bal = float(plan["balance"])
            if bal < amount:
                if not partial or bal <= 0:
                    raise HTTPException(409, f"Only {bal:g} {'hrs' if plan_type == 'hours' else 'Rs'} left on {plan['name']}"
                                             f" (needs {amount:g}); use what is left and collect the rest")
                covered = round(float(a["price"]) * bal / amount, 2) if amount else 0
                amount = round(bal, 2)
        else:
            plan = t.one("""SELECT * FROM customer_plans
                            WHERE customer_id=%s AND spa_id=%s AND plan_type=%s AND paid_at IS NOT NULL
                              AND balance >= %s AND (expires_on IS NULL OR expires_on >= CURRENT_DATE)
                            ORDER BY created_at, id LIMIT 1 FOR UPDATE""", (a["customer_id"], spa, plan_type, amount))
        if not plan and partial:
            plan = t.one("""SELECT * FROM customer_plans
                            WHERE customer_id=%s AND spa_id=%s AND plan_type=%s AND paid_at IS NOT NULL
                              AND balance > 0 AND (expires_on IS NULL OR expires_on >= CURRENT_DATE)
                            ORDER BY balance DESC, id LIMIT 1 FOR UPDATE""", (a["customer_id"], spa, plan_type))
            if plan:
                full = amount
                amount = round(float(plan["balance"]), 2)
                covered = round(float(a["price"]) * amount / full, 2) if full else 0
        if not plan:
            raise HTTPException(409, f"No active {'hours' if plan_type == 'hours' else 'rupees'} plan has enough balance for this appointment")
        t.run("UPDATE customer_plans SET balance=balance-%s WHERE id=%s", (amount, plan["id"]))
        t.insert("""INSERT INTO plan_redemptions(plan_id,appointment_id,spa_id,amount,unit,at_booking,covered,created_by)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
                 (plan["id"], a["id"], spa, amount, plan_type, at_booking, covered, by))
        return {"plan_id": plan["id"], "plan_name": plan["name"], "amount": amount, "unit": plan_type,
                "balance_due": round(float(a["price"]) + float(a.get("tax_amount") or 0) - covered, 2) if covered is not None else 0,
                "remaining_balance": round(float(plan["balance"]) - amount, 2)}

    def reverse_plan(t, aid: int, spa: int) -> None:
        r = t.one("""SELECT * FROM plan_redemptions WHERE appointment_id=%s AND spa_id=%s AND reversed_at IS NULL FOR UPDATE""",
                  (aid, spa))
        if r:
            t.run("UPDATE customer_plans SET balance=balance+%s WHERE id=%s", (r["amount"], r["plan_id"]))
            t.run("UPDATE plan_redemptions SET reversed_at=now() WHERE id=%s", (r["id"],))

    @app.delete("/api/appointments/{aid}/plan", status_code=204)
    def drop_plan(aid: int, u=Depends(member)):
        """Undo a membership deduction: the balance goes back and the appointment is unpaid again."""
        with db.tx() as t:
            if not t.one("SELECT 1 FROM appointments WHERE id=%s AND spa_id=%s FOR UPDATE", (aid, u["spa"])):
                raise HTTPException(404, "Appointment not found")
            reverse_plan(t, aid, u["spa"])

    @app.post("/api/appointments/{aid}/plan")
    def use_plan(aid: int, b: StatusIn, u=Depends(member)):
        """Pay a booked appointment from a plan now (hours / rupees come off at booking; cancel or no-show returns them)."""
        with db.tx() as t:
            a = t.one("SELECT * FROM appointments WHERE id=%s AND spa_id=%s FOR UPDATE", (aid, u["spa"]))
            if not a:
                raise HTTPException(404, "Appointment not found")
            if a["status"] in ("cancelled", "no_show"):
                raise HTTPException(409, "This appointment was cancelled")
            if not b.plan_type:
                raise HTTPException(422, "Choose hours or rupees")
            reverse_plan(t, aid, u["spa"])  # changing the amount: put back the old deduction first
            return {"id": aid, "plan_deduction": deduct_plan(t, a, b.plan_type, b.deduct_amount, u["spa"], a["status"] == "booked", b.partial, u["id"], b.plan_id)}

    @app.patch("/api/appointments/{aid}/status")
    def set_status(aid: int, b: StatusIn, u=Depends(member)):
        try:
            with db.tx() as t:
                a = t.one("SELECT * FROM appointments WHERE id=%s AND spa_id=%s FOR UPDATE", (aid, u["spa"]))
                if not a:
                    raise HTTPException(404, "Appointment not found")
                if a["status"] == b.status:
                    return {"id": aid, "status": b.status, "plan_deduction": None}

                deduction = None
                held = t.one("SELECT 1 FROM plan_redemptions WHERE appointment_id=%s AND spa_id=%s AND reversed_at IS NULL",
                             (aid, u["spa"]))
                if b.status in ("cancelled", "no_show"):
                    if not b.keep_plan:
                        reverse_plan(t, aid, u["spa"])  # the visit did not happen: hours / rupees go back
                elif b.status == "booked" and a["status"] == "completed":
                    # reopening: a deduction made at completion goes back; one made at booking stays
                    t.run("""UPDATE customer_plans p SET balance=p.balance+r.amount FROM plan_redemptions r
                             WHERE r.plan_id=p.id AND r.appointment_id=%s AND r.spa_id=%s AND r.reversed_at IS NULL
                               AND NOT r.at_booking""", (aid, u["spa"]))
                    t.run("""UPDATE plan_redemptions SET reversed_at=now() WHERE appointment_id=%s AND spa_id=%s
                             AND reversed_at IS NULL AND NOT at_booking""", (aid, u["spa"]))
                elif b.status == "completed" and b.plan_type and not held:
                    deduction = deduct_plan(t, a, b.plan_type, b.deduct_amount, u["spa"], False, b.partial, u["id"], b.plan_id)
                payment = None
                if b.collect_amount is not None:
                    if b.status != "completed":
                        raise HTTPException(422, "Payments can only be collected when completing an appointment")
                    if not b.collect_method:
                        raise HTTPException(422, "Choose a payment method")
                    if b.plan_type:
                        raise HTTPException(409, "Choose either a membership deduction or a direct payment, not both")
                    due = payment_due(t, a, u["spa"])
                    if float(b.collect_amount) - due > 0.005:
                        raise HTTPException(409, f"Payment exceeds the outstanding balance of Rs {due:.2f}")
                    pid = t.insert("""INSERT INTO payments(spa_id,appointment_id,customer_id,amount,method,received_by)
                                      VALUES(%s,%s,%s,%s,%s,%s)""",
                                   (u["spa"], aid, a["customer_id"], b.collect_amount, b.collect_method, u["id"]))
                    payment = {"id": pid, "receipt_number": f"SP-{pid:06d}",
                               "balance_due": round(due - float(b.collect_amount), 2)}
                t.run("UPDATE appointments SET status=%s, updated_at=now() WHERE id=%s", (b.status, aid))
        except pgerr.ExclusionViolation:
            raise HTTPException(409, SLOT_TAKEN)
        return {"id": aid, "status": b.status, "plan_deduction": deduction, "payment": payment}

    # ---- appointment payments ------------------------------------------
    def payment_due(t, appointment: dict, spa: int) -> float:
        prepaid = t.one("SELECT covered FROM plan_redemptions WHERE appointment_id=%s AND spa_id=%s AND reversed_at IS NULL",
                        (appointment["id"], spa))
        paid = t.one("""SELECT COALESCE(SUM(p.amount-COALESCE((SELECT SUM(r.amount) FROM payment_refunds r
                              WHERE r.payment_id=p.id AND r.spa_id=p.spa_id),0)),0) AS total
                         FROM payments p WHERE p.appointment_id=%s AND p.spa_id=%s""",
                     (appointment["id"], spa))["total"]
        covered = float(appointment["price"]) if prepaid and prepaid["covered"] is None else float(prepaid["covered"]) if prepaid else 0.0
        gross = float(appointment["price"]) + float(appointment.get("tax_amount") or 0)
        return max(round(gross-covered-float(paid), 2), 0.0)

    # ---- POS catalogue and checkout -------------------------------------
    @app.get("/api/products")
    def products(include_inactive: bool = False, u=Depends(member)):
        show_all = include_inactive and u["role"] in ("admin", "superadmin")
        return db.all("""SELECT id, name, sku, category, price, cost_price, stock_qty, low_stock_qty, is_active,
                                stock_qty <= low_stock_qty AS low_stock
                         FROM products WHERE spa_id=%s AND (%s OR is_active)
                         ORDER BY NOT is_active, lower(name), id""", (u["spa"], show_all))

    @app.post("/api/products", status_code=201)
    def add_product(b: ProductIn, u=Depends(admin)):
        sku = (b.sku or "").strip() or None
        name = b.name.strip()
        if not name:
            raise HTTPException(422, "Product name is required")
        try:
            with db.tx() as t:
                pid = t.insert("""INSERT INTO products(spa_id,name,sku,category,price,cost_price,stock_qty,low_stock_qty,is_active)
                                  VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                               (u["spa"], name, sku, (b.category or "").strip() or None, b.price, b.cost_price,
                                b.stock_qty, b.low_stock_qty, b.is_active))
                if b.stock_qty > 0:
                    t.insert("""INSERT INTO product_stock_movements(spa_id,product_id,movement_type,quantity_delta,note,created_by)
                                VALUES(%s,%s,'opening',%s,'Opening stock',%s)""", (u["spa"], pid, b.stock_qty, u["id"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A product with this SKU already exists")
        return {"id": pid}

    @app.put("/api/products/{pid}")
    def edit_product(pid: int, b: ProductIn, u=Depends(admin)):
        sku = (b.sku or "").strip() or None
        name = b.name.strip()
        if not name:
            raise HTTPException(422, "Product name is required")
        try:
            with db.tx() as t:
                p = t.one("SELECT * FROM products WHERE id=%s AND spa_id=%s FOR UPDATE", (pid, u["spa"]))
                if not p:
                    raise HTTPException(404, "Product not found")
                delta = b.stock_qty - Decimal(str(p["stock_qty"]))
                t.run("""UPDATE products SET name=%s,sku=%s,category=%s,price=%s,cost_price=%s,stock_qty=%s,
                                  low_stock_qty=%s,is_active=%s,updated_at=now()
                         WHERE id=%s AND spa_id=%s""",
                      (name, sku, (b.category or "").strip() or None, b.price, b.cost_price, b.stock_qty,
                       b.low_stock_qty, b.is_active, pid, u["spa"]))
                if delta:
                    t.insert("""INSERT INTO product_stock_movements(spa_id,product_id,movement_type,quantity_delta,note,created_by)
                                VALUES(%s,%s,'adjustment',%s,'Stock changed while editing product',%s)""",
                             (u["spa"], pid, delta, u["id"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A product with this SKU already exists")
        return {"id": pid}

    @app.post("/api/products/{pid}/stock")
    def adjust_product_stock(pid: int, b: ProductStockIn, u=Depends(admin)):
        if not b.quantity_delta:
            raise HTTPException(422, "Enter a non-zero stock adjustment")
        with db.tx() as t:
            p = t.one("SELECT stock_qty FROM products WHERE id=%s AND spa_id=%s FOR UPDATE", (pid, u["spa"]))
            if not p:
                raise HTTPException(404, "Product not found")
            next_qty = Decimal(str(p["stock_qty"])) + b.quantity_delta
            if next_qty < 0:
                raise HTTPException(409, "Stock cannot become negative")
            t.run("UPDATE products SET stock_qty=%s,updated_at=now() WHERE id=%s AND spa_id=%s",
                  (next_qty, pid, u["spa"]))
            t.insert("""INSERT INTO product_stock_movements(spa_id,product_id,movement_type,quantity_delta,note,created_by)
                        VALUES(%s,%s,'adjustment',%s,%s,%s)""",
                     (u["spa"], pid, b.quantity_delta, b.reason.strip(), u["id"]))
        return {"id": pid, "stock_qty": next_qty}

    @app.get("/api/products/{pid}/stock-movements")
    def product_stock_movements(pid: int, date_from: dt.date | None = Query(None, alias="from"),
                                date_to: dt.date | None = Query(None, alias="to"),
                                limit: int = Query(100, ge=1, le=500),
                                offset: int = Query(0, ge=0, le=100000), u=Depends(admin)):
        """Auditable product ledger. Running balances include earlier movements even when a date filter is applied."""
        if date_from and date_to and date_from > date_to:
            raise HTTPException(422, "From date must be on or before to date")
        if not db.one("SELECT 1 FROM products WHERE id=%s AND spa_id=%s", (pid, u["spa"])):
            raise HTTPException(404, "Product not found")
        return db.all("""WITH ledger AS (
                           SELECT m.id,m.movement_type,m.quantity_delta,m.reference,m.note,m.created_at,
                                  COALESCE(actor.username,'System') AS created_by,
                                  SUM(m.quantity_delta) OVER (ORDER BY m.created_at,m.id
                                      ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS balance_after
                           FROM product_stock_movements m
                           LEFT JOIN users actor ON actor.id=m.created_by
                           WHERE m.spa_id=%s AND m.product_id=%s
                         )
                         SELECT *,COUNT(*) OVER() AS total_count FROM ledger
                         WHERE (%s IS NULL OR created_at::date >= %s)
                           AND (%s IS NULL OR created_at::date <= %s)
                         ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s""",
                      (u["spa"], pid, date_from, date_from, date_to, date_to, limit, offset))

    @app.get("/api/pos/appointments")
    def pos_appointments(customer_id: int, u=Depends(member)):
        if not db.one("SELECT 1 FROM customers WHERE id=%s AND spa_id=%s", (customer_id, u["spa"])):
            raise HTTPException(404, "Customer not found")
        return db.all("""SELECT a.id,a.customer_id,a.start_at,a.status,a.price,a.duration_min,
                                a.tax_applied,a.tax_rate,a.tax_amount,
                                s.name AS service,t.name AS therapist,
                                GREATEST(a.price+COALESCE(a.tax_amount,0)-COALESCE(pay.paid_amount,0)-COALESCE(red.covered,0),0) AS balance_due
                         FROM appointments a JOIN services s ON s.id=a.service_id
                         JOIN therapists t ON t.id=a.therapist_id
                         LEFT JOIN LATERAL (
                           SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                             WHERE rf.payment_id=p.id AND rf.spa_id=p.spa_id),0)) AS paid_amount
                           FROM payments p WHERE p.appointment_id=a.id AND p.spa_id=a.spa_id
                         ) pay ON TRUE
                         LEFT JOIN LATERAL (
                           SELECT CASE WHEN r.covered IS NULL THEN a.price ELSE r.covered END AS covered
                           FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id
                             AND r.reversed_at IS NULL ORDER BY r.created_at DESC,r.id DESC LIMIT 1
                         ) red ON TRUE
                         WHERE a.customer_id=%s AND a.spa_id=%s AND a.status IN ('booked','completed')
                           AND NOT EXISTS (SELECT 1 FROM pos_sales ps WHERE ps.appointment_id=a.id AND ps.spa_id=a.spa_id)
                         ORDER BY a.start_at DESC LIMIT 100""", (customer_id, u["spa"]))

    def pos_invoice_response(sale_id: int, u):
        sale = db.one("""SELECT ps.*, c.name AS customer, c.phone, sp.name AS spa_name, sp.logo_data_url,
                                sp.address AS spa_address, sp.gstin, sp.contact_phone, sp.contact_email
                         FROM pos_sales ps LEFT JOIN customers c ON c.id=ps.customer_id AND c.spa_id=ps.spa_id
                         JOIN spas sp ON sp.id=ps.spa_id
                         WHERE ps.id=%s AND ps.spa_id=%s""", (sale_id, u["spa"]))
        if not sale:
            raise HTTPException(404, "Invoice not found")
        items = db.all("""SELECT item_type,description,quantity,unit_price,discount_amount,tax_amount,line_total
                          FROM pos_sale_items WHERE sale_id=%s AND spa_id=%s ORDER BY id""", (sale_id, u["spa"]))
        tenders = db.all("""SELECT method,reference,amount FROM payments
                            WHERE pos_sale_id=%s AND spa_id=%s ORDER BY received_at,id""", (sale_id, u["spa"]))
        name = payroll.file_name(u["spa_name"], "Invoice", sale["invoice_number"])
        return Response(payroll.pos_invoice_pdf(sale, items, tenders, u["spa_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @app.get("/api/pos/sales/{sale_id}/invoice")
    def pos_sale_invoice(sale_id: int, u=Depends(member)):
        return pos_invoice_response(sale_id, u)

    @app.get("/api/pos/sales")
    def pos_sales(received_on: dt.date | None = None, from_date: dt.date | None = None,
                  to_date: dt.date | None = None, q: str = "", u=Depends(member)):
        # Preserve the legacy single-day default while allowing bounded invoice-history searches.
        if from_date is None and to_date is None:
            day = received_on or db.one("SELECT CURRENT_DATE AS d")["d"]
            from_date = to_date = day
        elif from_date is None:
            from_date = to_date
        elif to_date is None:
            to_date = from_date
        if from_date > to_date:
            raise HTTPException(422, "from_date must be on or before to_date")
        term = q.strip()[:120]
        pattern = f"%{term}%"
        return db.all("""SELECT ps.id,ps.invoice_number,ps.created_at,ps.subtotal,ps.discount,ps.tax_amount,
                                 ps.tip_amount,ps.total,c.name AS customer,COUNT(i.id) AS item_count
                          FROM pos_sales ps LEFT JOIN customers c ON c.id=ps.customer_id AND c.spa_id=ps.spa_id
                          LEFT JOIN pos_sale_items i ON i.sale_id=ps.id AND i.spa_id=ps.spa_id
                          WHERE ps.spa_id=%s AND ps.created_at::date >= %s AND ps.created_at::date <= %s
                            AND (%s = '' OR ps.invoice_number ILIKE %s OR COALESCE(c.name,'') ILIKE %s)
                          GROUP BY ps.id,c.name ORDER BY ps.created_at DESC LIMIT 500""",
                       (u["spa"], from_date, to_date, term, pattern, pattern))

    @app.post("/api/pos/checkout", status_code=201)
    def pos_checkout(b: PosCheckoutIn, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), u=Depends(member)):
        money = payroll.money
        with db.tx() as t:
            cached, idem_id = begin_idempotency(t, u, "POST /api/pos/checkout", idempotency_key, b)
            if cached is not None:
                return cached
            appointment = None
            appointment_due = Decimal("0.00")
            customer_id = b.customer_id
            if b.appointment_id:
                appointment = t.one("""SELECT a.*,s.name AS service,t.name AS therapist
                                        FROM appointments a JOIN services s ON s.id=a.service_id
                                        JOIN therapists t ON t.id=a.therapist_id
                                        WHERE a.id=%s AND a.spa_id=%s FOR UPDATE OF a""",
                                     (b.appointment_id, u["spa"]))
                if not appointment:
                    raise HTTPException(404, "Appointment not found")
                if appointment["status"] in ("cancelled", "no_show"):
                    raise HTTPException(409, "Cancelled or no-show appointments cannot be checked out")
                if customer_id is not None and customer_id != appointment["customer_id"]:
                    raise HTTPException(409, "The selected appointment belongs to a different customer")
                customer_id = appointment["customer_id"]
                if t.one("SELECT 1 FROM pos_sales WHERE appointment_id=%s AND spa_id=%s", (b.appointment_id, u["spa"])):
                    raise HTTPException(409, "This appointment already has a POS invoice")
                appointment_due = money(payment_due(t, appointment, u["spa"]))
                if appointment.get("tax_amount") and money(appointment.get("tax_amount")) > 0:
                    raise HTTPException(422, "This appointment already has a tax snapshot. Use its appointment payment receipt instead of creating a second POS tax invoice.")

            if b.packages and customer_id is None:
                raise HTTPException(422, "Choose a customer before selling a membership")
            if customer_id is None:
                walkin_phone = f"WALKIN-{u['spa']}"
                walkin = t.one("SELECT id FROM customers WHERE spa_id=%s AND phone=%s FOR UPDATE",
                               (u["spa"], walkin_phone))
                customer_id = walkin["id"] if walkin else t.insert(
                    "INSERT INTO customers(spa_id,name,phone,notes) VALUES(%s,'Walk-in customer',%s,'POS walk-in profile')",
                    (u["spa"], walkin_phone))
            elif not t.one("SELECT id FROM customers WHERE id=%s AND spa_id=%s FOR UPDATE", (customer_id, u["spa"])):
                raise HTTPException(404, "Customer not found")

            cart = []
            if appointment:
                cart.append({"item_type":"appointment","description":appointment["service"],
                             "appointment_id":appointment["id"],"product_id":None,"package_id":None,
                             "quantity":Decimal("1"),"unit_price":appointment_due,"gross":appointment_due,
                             "stock":None,"package":None})
            for line in b.products:
                product = t.one("SELECT * FROM products WHERE id=%s AND spa_id=%s AND is_active FOR UPDATE",
                                (line.product_id, u["spa"]))
                if not product:
                    raise HTTPException(404, f"Product {line.product_id} is unavailable")
                qty = line.quantity.quantize(Decimal("0.001"))
                stock = Decimal(str(product["stock_qty"]))
                if qty > stock:
                    raise HTTPException(409, f"Only {stock} units of {product['name']} are in stock")
                unit = money(product["price"])
                cart.append({"item_type":"product","description":product["name"],"appointment_id":None,
                             "product_id":product["id"],"package_id":None,"quantity":qty,"unit_price":unit,
                             "cost_price":money(product["cost_price"]),"gross":money(unit*qty),"stock":product,"package":None})
            for line in b.packages:
                package = t.one("SELECT * FROM plan_packages WHERE id=%s AND spa_id=%s AND is_active FOR UPDATE",
                                (line.package_id, u["spa"]))
                if not package:
                    raise HTTPException(404, f"Membership package {line.package_id} is unavailable")
                unit = money(package["price"])
                for _ in range(line.quantity):
                    cart.append({"item_type":"membership","description":package["name"],"appointment_id":None,
                                 "product_id":None,"package_id":package["id"],"quantity":Decimal("1"),
                                 "unit_price":unit,"gross":unit,"stock":None,"package":package})
            if not cart:
                raise HTTPException(422, "Add an appointment, retail product or membership to the invoice")

            subtotal = money(sum((x["gross"] for x in cart), Decimal("0")))
            if b.discount_type == "percent":
                discount = money(subtotal * b.discount_value / Decimal("100"))
            elif b.discount_type == "amount":
                discount = money(b.discount_value)
            else:
                discount = Decimal("0.00")
            if discount > subtotal:
                raise HTTPException(422, "Discount cannot exceed the invoice subtotal")

            discount_left = discount
            for index, line in enumerate(cart):
                if index == len(cart)-1:
                    line_discount = discount_left
                elif subtotal > 0:
                    line_discount = min(money(discount * line["gross"] / subtotal), line["gross"])
                else:
                    line_discount = Decimal("0.00")
                line["discount"] = line_discount
                line["net"] = money(line["gross"] - line_discount)
                discount_left = money(discount_left - line_discount)

            taxable = money(subtotal - discount)
            tax = money(taxable * b.tax_rate / Decimal("100"))
            tip = money(b.tip_amount)
            total = money(taxable + tax + tip)
            tender_total = money(sum((x.amount for x in b.payments), Decimal("0")))
            if total > 0 and abs(tender_total - total) > Decimal("0.01"):
                raise HTTPException(422, f"Payment split must equal the invoice total of Rs {total:.2f}")
            if total == 0 and tender_total != 0:
                raise HTTPException(422, "A zero-value invoice cannot accept a payment")

            appointment_discount = sum((x["discount"] for x in cart if x["item_type"] == "appointment"), Decimal("0"))
            appointment_balance = money(max(Decimal("0"), appointment_due - appointment_discount))
            if appointment_discount > appointment_due:
                raise HTTPException(409, "Appointment discount exceeds the amount still due")

            sid = t.insert("""INSERT INTO pos_sales(spa_id,customer_id,appointment_id,subtotal,discount,tax_rate,tax_amount,
                                                        tip_amount,total,notes,created_by)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                           (u["spa"],customer_id,b.appointment_id,subtotal,discount,b.tax_rate,tax,tip,total,
                            (b.notes or "").strip() or None,u["id"]))
            invoice_no = f"INV-{sid:06d}"
            t.run("UPDATE pos_sales SET invoice_number=%s WHERE id=%s", (invoice_no,sid))

            if appointment:
                if appointment_discount:
                    old_discount = money(appointment.get("discount") or 0)
                    t.run("""UPDATE appointments SET price=price-%s, discount=discount+%s,
                                      discount_type='amount', discount_value=%s,
                                      status='completed', updated_at=now() WHERE id=%s AND spa_id=%s""",
                          (appointment_discount,appointment_discount,old_discount+appointment_discount,
                           appointment["id"],u["spa"]))
                else:
                    t.run("UPDATE appointments SET status='completed',updated_at=now() WHERE id=%s AND spa_id=%s",
                          (appointment["id"],u["spa"]))

            plan_method = b.payments[0].method if b.payments and len({x.method for x in b.payments}) == 1 else None
            item_tax_left = tax
            plan_ids = []
            service_remaining = appointment_balance
            for index, line in enumerate(cart):
                if index == len(cart)-1:
                    line_tax = item_tax_left
                elif taxable > 0:
                    line_tax = min(money(tax * line["net"] / taxable), item_tax_left)
                else:
                    line_tax = Decimal("0.00")
                item_tax_left = money(item_tax_left - line_tax)

                plan_id = None
                if line["item_type"] == "membership":
                    pk = line["package"]
                    expires = dt.date.today() + dt.timedelta(days=int(pk["validity_days"])) if pk["validity_days"] else None
                    plan_id = t.insert("""INSERT INTO customer_plans(customer_id,spa_id,name,plan_type,purchased_amount,balance,
                                                                        expires_on,notes,price_paid,paid_at,package_id,payment_method)
                                          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,now(),%s,%s)""",
                                       (customer_id,u["spa"],pk["name"],pk["plan_type"],pk["amount"],pk["amount"],expires,
                                        "Sold on POS invoice " + invoice_no,line["net"],pk["id"],plan_method))
                    plan_ids.append(plan_id)

                t.insert("""INSERT INTO pos_sale_items(sale_id,spa_id,item_type,description,appointment_id,product_id,
                                                        package_id,customer_plan_id,quantity,unit_price,cost_price,discount_amount,tax_amount,line_total)
                            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                         (sid,u["spa"],line["item_type"],line["description"],line["appointment_id"],line["product_id"],
                          line["package_id"],plan_id,line["quantity"],line["unit_price"],line.get("cost_price", Decimal("0")),
                          line["discount"],line_tax,money(line["net"]+line_tax)))
                if line["item_type"] == "product":
                    product = line["stock"]
                    t.run("UPDATE products SET stock_qty=stock_qty-%s,updated_at=now() WHERE id=%s AND spa_id=%s",
                          (line["quantity"],product["id"],u["spa"]))
                    t.insert("""INSERT INTO product_stock_movements(spa_id,product_id,movement_type,quantity_delta,
                                                                       reference,note,created_by)
                                VALUES(%s,%s,'sale',%s,%s,%s,%s)""",
                             (u["spa"],product["id"],-line["quantity"],invoice_no,"POS sale " + invoice_no,u["id"]))

            payment_ids = []
            for tender in b.payments:
                amount_left = tender.amount
                allocated = min(amount_left, service_remaining)
                if allocated > 0:
                    pid = t.insert("""INSERT INTO payments(spa_id,appointment_id,pos_sale_id,customer_id,amount,method,
                                                             reference,note,received_by)
                                      VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                   (u["spa"],b.appointment_id,sid,customer_id,allocated,tender.method,
                                    (tender.reference or "").strip() or None,(tender.note or "").strip() or None,u["id"]))
                    payment_ids.append(pid)
                    service_remaining = money(service_remaining - allocated)
                    amount_left = money(amount_left - allocated)
                if amount_left > 0:
                    pid = t.insert("""INSERT INTO payments(spa_id,appointment_id,pos_sale_id,customer_id,amount,method,
                                                             reference,note,received_by)
                                      VALUES(%s,NULL,%s,%s,%s,%s,%s,%s,%s)""",
                                   (u["spa"],sid,customer_id,amount_left,tender.method,
                                    (tender.reference or "").strip() or None,(tender.note or "").strip() or None,u["id"]))
                    payment_ids.append(pid)
            if service_remaining > Decimal("0.01"):
                raise HTTPException(409, "The invoice did not settle the appointment balance")
            result = {"id":sid,"invoice_number":invoice_no,"subtotal":float(subtotal),"discount":float(discount),
                      "tax_amount":float(tax),"tip_amount":float(tip),"total":float(total),
                      "payment_ids":payment_ids,"membership_ids":plan_ids,"appointment_id":b.appointment_id}
            finish_idempotency(t, idem_id, result)
        return result

    @app.post("/api/appointments/{aid}/payments", status_code=201)
    def collect_payment(aid: int, b: PaymentIn, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), u=Depends(member)):
        with db.tx() as t:
            cached, idem_id = begin_idempotency(t, u, f"POST /api/appointments/{aid}/payments", idempotency_key, b)
            if cached is not None:
                return cached
            a = t.one("SELECT * FROM appointments WHERE id=%s AND spa_id=%s FOR UPDATE", (aid, u["spa"]))
            if not a:
                raise HTTPException(404, "Appointment not found")
            if a["status"] in ("cancelled", "no_show"):
                raise HTTPException(409, "Payments cannot be collected for a cancelled or no-show appointment")
            due = payment_due(t, a, u["spa"])
            if float(b.amount) - due > 0.005:
                raise HTTPException(409, f"Payment exceeds the outstanding balance of Rs {due:.2f}")
            pid = t.insert("""INSERT INTO payments(spa_id,appointment_id,customer_id,amount,method,reference,note,received_by)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
                           (u["spa"], aid, a["customer_id"], b.amount, b.method,
                            (b.reference or "").strip() or None, (b.note or "").strip() or None, u["id"]))
            remaining = round(due - float(b.amount), 2)
            result = {"id": pid, "receipt_number": f"SP-{pid:06d}", "balance_due": remaining}
            finish_idempotency(t, idem_id, result)
        return result

    @app.get("/api/payments")
    def payments(received_on: dt.date | None = None, u=Depends(member)):
        """Payment and refund activity for the selected settlement day."""
        day = received_on or db.one("SELECT CURRENT_DATE AS d")["d"]
        return db.all("""SELECT activity.*, activity.activity_at AS received_at FROM (
                           SELECT 'payment'::text AS event_type, p.id AS id, p.id AS payment_id,
                                  p.appointment_id, p.pos_sale_id, ps.invoice_number, p.customer_id, p.amount, p.method, p.reference, p.note,
                                  p.received_at AS activity_at, c.name AS customer, c.phone,
                                  COALESCE(a.start_at, ps.created_at AT TIME ZONE current_setting('TimeZone')) AS start_at,
                                  COALESCE(r.amount,0) AS refunded_amount, p.amount-COALESCE(r.amount,0) AS net_amount
                           FROM payments p JOIN customers c ON c.id=p.customer_id
                           LEFT JOIN appointments a ON a.id=p.appointment_id AND a.spa_id=p.spa_id
                           LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.spa_id=p.spa_id
                           LEFT JOIN LATERAL (SELECT SUM(amount) AS amount FROM payment_refunds
                              WHERE payment_id=p.id AND spa_id=p.spa_id) r ON TRUE
                           WHERE p.spa_id=%s AND p.received_at::date=%s
                           UNION ALL
                           SELECT 'refund'::text AS event_type, r.id AS id, p.id AS payment_id,
                                  p.appointment_id, p.pos_sale_id, ps.invoice_number, p.customer_id, r.amount, p.method, p.reference,
                                  r.reason AS note, r.refunded_at AS activity_at, c.name AS customer, c.phone,
                                  COALESCE(a.start_at, ps.created_at AT TIME ZONE current_setting('TimeZone')) AS start_at,
                                  0::numeric AS refunded_amount, -r.amount AS net_amount
                           FROM payment_refunds r JOIN payments p ON p.id=r.payment_id AND p.spa_id=r.spa_id
                           JOIN customers c ON c.id=p.customer_id
                           LEFT JOIN appointments a ON a.id=p.appointment_id AND a.spa_id=p.spa_id
                           LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.spa_id=p.spa_id
                           WHERE r.spa_id=%s AND r.refunded_at::date=%s
                         ) activity ORDER BY activity_at DESC, event_type DESC, id DESC LIMIT 1000""",
                         (u["spa"], day, u["spa"], day))

    @app.post("/api/payments/{pid}/refunds", status_code=201)
    def refund_payment(pid: int, b: RefundIn, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), u=Depends(admin)):
        with db.tx() as t:
            cached, idem_id = begin_idempotency(t, u, f"POST /api/payments/{pid}/refunds", idempotency_key, b)
            if cached is not None:
                return cached
            p = t.one("SELECT * FROM payments WHERE id=%s AND spa_id=%s FOR UPDATE", (pid, u["spa"]))
            if not p:
                raise HTTPException(404, "Payment not found")
            # A POS invoice can create a live membership balance. A generic payment
            # refund must not silently leave that membership usable after refund.
            if p.get("pos_sale_id") and t.one("""SELECT 1 FROM pos_sale_items
                                                  WHERE sale_id=%s AND spa_id=%s AND item_type='membership'
                                                  LIMIT 1""", (p["pos_sale_id"], u["spa"])):
                raise HTTPException(409, "This invoice contains a membership. Membership cancellation and balance reversal must be completed before refunding it.")
            refunded = t.one("SELECT COALESCE(SUM(amount),0) AS total FROM payment_refunds WHERE payment_id=%s AND spa_id=%s",
                             (pid, u["spa"]))["total"]
            remaining = round(float(p["amount"])-float(refunded), 2)
            if float(b.amount) - remaining > 0.005:
                raise HTTPException(409, f"Refund exceeds the refundable balance of Rs {remaining:.2f}")
            rid = t.insert("""INSERT INTO payment_refunds(spa_id,payment_id,amount,reason,refunded_by)
                              VALUES(%s,%s,%s,%s,%s)""",
                           (u["spa"], pid, b.amount, (b.reason or "").strip() or None, u["id"]))
            result = {"id": rid, "refundable_balance": round(remaining-float(b.amount),2)}
            finish_idempotency(t, idem_id, result)
        return result

    @app.get("/api/payments/reconciliation")
    def payment_reconciliation(date_from: dt.date | None = Query(None, alias="from"),
                               date_to: dt.date | None = Query(None, alias="to"), u=Depends(admin)):
        """Compare invoice totals with gross tenders; show refunds separately in the settlement totals."""
        if date_from and date_to and date_from > date_to:
            raise HTTPException(422, "from must be on or before to")
        start, end = date_from or date_to, date_to or date_from
        base = """WITH invoice_ledger AS (
                    SELECT ps.id, ps.invoice_number, ps.created_at::date AS invoice_date, ps.total,
                           COALESCE(pay.gross,0) AS gross_collected, COALESCE(ref.refunded,0) AS refunded,
                           COALESCE(pay.gross,0)-COALESCE(ref.refunded,0) AS net_collected
                    FROM pos_sales ps
                    LEFT JOIN LATERAL (SELECT SUM(p.amount) AS gross FROM payments p
                      WHERE p.pos_sale_id=ps.id AND p.spa_id=ps.spa_id) pay ON TRUE
                    LEFT JOIN LATERAL (SELECT SUM(r.amount) AS refunded FROM payment_refunds r
                      JOIN payments p ON p.id=r.payment_id AND p.spa_id=r.spa_id
                      WHERE p.pos_sale_id=ps.id AND p.spa_id=ps.spa_id) ref ON TRUE
                    WHERE ps.spa_id=%s AND (%s::date IS NULL OR ps.created_at::date >= %s)
                      AND (%s::date IS NULL OR ps.created_at::date <= %s)
                  )"""
        args = (u["spa"], start, start, end, end)
        mismatches = db.all(base + """ SELECT id,invoice_number,invoice_date,total,gross_collected,refunded,net_collected,
                                      round((total-gross_collected)::numeric,2) AS difference
                                      FROM invoice_ledger WHERE abs(total-gross_collected)>0.01
                                      ORDER BY invoice_date DESC,id DESC LIMIT 500""", args)
        totals = db.one(base + """ SELECT COUNT(*) AS invoice_count,COALESCE(SUM(total),0) AS invoice_total,
                                  COALESCE(SUM(gross_collected),0) AS gross_collected,COALESCE(SUM(refunded),0) AS refunded,
                                  COALESCE(SUM(net_collected),0) AS net_collected,
                                  COUNT(*) FILTER (WHERE abs(total-gross_collected)>0.01) AS mismatch_count
                                  FROM invoice_ledger""", args)
        return {"from":start,"to":end,"invoice_count":int(totals["invoice_count"]),
                "invoice_total":float(totals["invoice_total"]),"gross_collected":float(totals["gross_collected"]),
                "refunded":float(totals["refunded"]),"net_collected":float(totals["net_collected"]),
                "difference":round(float(totals["invoice_total"])-float(totals["gross_collected"]),2),
                "mismatch_count":int(totals["mismatch_count"]),"mismatches":mismatches}

    @app.get("/api/payments/settlement")
    def payment_settlement(received_on: dt.date | None = None, u=Depends(member)):
        day = received_on or db.one("SELECT CURRENT_DATE AS d")["d"]
        gross_rows = db.all("""SELECT method, COUNT(*) AS count, COALESCE(SUM(amount),0) AS gross
                               FROM payments WHERE spa_id=%s AND received_at::date=%s
                               GROUP BY method ORDER BY method""", (u["spa"], day))
        refund_rows = db.all("""SELECT p.method, COALESCE(SUM(r.amount),0) AS refunds
                                FROM payment_refunds r JOIN payments p ON p.id=r.payment_id AND p.spa_id=r.spa_id
                                WHERE r.spa_id=%s AND r.refunded_at::date=%s GROUP BY p.method""", (u["spa"], day))
        by_method = {x["method"]: {"method": x["method"], "count": int(x["count"]),
                                   "gross": float(x["gross"]), "refunds": 0.0} for x in gross_rows}
        for x in refund_rows:
            by_method.setdefault(x["method"], {"method": x["method"], "count": 0, "gross": 0.0, "refunds": 0.0})["refunds"] = float(x["refunds"])
        gross = sum(x["gross"] for x in by_method.values())
        refunds = sum(x["refunds"] for x in by_method.values())
        return {"date": day, "methods": sorted(by_method.values(), key=lambda x: x["method"]),
                "gross": round(gross,2), "refunds": round(refunds,2), "net": round(gross-refunds,2)}

    @app.get("/api/payments/settlement/pdf")
    def payment_settlement_pdf(received_on: dt.date | None = None, u=Depends(member)):
        r = payment_settlement(received_on, u)
        lines = db.all("""SELECT p.id, p.received_at, p.amount, p.method, c.name AS customer,
                                  COALESCE(s.name, 'POS ' || ps.invoice_number) AS service
                          FROM payments p JOIN customers c ON c.id=p.customer_id
                          LEFT JOIN appointments a ON a.id=p.appointment_id AND a.spa_id=p.spa_id
                          LEFT JOIN services s ON s.id=a.service_id
                          LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.spa_id=p.spa_id
                          WHERE p.spa_id=%s AND p.received_at::date=%s ORDER BY p.received_at""", (u["spa"], r["date"]))
        name = payroll.file_name(u["spa_name"], "Settlement", str(r["date"])[:10])
        return Response(payroll.settlement_pdf(r, lines, u["spa_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @app.get("/api/appointments/{aid}/receipt")
    def appointment_receipt(aid: int, u=Depends(member)):
        """Receipt of a visit: its latest payment."""
        p = db.one("SELECT id FROM payments WHERE appointment_id=%s AND spa_id=%s ORDER BY received_at DESC, id DESC LIMIT 1",
                   (aid, u["spa"]))
        if not p:
            raise HTTPException(404, "No payment recorded for this visit yet")
        return payment_receipt(p["id"], u)

    @app.get("/api/payments/{pid}/receipt")
    def payment_receipt(pid: int, u=Depends(member)):
        source = db.one("SELECT pos_sale_id FROM payments WHERE id=%s AND spa_id=%s", (pid, u["spa"]))
        if not source:
            raise HTTPException(404, "Receipt not found")
        if source["pos_sale_id"]:
            return pos_invoice_response(source["pos_sale_id"], u)
        p = db.one("""SELECT p.*, c.name AS customer, c.phone, a.start_at, a.duration_min, a.price AS service_price,
                             a.tax_applied, a.tax_rate, a.tax_amount, s.name AS service,
                             t.name AS therapist, sp.name AS spa_name, sp.logo_data_url, sp.address AS spa_address,
                             sp.gstin, sp.contact_phone AS spa_contact_phone, sp.contact_email AS spa_contact_email
                      FROM payments p JOIN customers c ON c.id=p.customer_id
                      JOIN appointments a ON a.id=p.appointment_id JOIN services s ON s.id=a.service_id
                      JOIN therapists t ON t.id=a.therapist_id JOIN spas sp ON sp.id=p.spa_id
                      WHERE p.id=%s AND p.spa_id=%s""", (pid, u["spa"]))
        if not p:
            raise HTTPException(404, "Receipt not found")
        refunds = db.all("SELECT amount, reason, refunded_at FROM payment_refunds WHERE payment_id=%s AND spa_id=%s ORDER BY refunded_at",
                         (pid, u["spa"]))
        name = payroll.file_name(p["spa_name"], "Receipt", f"SP-{pid:06d}")
        return Response(payroll.receipt_pdf(p, refunds, p["spa_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @app.get("/api/customers/{cid}/plans/{pid}/receipt")
    def customer_plan_receipt(cid: int, pid: int, u=Depends(member)):
        """Receipt for a paid membership-plan purchase; scoped to the signed-in spa and customer."""
        p = db.one("""SELECT cp.*, c.name AS customer, c.phone, sp.name AS spa_name,
                             sp.logo_data_url, sp.address AS spa_address, sp.gstin, sp.contact_phone, sp.contact_email
                      FROM customer_plans cp
                      JOIN customers c ON c.id=cp.customer_id AND c.spa_id=cp.spa_id
                      JOIN spas sp ON sp.id=cp.spa_id
                      WHERE cp.id=%s AND cp.customer_id=%s AND cp.spa_id=%s""",
                   (pid, cid, u["spa"]))
        if not p:
            raise HTTPException(404, "Membership plan not found")
        if not p.get("paid_at"):
            raise HTTPException(409, "A receipt is available after the plan payment is recorded")
        name = payroll.file_name(p["spa_name"], "Plan-Receipt", f"MEM-{pid:06d}")
        return Response(payroll.plan_receipt_pdf(p, p["spa_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @app.get("/api/customers/{cid}/plans/{pid}/topups/{tid}/receipt")
    def customer_plan_topup_receipt(cid: int, pid: int, tid: int, u=Depends(member)):
        """Receipt for one paid membership top-up, not the plan's cumulative balance."""
        p = db.one("""SELECT x.id, x.amount, x.price_paid, x.payment_method, x.paid_at, x.created_at, x.note,
                             cp.name, cp.plan_type, c.name AS customer, c.phone,
                             sp.name AS spa_name, sp.logo_data_url, sp.address AS spa_address, sp.gstin,
                             sp.contact_phone, sp.contact_email
                      FROM plan_topups x
                      JOIN customer_plans cp ON cp.id=x.plan_id AND cp.spa_id=x.spa_id
                      JOIN customers c ON c.id=cp.customer_id AND c.spa_id=cp.spa_id
                      JOIN spas sp ON sp.id=x.spa_id
                      WHERE x.id=%s AND x.plan_id=%s AND cp.customer_id=%s AND x.spa_id=%s""",
                   (tid, pid, cid, u["spa"]))
        if not p:
            raise HTTPException(404, "Membership top-up not found")
        if not p.get("paid_at"):
            raise HTTPException(409, "A receipt is available after the top-up payment is recorded")
        p["receipt_kind"] = "topup"
        p["receipt_title"] = "MEMBERSHIP TOP-UP<br/>RECEIPT"
        p["receipt_number"] = f"TOP-{tid:06d}"
        p["balance"] = p["amount"]
        name = payroll.file_name(p["spa_name"], "Top-up-Receipt", f"TOP-{tid:06d}")
        return Response(payroll.plan_receipt_pdf(p, p["spa_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @app.post("/api/customers/{cid}/plans", status_code=201)
    def add_customer_plan(cid: int, b: CustomerPlanIn, u=Depends(admin)):
        raise HTTPException(403, "Custom plans are switched off. Assign a membership plan from the list.")
        with db.tx() as t:
            if not t.one("SELECT 1 FROM customers WHERE id=%s AND spa_id=%s FOR UPDATE", (cid, u["spa"])):
                raise HTTPException(404, "Customer not found")
            pid = t.insert(
                """INSERT INTO customer_plans(customer_id,spa_id,name,plan_type,purchased_amount,balance,expires_on,notes,
                                               price_paid,paid_at,payment_method)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s)""",
                (cid, u["spa"], b.name.strip(), b.plan_type, b.amount, b.amount, b.expires_on, b.notes,
                 paid_for(b.plan_type, b.amount, b.price_paid), b.paid, need_method(b.paid, b.payment_method)))
        return {"id": pid, "balance": b.amount, "plan_type": b.plan_type}

    @app.delete("/api/customers/{cid}/plans/{pid}")
    def remove_customer_plan(cid: int, pid: int, u=Depends(admin)):
        """Removes a membership: unused ones are deleted, used ones are emptied and ended so history stays.
        Recorded in the audit log like every change."""
        with db.tx() as t:
            p = t.one("SELECT id FROM customer_plans WHERE id=%s AND customer_id=%s AND spa_id=%s FOR UPDATE", (pid, cid, u["spa"]))
            if not p:
                raise HTTPException(404, "Membership not found")
            if t.one("SELECT 1 FROM plan_redemptions WHERE plan_id=%s LIMIT 1", (pid,)):
                t.run("""UPDATE customer_plans SET balance=0, expires_on=LEAST(COALESCE(expires_on, CURRENT_DATE), CURRENT_DATE - 1),
                                notes=concat_ws(' ', notes, '[removed by ' || %s || ' on ' || CURRENT_DATE || ']') WHERE id=%s""",
                      (u.get("username") or str(u["id"]), pid))
                return {"removed": "ended"}
            t.run("DELETE FROM customer_plans WHERE id=%s", (pid,))
            return {"removed": "deleted"}

    @app.put("/api/customers/{cid}/plans/{pid}")
    def edit_customer_plan(cid: int, pid: int, b: CustomerPlanUpdate, u=Depends(admin)):
        """Rename a plan, change or clear its expiry, edit notes. Amounts change only through a top-up."""
        if b.purchased_on and b.purchased_on > dt.date.today():
            raise HTTPException(422, "The purchase date cannot be in the future")
        if not db.run("""UPDATE customer_plans SET name=%s, expires_on=%s, notes=%s, balance=COALESCE(%s, balance),
                                purchased_amount=GREATEST(purchased_amount, COALESCE(%s, 0)),
                                created_at=COALESCE(%s::date::timestamptz, created_at)
                         WHERE id=%s AND customer_id=%s AND spa_id=%s""",
                      (b.name.strip(), b.expires_on, (b.notes or "").strip() or None, b.balance, b.balance,
                       b.purchased_on, pid, cid, u["spa"])):
            raise HTTPException(404, "Plan not found")
        return {"id": pid}

    @app.post("/api/customers/{cid}/plans/assign", status_code=201)
    def assign_customer_plan(cid: int, b: AssignPlanIn, u=Depends(member)):
        """Staff and admins: give a customer a plan from the spa's packages."""
        with db.tx() as t:
            if not t.one("SELECT 1 FROM customers WHERE id=%s AND spa_id=%s FOR UPDATE", (cid, u["spa"])):
                raise HTTPException(404, "Customer not found")
            pid = assign_package(t, cid, u["spa"], b)
        return {"id": pid}

    @app.get("/api/plan-packages")
    def plan_packages(u=Depends(member)):
        return db.all("SELECT * FROM plan_packages WHERE spa_id=%s ORDER BY NOT is_active, plan_type, price", (u["spa"],))

    @app.post("/api/plan-packages", status_code=201)
    def add_plan_package(b: PlanPackageIn, u=Depends(admin)):
        try:
            return {"id": db.insert("""INSERT INTO plan_packages(spa_id,name,plan_type,amount,price,validity_days,is_active)
                                       VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                                    (u["spa"], b.name.strip(), b.plan_type, b.amount, b.price, b.validity_days, b.is_active))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A package with this name already exists")

    @app.put("/api/plan-packages/{kid}")
    def edit_plan_package(kid: int, b: PlanPackageIn, u=Depends(admin)):
        """Changes apply to future assignments only; plans already sold keep their terms."""
        try:
            n = db.run("""UPDATE plan_packages SET name=%s,plan_type=%s,amount=%s,price=%s,validity_days=%s,is_active=%s
                          WHERE id=%s AND spa_id=%s""",
                       (b.name.strip(), b.plan_type, b.amount, b.price, b.validity_days, b.is_active, kid, u["spa"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A package with this name already exists")
        if not n:
            raise HTTPException(404, "Plan package not found")
        return {"id": kid}

    @app.put("/api/customers/{cid}/plans/{pid}/paid")
    def set_plan_paid(cid: int, pid: int, b: PaidIn, u=Depends(member)):
        """Mark a plan's cost received (revenue counts it today) or back to pending."""
        if not db.run("""UPDATE customer_plans SET paid_at = CASE WHEN %s THEN COALESCE(paid_at, now()) END,
                                                  payment_method = %s
                         WHERE id=%s AND customer_id=%s AND spa_id=%s""",
                      (b.paid, need_method(b.paid, b.payment_method), pid, cid, u["spa"])):
            raise HTTPException(404, "Plan not found")
        return {"id": pid, "paid": b.paid}

    @app.put("/api/plan-topups/{tid}/paid")
    def set_topup_paid(tid: int, b: PaidIn, u=Depends(member)):
        if not db.run("""UPDATE plan_topups SET paid_at = CASE WHEN %s THEN COALESCE(paid_at, now()) END, payment_method=%s
                         WHERE id=%s AND spa_id=%s""", (b.paid, need_method(b.paid, b.payment_method), tid, u["spa"])):
            raise HTTPException(404, "Top-up not found")
        return {"id": tid, "paid": b.paid}

    @app.post("/api/customers/{cid}/plans/{pid}/topup", status_code=201)
    def top_up_plan(cid: int, pid: int, b: PlanTopUp, u=Depends(admin)):
        """Add hours or rupees to a plan: both the purchased amount and the balance grow."""
        with db.tx() as t:
            p = t.one("SELECT * FROM customer_plans WHERE id=%s AND customer_id=%s AND spa_id=%s FOR UPDATE",
                      (pid, cid, u["spa"]))
            if not p:
                raise HTTPException(404, "Plan not found")
            t.run("UPDATE customer_plans SET purchased_amount=purchased_amount+%s, balance=balance+%s WHERE id=%s",
                  (b.amount, b.amount, pid))
            topup_id = t.insert("""INSERT INTO plan_topups(plan_id,spa_id,amount,note,created_by,price_paid,paid_at,payment_method)
                                  VALUES(%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s)""",
                               (pid, u["spa"], b.amount, (b.note or "").strip() or None, u["id"],
                                paid_for(p["plan_type"], b.amount, b.price_paid), b.paid, need_method(b.paid, b.payment_method)))
        return {"id": pid, "topup_id": topup_id, "balance": round(float(p["balance"]) + b.amount, 2),
                "purchased_amount": round(float(p["purchased_amount"]) + b.amount, 2)}

    # ---- onboarding: customer (+ optional first booking) in ONE transaction ----
    @app.post("/api/onboarding", status_code=201)
    def onboard(b: OnboardIn, u=Depends(member)):
        if b.plan and u["role"] not in ("admin", "superadmin"):
            raise HTTPException(403, "Only admins can add prepaid plans during onboarding")
        with db.tx() as t:  # customer, first appointment and optional plan either all commit or all roll back
            cid = insert_customer(t, b, u["spa"])
            aid = None
            if b.first_appointment:
                aid = insert_appointment(t, b.first_appointment.model_copy(update={"customer_id": cid}), u["spa"])
            pid = None
            if b.package:
                pid = assign_package(t, cid, u["spa"], b.package)
            elif b.plan:
                raise HTTPException(403, "Custom plans are switched off. Assign a membership plan from the list.")
                pid = t.insert("""INSERT INTO customer_plans(customer_id,spa_id,name,plan_type,purchased_amount,balance,expires_on,notes,price_paid,paid_at,payment_method)
                                  VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s)""",
                               (cid, u["spa"], b.plan.name.strip(), b.plan.plan_type, b.plan.amount, b.plan.amount,
                                b.plan.expires_on, b.plan.notes, paid_for(b.plan.plan_type,b.plan.amount,b.plan.price_paid),
                                b.plan.paid, need_method(b.plan.paid, b.plan.payment_method)))
        return {"customer_id": cid, "appointment_id": aid, "plan_id": pid}

    # ---- reports & payroll (admin) --------------------------------------
    def check_month(month: str):
        if not MONTH.match(month):
            raise HTTPException(422, "month must be YYYY-MM")

    def period(month: str | None, date_from: dt.date | None, date_to: dt.date | None):
        """[lo, hi) for a report: a from/to date range (both days included) wins over the month."""
        if date_from or date_to:
            if not (date_from and date_to):
                raise HTTPException(422, "give both from and to")
            if date_to < date_from:
                raise HTTPException(422, "to must not be before from")
            if (date_to - date_from).days > 366:
                raise HTTPException(422, "at most one year at a time")
            return date_from, date_to + dt.timedelta(days=1)
        if not month:
            raise HTTPException(422, "give month (YYYY-MM) or from and to")
        check_month(month)
        return payroll.month_bounds(month)

    @app.get("/api/reports/shifts")
    def shift_report(month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                     date_to: dt.date | None = Query(None, alias="to"),
                     therapist_id: int | None = Query(None), u=Depends(admin)):
        """Weekly roster plus appointment and completed-work statistics for the chosen period."""
        lo, hi = period(month, date_from, date_to)
        therapist_filter = " AND t.id=%s" if therapist_id is not None else ""
        args: list = [lo, hi, u["spa"]]
        if therapist_id is not None:
            args.append(therapist_id)
        rows = db.all(
            f"""SELECT sh.id AS shift_id, sh.name AS shift_name, sh.start_time, sh.end_time,
                       sh.is_active AS shift_is_active, a.day_of_week,
                       CASE a.day_of_week WHEN 0 THEN 'Monday' WHEN 1 THEN 'Tuesday'
                            WHEN 2 THEN 'Wednesday' WHEN 3 THEN 'Thursday'
                            WHEN 4 THEN 'Friday' WHEN 5 THEN 'Saturday' ELSE 'Sunday' END AS day_name,
                       t.id AS therapist_id, t.name AS therapist,
                       COUNT(ap.id) FILTER (WHERE ap.status IN ('booked','completed')) AS appointment_count,
                       COUNT(ap.id) FILTER (WHERE ap.status='completed') AS completed_count,
                       COALESCE(SUM(ap.duration_min) FILTER (WHERE ap.status='completed'),0) AS completed_minutes,
                       COALESCE(SUM(ap.price) FILTER (WHERE ap.status='completed'),0) AS completed_revenue
                FROM therapist_shift_assignments a
                JOIN shifts sh ON sh.id=a.shift_id AND sh.spa_id=a.spa_id
                JOIN therapists t ON t.id=a.therapist_id AND t.spa_id=a.spa_id
                LEFT JOIN appointments ap ON ap.therapist_id=t.id AND ap.spa_id=a.spa_id
                     AND ap.start_at >= %s AND ap.start_at < %s
                     AND ((EXTRACT(DOW FROM ap.start_at)::int + 6) %% 7)=a.day_of_week
                     AND ap.start_at::time >= sh.start_time AND (ap.start_at + make_interval(mins => ap.duration_min))::time <= sh.end_time
                WHERE a.spa_id=%s{therapist_filter}
                GROUP BY sh.id, sh.name, sh.start_time, sh.end_time, sh.is_active,
                         a.day_of_week, t.id, t.name
                ORDER BY sh.start_time, sh.name, a.day_of_week, t.name""",
            tuple(args))
        templates = db.all(
            "SELECT id, name, start_time, end_time, is_active FROM shifts WHERE spa_id=%s ORDER BY start_time,name",
            (u["spa"],))
        return {
            "month": month, "from": lo.isoformat(), "to": (hi - dt.timedelta(days=1)).isoformat(),
            "shifts": templates, "assignments": rows,
            "summary": {
                "shift_templates": len(templates),
                "assigned_therapists": len({x["therapist_id"] for x in rows}),
                "shift_assignments": len(rows),
                "appointments": sum(int(x["appointment_count"] or 0) for x in rows),
                "completed": sum(int(x["completed_count"] or 0) for x in rows),
                "completed_minutes": sum(int(x["completed_minutes"] or 0) for x in rows),
                "completed_revenue": round(sum(float(x["completed_revenue"] or 0) for x in rows), 2),
            },
        }

    @app.get("/api/reports/summary")
    def summary(month: str | None = Query(None), therapist_id: int | None = Query(None),
                date_from: dt.date | None = Query(None, alias="from"), date_to: dt.date | None = Query(None, alias="to"),
                customer_id: int | None = Query(None), service_id: int | None = Query(None),
                method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other", "plan", "unpaid"]] = Query(None),
                u=Depends(admin)):
        """The month's figures. `method` narrows everything to money through one source (or plan / unpaid services). Revenue counts COMPLETED appointments only, at the price agreed at booking.
        `lines` is every completed service (who, what, for whom, how much); `by_therapist` gives each
        therapist's count and amount with a per-service breakdown. `therapist_id` narrows everything but
        new_customers to one therapist."""
        lo, hi = period(month, date_from, date_to)
        who, extra = " AND a.spa_id = %s", [u["spa"]]
        for col, val in (("therapist_id", therapist_id), ("customer_id", customer_id), ("service_id", service_id)):
            if val is not None:
                who += f" AND a.{col} = %s"
                extra.append(val)
        args = (lo, hi, *extra)
        by_status = db.all(f"""SELECT a.status, COUNT(*) AS count, COALESCE(SUM(a.price),0) AS amount
                               FROM appointments a WHERE a.start_at >= %s AND a.start_at < %s{who}
                               GROUP BY a.status ORDER BY a.status""", args)
        lines = db.all(f"""SELECT a.id, a.start_at, a.duration_min, a.price, c.name AS customer, s.name AS service,
                                  t.id AS therapist_id, t.name AS therapist,
                                  COALESCE((SELECT string_agg(DISTINCT p.method, ',') FROM payments p WHERE p.appointment_id=a.id),
                                           CASE WHEN EXISTS (SELECT 1 FROM plan_redemptions r WHERE r.appointment_id=a.id
                                                             AND r.reversed_at IS NULL) THEN 'plan' END, 'unpaid') AS paid_via
                           FROM appointments a JOIN customers c ON c.id=a.customer_id
                           JOIN services s ON s.id=a.service_id JOIN therapists t ON t.id=a.therapist_id
                           WHERE a.status='completed' AND a.start_at >= %s AND a.start_at < %s{who}
                           ORDER BY a.start_at, a.id""", args)
        if method:
            lines = [x for x in lines if method in (x["paid_via"] or "").split(",")]
        by_service: dict[str, dict] = {}
        by_therapist: dict[int, dict] = {}
        for r in lines:
            price = payroll.money(r["price"])
            sv = by_service.setdefault(r["service"], {"service": r["service"], "count": 0, "minutes": 0, "revenue": 0})
            sv["count"] += 1
            sv["minutes"] += r["duration_min"]
            sv["revenue"] = payroll.money(sv["revenue"]) + price
            th = by_therapist.setdefault(r["therapist_id"], {"therapist_id": r["therapist_id"],
                                                              "therapist": r["therapist"], "count": 0,
                                                              "minutes": 0, "revenue": 0, "services": {}})
            th["count"] += 1
            th["minutes"] += r["duration_min"]
            th["revenue"] = payroll.money(th["revenue"]) + price
            ts = th["services"].setdefault(r["service"], {"service": r["service"], "count": 0, "minutes": 0, "revenue": 0})
            ts["count"] += 1
            ts["minutes"] += r["duration_min"]
            ts["revenue"] = payroll.money(ts["revenue"]) + price

        def out(d: dict) -> dict:
            return {**d, "revenue": float(d["revenue"])}

        therapists = []
        for th in sorted(by_therapist.values(), key=lambda x: (-x["revenue"], x["therapist"].lower())):
            services = sorted((out(v) for v in th["services"].values()), key=lambda x: -x["revenue"])
            therapists.append({**out(th), "services": services})
        # created_at is a timestamptz and the session zone is the spa's, so these are local calendar months
        new_c = db.one("SELECT COUNT(*) AS n FROM customers WHERE spa_id=%s AND created_at >= %s AND created_at < %s",
                       (u["spa"], lo, hi))["n"]
        rev = sum((payroll.money(r["price"]) for r in lines), payroll.money(0))
        # Money side: plan sales are cash in on the sale date; services later paid from a plan are not cash again.
        cust = " AND p.customer_id=%s" if customer_id is not None else ""
        cargs = (customer_id,) if customer_id is not None else ()
        plan_rows = [] if (therapist_id is not None or service_id is not None) else db.all(
            f"""SELECT 'plan' AS kind, p.paid_at AS at, c.name AS customer, p.name AS plan, p.plan_type,
                       p.purchased_amount - COALESCE((SELECT SUM(x.amount) FROM plan_topups x WHERE x.plan_id=p.id),0)
                         AS amount, COALESCE(p.price_paid,0) AS price_paid, p.payment_method
                FROM customer_plans p JOIN customers c ON c.id=p.customer_id
                WHERE p.spa_id=%s AND p.paid_at >= %s AND p.paid_at < %s{cust}
                UNION ALL
                SELECT 'topup', x.paid_at, c.name, p.name, p.plan_type, x.amount, COALESCE(x.price_paid,0), x.payment_method
                FROM plan_topups x JOIN customer_plans p ON p.id=x.plan_id JOIN customers c ON c.id=p.customer_id
                WHERE x.spa_id=%s AND x.paid_at >= %s AND x.paid_at < %s{cust}
                ORDER BY 2""", (u["spa"], lo, hi, *cargs, u["spa"], lo, hi, *cargs))
        pending = db.one(f"""SELECT COALESCE(SUM(v),0) AS v, COUNT(*) AS n FROM (
                               SELECT COALESCE(p.price_paid,0) AS v FROM customer_plans p
                                WHERE p.spa_id=%s AND p.paid_at IS NULL{cust}
                               UNION ALL
                               SELECT COALESCE(x.price_paid,0) FROM plan_topups x JOIN customer_plans p ON p.id=x.plan_id
                                WHERE x.spa_id=%s AND x.paid_at IS NULL{cust}) q""",
                         (u["spa"], *cargs, u["spa"], *cargs))
        plan_sales = sum((payroll.money(x["price_paid"]) for x in plan_rows), payroll.money(0))
        # money in and out by payment method: appointment payments (net of refunds), plan sales, expenses
        methods: dict[str, dict] = {}

        def bump(m, key, v):
            row = methods.setdefault(m or "other", {"method": m or "other", "services": 0.0, "plans": 0.0, "expenses": 0.0})
            row[key] += float(v or 0)
        if therapist_id is None and service_id is None:
            for r in db.all(f"""SELECT p.method, SUM(p.amount - COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                                                   WHERE rf.payment_id=p.id),0)) AS v
                                FROM payments p WHERE p.spa_id=%s AND p.appointment_id IS NOT NULL
                                  AND p.received_at >= %s AND p.received_at < %s
                                {"AND p.customer_id=%s" if customer_id is not None else ""} GROUP BY 1""",
                            (u["spa"], lo, hi, *cargs)):
                bump(r["method"], "services", r["v"])
            for x in plan_rows:
                bump(x["payment_method"], "plans", x["price_paid"])
        by_plan = db.one(f"""SELECT COALESCE(SUM(a.price),0) AS v FROM appointments a
                              WHERE a.status='completed' AND a.start_at >= %s AND a.start_at < %s{who}
                                AND EXISTS (SELECT 1 FROM plan_redemptions r
                                            WHERE r.appointment_id=a.id AND r.reversed_at IS NULL)""", args)["v"]
        paid_by_plan = payroll.money(by_plan)
        pos_totals = {"retail_sales": payroll.money(0), "retail_cost": payroll.money(0), "pos_tax": payroll.money(0), "tips": payroll.money(0)}
        if therapist_id is None and service_id is None:
            pos_filter = " AND ps.customer_id=%s" if customer_id is not None else ""
            pos_args = (u["spa"], lo, hi, *cargs)
            pos_method_filter = ""
            pos_method_args = ()
            if method:
                if method in ("cash", "upi", "card", "bank_transfer", "other"):
                    pos_method_filter = """ AND EXISTS (
                        SELECT 1 FROM payments pp WHERE pp.pos_sale_id=ps.id AND pp.spa_id=ps.spa_id
                          AND pp.method=%s)"""
                    pos_method_args = (method,)
                else:
                    pos_method_filter = " AND FALSE"
            pos_totals = db.one(f"""SELECT
                    COALESCE((SELECT SUM(i.line_total-i.tax_amount) FROM pos_sales ps
                              JOIN pos_sale_items i ON i.sale_id=ps.id AND i.spa_id=ps.spa_id
                              WHERE ps.spa_id=%s AND ps.created_at >= %s AND ps.created_at < %s{pos_filter}{pos_method_filter}
                                AND i.item_type='product'),0) AS retail_sales,
                    COALESCE((SELECT SUM(i.cost_price*i.quantity) FROM pos_sales ps
                              JOIN pos_sale_items i ON i.sale_id=ps.id AND i.spa_id=ps.spa_id
                              WHERE ps.spa_id=%s AND ps.created_at >= %s AND ps.created_at < %s{pos_filter}{pos_method_filter}
                                AND i.item_type='product'),0) AS retail_cost,
                    COALESCE((SELECT SUM(ps.tax_amount) FROM pos_sales ps
                              WHERE ps.spa_id=%s AND ps.created_at >= %s AND ps.created_at < %s{pos_filter}{pos_method_filter}),0) AS pos_tax,
                    COALESCE((SELECT SUM(ps.tip_amount) FROM pos_sales ps
                              WHERE ps.spa_id=%s AND ps.created_at >= %s AND ps.created_at < %s{pos_filter}{pos_method_filter}),0) AS tips""",
                (pos_args + pos_method_args) * 4)
            pos_totals = {k: payroll.money(v or 0) for k, v in pos_totals.items()}
            product_lines = db.all(f"""SELECT i.description AS product,
                        COALESCE(SUM(i.quantity),0) AS quantity,
                        COALESCE(SUM(i.line_total-i.tax_amount),0) AS revenue,
                        COALESCE(SUM(i.cost_price*i.quantity),0) AS cost
                    FROM pos_sales ps
                    JOIN pos_sale_items i ON i.sale_id=ps.id AND i.spa_id=ps.spa_id
                    WHERE ps.spa_id=%s AND ps.created_at >= %s AND ps.created_at < %s{pos_filter}{pos_method_filter}
                      AND i.item_type='product'
                    GROUP BY i.description ORDER BY revenue DESC, i.description""",
                (pos_args + pos_method_args))
            product_lines = [{**x, "quantity": float(x["quantity"] or 0),
                              "revenue": float(payroll.money(x["revenue"] or 0)),
                              "cost": float(payroll.money(x["cost"] or 0)),
                              "gross_margin": float(payroll.money(x["revenue"] or 0) - payroll.money(x["cost"] or 0))}
                           for x in product_lines]
        else:
            product_lines = []
        # profit only makes sense for a whole month of the whole spa: payroll is monthly
        exp_rows = [] if (therapist_id is not None or customer_id is not None or service_id is not None) \
            else expenses_in(db, u["spa"], lo, hi)
        exp_total = sum((payroll.money(x["amount"]) for x in exp_rows), payroll.money(0))
        for x in exp_rows:
            bump(x.get("payment_method") or ("other" if x["kind"] == "regular" else None), "expenses", x["amount"])
        by_method = sorted(({**m, "net": round(m["services"] + m["plans"] - m["expenses"], 2)} for m in methods.values()),
                           key=lambda m: -(m["services"] + m["plans"]))
        pay = None
        if month and not (date_from or date_to) and therapist_id is None and customer_id is None and service_id is None:
            # Include inactive therapists who actually worked or had payroll entries in this period.
            # Otherwise deactivating a therapist after their last shift silently removes earned pay
            # from the month's payroll and profit calculation.
            payroll_staff = db.all("""SELECT t.* FROM therapists t
                                      WHERE t.spa_id=%s AND (
                                        t.is_active
                                        OR EXISTS (SELECT 1 FROM appointments a WHERE a.spa_id=t.spa_id
                                                   AND a.therapist_id=t.id AND a.status='completed'
                                                   AND a.start_at >= %s AND a.start_at < %s)
                                        OR EXISTS (SELECT 1 FROM therapist_bonuses b WHERE b.spa_id=t.spa_id
                                                   AND b.therapist_id=t.id AND b.on_date >= %s AND b.on_date < %s)
                                        OR EXISTS (SELECT 1 FROM therapist_deductions d WHERE d.spa_id=t.spa_id
                                                   AND d.therapist_id=t.id AND d.on_date >= %s AND d.on_date < %s)
                                      )""", (u["spa"], lo, hi, lo, hi, lo, hi))
            pay = sum((payroll.money(payroll.compute_payslip(db, t, month)["net_pay"])
                       for t in payroll_staff), payroll.money(0))
        if method:
            by_method = [m for m in by_method if m["method"] == method]
            plan_rows = [x for x in plan_rows if (x.get("payment_method") or "other") == method]
            exp_rows = [x for x in exp_rows if (x.get("payment_method") or "other") == method]
            plan_sales = sum((payroll.money(x["price_paid"]) for x in plan_rows), payroll.money(0))
            exp_total = sum((payroll.money(x["amount"]) for x in exp_rows), payroll.money(0))
            pay = None
        rev = sum((payroll.money(r["price"]) for r in lines), payroll.money(0))
        return {"month": month, "from": lo.isoformat(), "to": (hi - dt.timedelta(days=1)).isoformat(), "method": method,
                "therapist_id": therapist_id, "customer_id": customer_id, "service_id": service_id, "revenue": float(rev),
                "plan_sales": float(plan_sales), "plan_dues": float(pending["v"]), "plan_dues_count": int(pending["n"]),
                "paid_by_plan": float(paid_by_plan),
                "retail_sales": float(pos_totals["retail_sales"]), "retail_cost": float(pos_totals["retail_cost"]),
                "retail_gross_margin": float(pos_totals["retail_sales"] - pos_totals["retail_cost"]),
                "product_lines": product_lines,
                "pos_tax": float(pos_totals["pos_tax"]), "tips": float(pos_totals["tips"]),
                "collected": float(rev) - float(paid_by_plan) + float(plan_sales) + float(pos_totals["retail_sales"]) + float(pos_totals["pos_tax"]) + float(pos_totals["tips"]), "plan_lines": plan_rows,
                "payroll": None if pay is None else float(pay),
                "expenses": float(exp_total), "expense_lines": exp_rows, "by_method": by_method,
                "profit": None if pay is None else (float(rev) - float(paid_by_plan) + float(plan_sales) + float(pos_totals["retail_sales"]) + float(pos_totals["tips"]) - float(pos_totals["retail_cost"]) - float(pay) - float(exp_total)),
                "services_count": len(lines), "minutes": sum(r["duration_min"] for r in lines), "new_customers": new_c, "by_status": by_status,
                "by_service": sorted((out(v) for v in by_service.values()), key=lambda x: -x["revenue"]),
                "by_therapist": therapists, "lines": lines}

    @app.get("/api/reports/yearly")
    def yearly_financial_report(year: int = Query(..., ge=2000, le=2100),
                                basis: Literal["financial", "calendar"] = Query("financial"),
                                therapist_id: int | None = Query(None), customer_id: int | None = Query(None),
                                service_id: int | None = Query(None),
                                method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other", "plan", "unpaid"]] = Query(None),
                                u=Depends(admin)):
        """Full-year financial statement, built from complete monthly closings so monthly payroll is included."""
        start = dt.date(year - 1, 4, 1) if basis == "financial" else dt.date(year, 1, 1)
        end = dt.date(year, 4, 1) if basis == "financial" else dt.date(year + 1, 1, 1)
        months = []
        reports = []
        cursor = start
        while cursor < end:
            m = cursor.strftime("%Y-%m")
            r = summary(m, therapist_id, None, None, customer_id, service_id, method, u)
            reports.append(r)
            months.append({
                "month": m, "revenue": r["revenue"], "plan_sales": r["plan_sales"],
                "retail_sales": r["retail_sales"], "retail_cost": r["retail_cost"],
                "collected": r["collected"], "payroll": r["payroll"] or 0,
                "expenses": r["expenses"], "profit": r["profit"] or 0,
                "pos_tax": r.get("pos_tax", 0), "tips": r.get("tips", 0),
                "services_count": r["services_count"], "new_customers": r["new_customers"],
            })
            cursor = dt.date(cursor.year + (cursor.month == 12), 1 if cursor.month == 12 else cursor.month + 1, 1)
        money_fields = ("revenue", "plan_sales", "retail_sales", "retail_cost", "collected", "payroll", "expenses", "profit")
        totals = {key: round(sum(float(row[key] or 0) for row in months), 2) for key in money_fields}
        totals["services_count"] = sum(row["services_count"] for row in months)
        totals["new_customers"] = sum(row["new_customers"] for row in months)
        totals["retail_gross_margin"] = round(totals["retail_sales"] - totals["retail_cost"], 2)
        totals["minutes"] = sum(int(r.get("minutes") or 0) for r in reports)
        for key in ("paid_by_plan", "pos_tax", "tips"):
            totals[key] = round(sum(float(r.get(key) or 0) for r in reports), 2)
        # Outstanding dues are a point-in-time balance, not a monthly flow; count them once.
        totals["plan_dues"] = float(reports[-1].get("plan_dues") or 0) if reports else 0
        totals["plan_dues_count"] = int(reports[-1].get("plan_dues_count") or 0) if reports else 0
        for key in ("lines", "plan_lines", "expense_lines"):
            totals[key] = [item for r in reports for item in r.get(key, [])]
        by_service = {}
        by_therapist = {}
        by_method = {}
        by_status = {}
        product_lines = {}
        for r in reports:
            for item in r.get("by_service", []):
                row = by_service.setdefault(item["service"], {**item, "count": 0, "minutes": 0, "revenue": 0})
                for key in ("count", "minutes", "revenue"): row[key] += item.get(key, 0)
            for item in r.get("by_therapist", []):
                row = by_therapist.setdefault(item["therapist_id"], {**item, "count": 0, "minutes": 0, "revenue": 0, "services": {}})
                for key in ("count", "minutes", "revenue"): row[key] += item.get(key, 0)
                for service in item.get("services", []):
                    sr = row["services"].setdefault(service["service"], {**service, "count": 0, "minutes": 0, "revenue": 0})
                    for key in ("count", "minutes", "revenue"): sr[key] += service.get(key, 0)
            for item in r.get("by_method", []):
                row = by_method.setdefault(item["method"], {"method": item["method"], "services": 0, "plans": 0, "expenses": 0, "net": 0})
                for key in ("services", "plans", "expenses", "net"): row[key] += item.get(key, 0)
            for item in r.get("by_status", []):
                row = by_status.setdefault(item["status"], {"status": item["status"], "count": 0, "amount": 0})
                row["count"] += item.get("count", 0); row["amount"] += float(item.get("amount") or 0)
            for item in r.get("product_lines", []):
                row = product_lines.setdefault(item["product"], {**item, "quantity": 0, "revenue": 0, "cost": 0, "gross_margin": 0})
                for key in ("quantity", "revenue", "cost", "gross_margin"): row[key] += item.get(key, 0)
        totals["by_service"] = sorted(by_service.values(), key=lambda x: -x["revenue"])
        totals["by_therapist"] = sorted((dict(v, services=list(v["services"].values())) for v in by_therapist.values()), key=lambda x: -x["revenue"])
        totals["by_method"] = sorted(by_method.values(), key=lambda x: -(x["services"] + x["plans"]))
        totals["by_status"] = list(by_status.values())
        totals["product_lines"] = list(product_lines.values())
        return {"year": year, "basis": basis, "from": start.isoformat(),
                "to": (end - dt.timedelta(days=1)).isoformat(), **totals, "monthly": months}

    def report_for(month, therapist_id, date_from, date_to, customer_id, service_id, user, method=None):
        if method not in (None, "", "cash", "upi", "card", "bank_transfer", "other", "plan", "unpaid"):
            raise HTTPException(422, "Unknown payment source")
        r = summary(month, therapist_id, date_from, date_to, customer_id, service_id, method or None, user)
        parts = [method] if method else []
        for key, table, val in (("therapist", "therapists", therapist_id), ("customer", "customers", customer_id),
                                ("service", "services", service_id)):
            if val is not None:
                row = db.one(f"SELECT name FROM {table} WHERE id=%s AND spa_id=%s", (val, user["spa"]))
                if not row:
                    raise HTTPException(404, f"{key.title()} not found")
                r[key] = row["name"]
                parts.append(re.sub(r"[^A-Za-z0-9_-]", "_", row["name"]))
        period = month or f"{r['from']}_to_{r['to']}"
        return r, payroll.file_name(user["spa_name"], "Revenue-Report", period, *parts)

    @app.get("/api/reports/summary/pdf")
    def summary_pdf(month: str | None = Query(None), therapist_id: int | None = Query(None),
                    method: Optional[str] = Query(None),
                    date_from: dt.date | None = Query(None, alias="from"),
                    date_to: dt.date | None = Query(None, alias="to"),
                    customer_id: int | None = Query(None), service_id: int | None = Query(None), user=Depends(admin)):
        """The same report as /api/reports/summary (same filters), as a PDF to download or print."""
        r, name = report_for(month, therapist_id, date_from, date_to, customer_id, service_id, user, method)
        return Response(payroll.report_pdf(r, user["spa_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @app.get("/api/reports/summary/xlsx")
    def summary_xlsx(month: str | None = Query(None), therapist_id: int | None = Query(None),
                    method: Optional[str] = Query(None),
                     date_from: dt.date | None = Query(None, alias="from"),
                     date_to: dt.date | None = Query(None, alias="to"),
                     customer_id: int | None = Query(None), service_id: int | None = Query(None), user=Depends(admin)):
        """The same report as an Excel workbook (Summary, Services done, By therapist, Plan sales)."""
        r, name = report_for(month, therapist_id, date_from, date_to, customer_id, service_id, user, method)
        return Response(payroll.report_xlsx(r, user["spa_name"]),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    @app.get("/api/reports/summary/csv")
    def summary_csv(month: str | None = Query(None), therapist_id: int | None = Query(None),
                    method: Optional[str] = Query(None),
                    date_from: dt.date | None = Query(None, alias="from"),
                    date_to: dt.date | None = Query(None, alias="to"),
                    customer_id: int | None = Query(None), service_id: int | None = Query(None), user=Depends(admin)):
        """Every completed service in the report (same filters), one row each, for Excel. UTF-8 with BOM
        so Excel shows names correctly."""
        r, name = report_for(month, therapist_id, date_from, date_to, customer_id, service_id, user, method)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Date", "Time", "Customer", "Service", "Therapist", "Minutes", "Price"])
        for x in r["lines"]:
            when = str(x["start_at"]).replace(" ", "T")
            w.writerow([when[:10], when[11:16], x["customer"], x["service"], x["therapist"], x["duration_min"],
                        f"{float(x['price']):.2f}"])
        w.writerow(["Total", "", "", "", "", r["minutes"], f"{r['revenue']:.2f}"])
        if r["plan_lines"]:
            w.writerow([])
            w.writerow(["Date", "Time", "Customer", "Plan", "Kind", "Amount", "Paid"])
            for x in r["plan_lines"]:
                at = str(x["at"]).replace(" ", "T")
                w.writerow([at[:10], at[11:16], x["customer"], x["plan"], "Top-up" if x["kind"] == "topup" else "New",
                            f"{float(x['amount']):g} {'hrs' if x['plan_type'] == 'hours' else 'Rs'}",
                            f"{float(x['price_paid']):.2f}"])
            w.writerow(["Plan sales", "", "", "", "", "", f"{r['plan_sales']:.2f}"])
        w.writerow(["Money collected", "", "", "", "", "", f"{r['collected']:.2f}"])
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})

    @app.get("/api/reports/plans")
    def plan_report(month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                    date_to: dt.date | None = Query(None, alias="to"), customer_id: int | None = Query(None),
                    u=Depends(admin)):
        """Prepaid plan sales, current available balances, and deduction/reversal activity for a period."""
        lo, hi = period(month, date_from, date_to)
        customer_filter = " AND p.customer_id=%s" if customer_id is not None else ""
        customer_args = (customer_id,) if customer_id is not None else ()

        plans = db.all(
            f"""SELECT p.id, p.customer_id, c.name AS customer, c.phone, p.name, p.plan_type,
                       p.purchased_amount, p.balance, p.expires_on, p.created_at,
                       COALESCE((SELECT SUM(r.amount) FROM plan_redemptions r
                                 WHERE r.plan_id=p.id AND r.reversed_at IS NULL),0) AS used_amount,
                       p.purchased_amount - COALESCE((SELECT SUM(x.amount) FROM plan_topups x WHERE x.plan_id=p.id),0)
                         AS initial_amount
                FROM customer_plans p JOIN customers c ON c.id=p.customer_id
                WHERE p.spa_id=%s AND p.created_at >= %s AND p.created_at < %s{customer_filter}
                ORDER BY p.created_at DESC, p.id DESC""",
            (u["spa"], lo, hi, *customer_args))

        balance_filter = " AND customer_id=%s" if customer_id is not None else ""
        available = db.all(
            f"""SELECT plan_type, COALESCE(SUM(balance),0) AS balance
                FROM customer_plans
                WHERE spa_id=%s AND (expires_on IS NULL OR expires_on >= CURRENT_DATE){balance_filter}
                GROUP BY plan_type""",
            (u["spa"], *customer_args))

        redemption_customer_filter = " AND p.customer_id=%s" if customer_id is not None else ""
        redemptions = db.all(
            f"""SELECT r.id, r.appointment_id, r.amount, r.unit, r.created_at AS deducted_at,
                       r.reversed_at, p.id AS plan_id, p.name AS plan_name,
                       c.id AS customer_id, c.name AS customer, c.phone,
                       a.start_at, a.duration_min, a.price, s.name AS service, t.name AS therapist
                FROM plan_redemptions r
                JOIN customer_plans p ON p.id=r.plan_id
                JOIN customers c ON c.id=p.customer_id
                JOIN appointments a ON a.id=r.appointment_id
                JOIN services s ON s.id=a.service_id
                JOIN therapists t ON t.id=a.therapist_id
                WHERE r.spa_id=%s
                  AND ((r.created_at >= %s AND r.created_at < %s)
                    OR (r.reversed_at >= %s AND r.reversed_at < %s)){redemption_customer_filter}
                ORDER BY GREATEST(r.created_at, COALESCE(r.reversed_at, r.created_at)) DESC, r.id DESC""",
            (u["spa"], lo, hi, lo, hi, *customer_args))

        activity = db.one(
            f"""SELECT
                  COALESCE(SUM(r.amount) FILTER (WHERE r.unit='hours' AND r.created_at >= %s AND r.created_at < %s),0) AS deducted_hours,
                  COALESCE(SUM(r.amount) FILTER (WHERE r.unit='rupees' AND r.created_at >= %s AND r.created_at < %s),0) AS deducted_rupees,
                  COALESCE(SUM(r.amount) FILTER (WHERE r.unit='hours' AND r.reversed_at >= %s AND r.reversed_at < %s),0) AS reversed_hours,
                  COALESCE(SUM(r.amount) FILTER (WHERE r.unit='rupees' AND r.reversed_at >= %s AND r.reversed_at < %s),0) AS reversed_rupees
                FROM plan_redemptions r JOIN customer_plans p ON p.id=r.plan_id
                WHERE r.spa_id=%s
                  AND ((r.created_at >= %s AND r.created_at < %s)
                    OR (r.reversed_at >= %s AND r.reversed_at < %s)){redemption_customer_filter}""",
            (lo, hi, lo, hi, lo, hi, lo, hi, u["spa"], lo, hi, lo, hi, *customer_args)) or {}

        topups = db.one(
            f"""SELECT COALESCE(SUM(x.amount) FILTER (WHERE p.plan_type='hours'),0) AS hours,
                       COALESCE(SUM(x.amount) FILTER (WHERE p.plan_type='rupees'),0) AS rupees, COUNT(*) AS n
                FROM plan_topups x JOIN customer_plans p ON p.id=x.plan_id
                WHERE x.spa_id=%s AND x.created_at >= %s AND x.created_at < %s{customer_filter}""",
            (u["spa"], lo, hi, *customer_args)) or {}

        def total(items, key):
            return round(sum(float(x.get(key) or 0) for x in items), 2)

        balance_by_type = {x["plan_type"]: float(x["balance"] or 0) for x in available}
        return {
            "month": month, "from": lo.isoformat(), "to": (hi - dt.timedelta(days=1)).isoformat(),
            "customer_id": customer_id,
            "summary": {
                "plans_added": len(plans),
                # new plans at their first amount plus every top-up made in the period
                "sold_hours": round(total([p for p in plans if p["plan_type"] == "hours"], "initial_amount")
                                    + float(topups.get("hours") or 0), 2),
                "sold_rupees": round(total([p for p in plans if p["plan_type"] == "rupees"], "initial_amount")
                                     + float(topups.get("rupees") or 0), 2),
                "topped_up_hours": round(float(topups.get("hours") or 0), 2),
                "topped_up_rupees": round(float(topups.get("rupees") or 0), 2),
                "topups": int(topups.get("n") or 0),
                "available_hours": round(balance_by_type.get("hours", 0), 2),
                "available_rupees": round(balance_by_type.get("rupees", 0), 2),
                "deducted_hours": round(float(activity.get("deducted_hours") or 0), 2),
                "deducted_rupees": round(float(activity.get("deducted_rupees") or 0), 2),
                "reversed_hours": round(float(activity.get("reversed_hours") or 0), 2),
                "reversed_rupees": round(float(activity.get("reversed_rupees") or 0), 2),
                "redemptions": len(redemptions),
            },
            "plans": plans,
            "redemptions": redemptions,
        }

    @app.get("/api/reports/incentives")
    def incentives(month: str = Query(...), u=Depends(admin)):
        check_month(month)
        rows = [payroll.compute_payslip(db, t, month) for t in
                db.all("SELECT * FROM therapists WHERE spa_id=%s AND is_active ORDER BY lower(name)", (u["spa"],))]
        for r in rows:
            r.pop("lines"); r.pop("bonuses")
        return {"month": month, "therapists": rows,
                "total_incentive": round(sum(r["incentive"] + r["extra_incentive"] for r in rows), 2),
                "total_payroll": round(sum(r["net_pay"] for r in rows), 2)}

    def payslip_for(tid: int, month: str, spa: int):
        check_month(month)
        t = db.one("SELECT * FROM therapists WHERE id=%s AND spa_id=%s", (tid, spa))
        if not t:
            raise HTTPException(404, "Therapist not found")
        p = payroll.compute_payslip(db, t, month)
        p["therapist_profile"] = {k: t.get(k) for k in ("phone", "bank_name", "bank_account_name", "bank_account_number",
                                                          "bank_ifsc", "upi_id")}
        return p

    # ---- extra incentives (admin) -----------------------------------------
    @app.get("/api/bonuses")
    def bonuses(month: str | None = Query(None), therapist_id: int | None = Query(None),
                date_from: dt.date | None = Query(None, alias="from"), date_to: dt.date | None = Query(None, alias="to"),
                u=Depends(admin)):
        lo, hi = period(month, date_from, date_to)
        sql = """SELECT b.id, b.therapist_id, t.name AS therapist, b.on_date, b.amount, b.note, b.appointment_id,
                        u.username AS added_by, b.created_at
                 FROM therapist_bonuses b JOIN therapists t ON t.id=b.therapist_id
                 LEFT JOIN users u ON u.id=b.created_by
                 WHERE b.spa_id=%s AND b.on_date >= %s AND b.on_date < %s"""
        args: list = [u["spa"], lo, hi]
        if therapist_id is not None:
            sql += " AND b.therapist_id=%s"; args.append(therapist_id)
        return db.all(sql + " ORDER BY b.on_date DESC, b.id DESC", args)

    @app.post("/api/bonuses", status_code=201)
    def add_bonus(b: BonusIn, u=Depends(admin)):
        if not db.one("SELECT 1 FROM therapists WHERE id=%s AND spa_id=%s", (b.therapist_id, u["spa"])):
            raise HTTPException(404, "Therapist not found")
        if b.appointment_id is not None and not db.one(
                "SELECT 1 FROM appointments WHERE id=%s AND therapist_id=%s", (b.appointment_id, b.therapist_id)):
            raise HTTPException(404, "Appointment not found for this therapist")
        bid = db.insert("""INSERT INTO therapist_bonuses(therapist_id,on_date,amount,note,appointment_id,created_by,spa_id)
                           VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                        (b.therapist_id, b.on_date, b.amount, (b.note or "").strip() or None, b.appointment_id, u["id"],
                         u["spa"]))
        return {"id": bid}

    # ---- expenses (admin) ------------------------------------------------
    @app.get("/api/expenses")
    def list_expenses(month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                      date_to: dt.date | None = Query(None, alias="to"), u=Depends(admin)):
        """The period's costs (one-off + regular as they fall due), totals by category, and the regular list."""
        lo, hi = period(month, date_from, date_to)
        rows = expenses_in(db, u["spa"], lo, hi)
        cats: dict[str, Decimal] = {}
        for x in rows:
            cats[x["category"]] = cats.get(x["category"], Decimal(0)) + payroll.money(x["amount"])
        return {"from": lo.isoformat(), "to": (hi - dt.timedelta(days=1)).isoformat(), "lines": rows,
                "total": float(sum(cats.values(), Decimal(0))),
                "by_category": [{"category": k, "amount": float(v)} for k, v in sorted(cats.items(), key=lambda kv: -kv[1])],
                "regular": db.all("SELECT * FROM recurring_expenses WHERE spa_id=%s ORDER BY ends_on NULLS FIRST, lower(name)",
                                  (u["spa"],))}

    @app.post("/api/expenses", status_code=201)
    def add_expense(b: ExpenseIn, u=Depends(admin)):
        return {"id": db.insert("""INSERT INTO expenses(spa_id,on_date,category,amount,note,created_by,payment_method)
                                   VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                                (u["spa"], b.on_date, b.category.strip(), b.amount, (b.note or "").strip() or None, u["id"],
                                 b.payment_method))}

    @app.put("/api/expenses/{eid}")
    def edit_expense(eid: int, b: ExpenseIn, u=Depends(admin)):
        if not db.run("UPDATE expenses SET on_date=%s,category=%s,amount=%s,note=%s,payment_method=%s WHERE id=%s AND spa_id=%s",
                      (b.on_date, b.category.strip(), b.amount, (b.note or "").strip() or None, b.payment_method, eid,
                       u["spa"])):
            raise HTTPException(404, "Expense not found")
        return {"id": eid}

    @app.delete("/api/expenses/{eid}", status_code=204)
    def delete_expense(eid: int, u=Depends(admin)):
        if not db.run("DELETE FROM expenses WHERE id=%s AND spa_id=%s", (eid, u["spa"])):
            raise HTTPException(404, "Expense not found")

    def check_recurring(b: RecurringExpenseIn):
        if b.ends_on and b.ends_on < b.starts_on:
            raise HTTPException(422, "End date must not be before the start date")

    @app.post("/api/expenses/recurring", status_code=201)
    def add_recurring(b: RecurringExpenseIn, u=Depends(admin)):
        check_recurring(b)
        return {"id": db.insert("""INSERT INTO recurring_expenses(spa_id,name,category,amount,day_of_month,starts_on,ends_on,notes,payment_method)
                                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                (u["spa"], b.name.strip(), b.category.strip(), b.amount, b.day_of_month, b.starts_on,
                                 b.ends_on, (b.notes or "").strip() or None, b.payment_method))}

    @app.put("/api/expenses/recurring/{rid}")
    def edit_recurring(rid: int, b: RecurringExpenseIn, u=Depends(admin)):
        """Change a regular cost. To stop it, set ends_on: past months keep counting it."""
        check_recurring(b)
        if not db.run("""UPDATE recurring_expenses SET name=%s,category=%s,amount=%s,day_of_month=%s,starts_on=%s,
                         ends_on=%s,notes=%s,payment_method=%s WHERE id=%s AND spa_id=%s""",
                      (b.name.strip(), b.category.strip(), b.amount, b.day_of_month, b.starts_on, b.ends_on,
                       (b.notes or "").strip() or None, b.payment_method, rid, u["spa"])):
            raise HTTPException(404, "Regular expense not found")
        return {"id": rid}

    @app.delete("/api/expenses/recurring/{rid}", status_code=204)
    def delete_recurring(rid: int, u=Depends(admin)):
        """Remove a regular cost entirely (also from past months). Prefer an end date to stop it."""
        if not db.run("DELETE FROM recurring_expenses WHERE id=%s AND spa_id=%s", (rid, u["spa"])):
            raise HTTPException(404, "Regular expense not found")

    @app.delete("/api/bonuses/{bid}", status_code=204)
    def delete_bonus(bid: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_bonuses WHERE id=%s AND spa_id=%s", (bid, u["spa"])):
            raise HTTPException(404, "Not found")
        return Response(status_code=204)

    @app.get("/api/payroll/{tid}/{month}")
    def payslip(tid: int, month: str, u=Depends(admin)):
        return payslip_for(tid, month, u["spa"])

    @app.get("/api/payroll/{tid}/{month}/pdf")
    def payslip_pdf(tid: int, month: str, u=Depends(admin)):
        p = payslip_for(tid, month, u["spa"])
        name = re.sub(r"[^A-Za-z0-9_-]", "_", p["therapist"])
        return Response(payroll.payslip_pdf(p, u["spa_name"]), media_type="application/pdf",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{payroll.file_name(u["spa_name"], "Payslip", name, month)}.pdf"'})

    @app.get("/api/health")
    def health():
        db.one("SELECT 1")  # fails (500) if the database is unreachable, so the load balancer sees it
        return {"ok": True}

    @app.get("/api/deductions")
    def deductions(month: str = Query(...), therapist_id: Optional[int] = None, u=Depends(admin)):
        check_month(month)
        lo, hi = period(month, None, None)
        sql = """SELECT d.*, t.name AS therapist FROM therapist_deductions d JOIN therapists t ON t.id=d.therapist_id
                 WHERE d.spa_id=%s AND d.on_date >= %s AND d.on_date < %s"""
        args: list = [u["spa"], lo, hi]
        if therapist_id:
            sql += " AND d.therapist_id=%s"; args.append(therapist_id)
        return db.all(sql + " ORDER BY d.on_date DESC, d.id DESC", tuple(args))

    @app.post("/api/deductions", status_code=201)
    def add_deduction(b: DeductionIn, u=Depends(admin)):
        if not db.one("SELECT 1 FROM therapists WHERE id=%s AND spa_id=%s", (b.therapist_id, u["spa"])):
            raise HTTPException(404, "Therapist not found")
        return {"id": db.insert("""INSERT INTO therapist_deductions(spa_id,therapist_id,kind,amount,reason,on_date,created_by)
                                   VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                                (u["spa"], b.therapist_id, b.kind, b.amount, b.reason.strip(), b.on_date, u["id"]))}

    @app.delete("/api/deductions/{did}", status_code=204)
    def delete_deduction(did: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_deductions WHERE id=%s AND spa_id=%s", (did, u["spa"])):
            raise HTTPException(404, "Deduction not found")

    @app.get("/api/absences")
    def absences(month: str = Query(...), u=Depends(admin)):
        """The month's absences, and each therapist's attendance: shift days scheduled (up to today), days away, present."""
        check_month(month)
        lo, hi = period(month, None, None)
        rows = db.all("""SELECT x.*, t.name AS therapist FROM therapist_absences x JOIN therapists t ON t.id=x.therapist_id
                         WHERE x.spa_id=%s AND x.on_date >= %s AND x.on_date < %s ORDER BY x.on_date, t.name""", (u["spa"], lo, hi))
        att = db.all("""WITH days AS (
                              SELECT d::date AS day FROM generate_series(%s::date, LEAST(%s::date - 1, CURRENT_DATE), '1 day') d
                            ), staff AS (
                              SELECT t.id, t.spa_id, t.name, t.is_active, t.joined_on FROM therapists t
                              WHERE t.spa_id=%s AND (t.is_active OR EXISTS (
                                SELECT 1 FROM appointments ap WHERE ap.spa_id=t.spa_id AND ap.therapist_id=t.id
                                  AND ap.start_at >= %s AND ap.start_at < %s))
                            ), sched AS (
                              SELECT DISTINCT x.therapist_id, days.day FROM days
                              JOIN therapist_shift_assignments x ON x.day_of_week=EXTRACT(ISODOW FROM days.day)::int-1
                              JOIN staff st ON st.id=x.therapist_id AND st.spa_id=x.spa_id
                              JOIN shifts sh ON sh.id=x.shift_id AND sh.spa_id=x.spa_id AND sh.is_active
                              WHERE x.spa_id=%s AND (st.joined_on IS NULL OR days.day >= st.joined_on)
                              UNION
                              SELECT st.id, days.day FROM days CROSS JOIN staff st
                              WHERE (st.joined_on IS NULL OR days.day >= st.joined_on)
                                AND NOT EXISTS (SELECT 1 FROM therapist_shift_assignments x
                                                WHERE x.spa_id=st.spa_id AND x.therapist_id=st.id)
                            ), attendance AS (
                              SELECT sc.therapist_id, COUNT(*) AS scheduled,
                                     COALESCE(SUM(CASE WHEN ab.id IS NULL THEN 0 WHEN ab.half_day THEN 0.5 ELSE 1 END),0) AS away
                              FROM sched sc LEFT JOIN therapist_absences ab
                                ON ab.spa_id=%s AND ab.therapist_id=sc.therapist_id
                               AND ab.on_date=sc.day AND ab.on_date <= CURRENT_DATE GROUP BY sc.therapist_id
                            )
                            SELECT st.id AS therapist_id, st.name AS therapist, st.is_active,
                                   COALESCE(a.scheduled,0) AS scheduled, COALESCE(a.away,0) AS away
                            FROM staff st LEFT JOIN attendance a ON a.therapist_id=st.id
                            ORDER BY lower(st.name)""",
                         (lo, hi, u["spa"], lo, hi, u["spa"], u["spa"]))
        for r in att:
            r["scheduled"] = int(r["scheduled"])
            r["away"] = min(float(r["away"]), float(r["scheduled"]))
            r["present"] = max(float(r["scheduled"]) - r["away"], 0)
        return {"month": month, "absences": rows, "attendance": att}

    @app.post("/api/absences", status_code=201)
    def add_absence(b: AbsenceIn, u=Depends(admin)):
        therapist = db.one("SELECT joined_on FROM therapists WHERE id=%s AND spa_id=%s", (b.therapist_id, u["spa"]))
        if not therapist:
            raise HTTPException(404, "Therapist not found")
        if therapist["joined_on"]:
            therapist["joined_on"] = dt.date.fromisoformat(str(therapist["joined_on"])[:10])
        if therapist["joined_on"] and b.on_date < therapist["joined_on"]:
            raise HTTPException(422, "Absence cannot be recorded before the therapist's joining date")
        end = b.to_date or b.on_date
        if therapist["joined_on"] and end < therapist["joined_on"]:
            raise HTTPException(422, "Absence cannot be recorded before the therapist's joining date")
        if end < b.on_date or (end - b.on_date).days > 62:
            raise HTTPException(422, "Pick a range of up to 2 months")
        n = 0
        with db.tx() as t:
            d = b.on_date
            while d <= end:
                n += t.run("""INSERT INTO therapist_absences(spa_id,therapist_id,on_date,kind,half_day,note,created_by)
                              VALUES(%s,%s,%s,%s,%s,%s,%s)
                              ON CONFLICT (therapist_id,on_date) DO UPDATE SET kind=EXCLUDED.kind, half_day=EXCLUDED.half_day,
                                note=EXCLUDED.note""",
                           (u["spa"], b.therapist_id, d, b.kind, b.half_day, (b.note or "").strip() or None, u["id"]))
                d += dt.timedelta(days=1)
        return {"days": n}

    @app.delete("/api/absences/{aid}", status_code=204)
    def delete_absence(aid: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_absences WHERE id=%s AND spa_id=%s", (aid, u["spa"])):
            raise HTTPException(404, "Absence not found")

    def insight(kind, month, date_from, date_to, days, u):
        if kind not in insights.KINDS:
            raise HTTPException(404, "Unknown report")
        lo, hi = period(month, date_from, date_to)
        r = insights.run(db, kind, u["spa"], lo, hi, days, expenses_in)
        if kind == "therapists" and month:
            # attendance and pay for the month, matched by therapist name (names are unique enough per spa)
            att = {x["therapist"]: x for x in absences(month, u)["attendance"]}
            pay = {}
            for t in db.all("SELECT * FROM therapists WHERE spa_id=%s", (u["spa"],)):
                try:
                    pay[t["name"]] = payroll.compute_payslip(db, t, month)
                except Exception:  # noqa: BLE001 - a missing payslip must not break the report
                    pass
            r["columns"] = r["columns"] + ["Days present", "Days away", "Deductions", "Net pay"]
            for row in r["rows"]:
                a_, p_ = att.get(row[0], {}), pay.get(row[0], {})
                row += [a_.get("present"), a_.get("away"), p_.get("deductions_total"), p_.get("net_pay")]
        return {**r, "kind": kind, "from": lo.isoformat(), "to": (hi - dt.timedelta(days=1)).isoformat()}

    class ExportIn(BaseModel):
        title: str = Field(min_length=1, max_length=120)
        period: str = Field(default="", max_length=120)
        columns: list[str] = Field(min_length=1, max_length=30)
        rows: list[list] = Field(default_factory=list, max_length=5000)

    @app.post("/api/export/{ext}")
    def export_table(ext: Literal["pdf", "xlsx"], b: ExportIn, u=Depends(member)):
        """Any on-screen table as a branded PDF or Excel file (the page sends what it shows)."""
        name = payroll.file_name(u["spa_name"], b.title, b.period or dt.date.today().isoformat())
        if ext == "pdf":
            return Response(payroll.table_pdf(u["spa_name"], b.title, b.period, b.columns, b.rows), media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        wb = Workbook(); ws = wb.active; ws.title = b.title[:31]
        ws.append([u["spa_name"]]); ws["A1"].font = Font(bold=True, size=14)
        ws.append([f"{b.title}  ·  {b.period}  ·  generated {payroll.generated_at():%d %b %Y %H:%M} IST"]); ws.append([])
        ws.append(b.columns)
        for c in ws[4]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0E6E6A")
        for row in b.rows:
            ws.append([v if isinstance(v, (int, float)) or v is None else str(v) for v in row])
        for i, col in enumerate(b.columns, 1):
            ws.column_dimensions[chr(64 + i) if i <= 26 else "Z"].width = max(12, len(col) + 4)
        out = io.BytesIO(); wb.save(out)
        return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    @app.get("/api/reports/overview")
    def overview(month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                 date_to: dt.date | None = Query(None, alias="to"), u=Depends(admin)):
        """High-level counts only -- no customer or therapist names (those live in the detailed tabs)."""
        lo, hi = period(month, date_from, date_to)
        q = {"spa": u["spa"], "lo": lo, "hi": hi}
        b = db.one("""SELECT COUNT(*) total, COUNT(*) FILTER (WHERE status='completed') completed,
                             COUNT(*) FILTER (WHERE status='booked') booked, COUNT(*) FILTER (WHERE status='cancelled') cancelled,
                             COUNT(*) FILTER (WHERE status='no_show') no_show,
                             COALESCE(SUM(duration_min) FILTER (WHERE status='completed'),0)/60.0 hours,
                             COUNT(DISTINCT customer_id) FILTER (WHERE status='completed') customers
                      FROM appointments WHERE spa_id=%(spa)s AND start_at >= %(lo)s AND start_at < %(hi)s""", q)
        c = db.one("""WITH v AS (SELECT customer_id, MIN(start_at)::date first FROM appointments
                                 WHERE spa_id=%(spa)s AND status='completed' GROUP BY 1),
                           p AS (SELECT DISTINCT customer_id FROM appointments WHERE spa_id=%(spa)s AND status='completed'
                                 AND start_at >= %(lo)s AND start_at < %(hi)s)
                      SELECT COUNT(*) FILTER (WHERE v.first >= %(lo)s) new_visitors,
                             COUNT(*) FILTER (WHERE v.first < %(lo)s) AS returning_visitors
                      FROM p JOIN v USING (customer_id)""", q)
        c["signed_up"] = db.one("SELECT COUNT(*) n FROM customers WHERE spa_id=%(spa)s AND created_at >= %(lo)s AND created_at < %(hi)s", q)["n"]
        m = db.one("""SELECT COUNT(*) FILTER (WHERE created_at >= %(lo)s AND created_at < %(hi)s) sold,
                             COUNT(*) FILTER (WHERE balance > 0 AND (expires_on IS NULL OR expires_on >= CURRENT_DATE)) active,
                             COUNT(*) FILTER (WHERE balance > 0 AND expires_on BETWEEN CURRENT_DATE AND CURRENT_DATE + 7) expiring_week,
                             COUNT(*) FILTER (WHERE paid_at IS NULL AND balance > 0) unpaid
                      FROM customer_plans WHERE spa_id=%(spa)s""", q)
        m["hours_used"] = db.one("""SELECT COALESCE(SUM(amount),0) n FROM plan_redemptions WHERE spa_id=%(spa)s AND unit='hours'
                                    AND reversed_at IS NULL AND created_at >= %(lo)s AND created_at < %(hi)s""", q)["n"]
        pay = db.all("""SELECT method, COUNT(*) n, SUM(amount) amount FROM payments WHERE spa_id=%(spa)s
                        AND received_at >= %(lo)s AND received_at < %(hi)s GROUP BY 1 ORDER BY 3 DESC""", q)
        day = db.one("""SELECT to_char(start_at,'FMDay') d, COUNT(*) n FROM appointments WHERE spa_id=%(spa)s
                        AND status<>'cancelled' AND start_at >= %(lo)s AND start_at < %(hi)s GROUP BY 1 ORDER BY 2 DESC LIMIT 1""", q)
        hour = db.one("""SELECT EXTRACT(HOUR FROM start_at)::int h, COUNT(*) n FROM appointments WHERE spa_id=%(spa)s
                         AND status<>'cancelled' AND start_at >= %(lo)s AND start_at < %(hi)s GROUP BY 1 ORDER BY 2 DESC LIMIT 1""", q)
        svc = db.all("""SELECT s.name, COUNT(*) n, SUM(a.price) revenue FROM appointments a JOIN services s ON s.id=a.service_id
                        WHERE a.spa_id=%(spa)s AND a.status='completed' AND a.start_at >= %(lo)s AND a.start_at < %(hi)s
                        GROUP BY 1 ORDER BY 2 DESC""", q)
        staff = db.one("""SELECT COUNT(*) FILTER (WHERE is_active) active FROM therapists WHERE spa_id=%(spa)s""", q)
        return {"from": lo, "to": hi, "bookings": b, "customers": c, "memberships": m, "payments": pay,
                "busiest_day": day, "busiest_hour": hour, "services": svc, "therapists_active": staff["active"]}

    @app.get("/api/reports/insights/{kind}")
    def insight_json(kind: str, month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                     date_to: dt.date | None = Query(None, alias="to"), days: int = Query(30, ge=1, le=365), u=Depends(admin)):
        """One report tab: therapists, plans, services, customers, payments, expenses, lapsed, busy, utilisation,
        cancellations, expiring, dues. `days` drives lapsed (not seen for N days) and expiring (within N days)."""
        return insight(kind, month, date_from, date_to, days, u)

    def closing(day: Optional[dt.date], month: Optional[str], u):
        """End-of-day or end-of-month summary: money in by source, bookings, memberships, expenses and (monthly) profit."""
        if day:
            r = summary(None, None, day, day, None, None, None, u)
            title, period_label = "Daily closing", day.strftime("%d %b %Y")
        else:
            r = summary(month, None, None, None, None, None, None, u)
            title, period_label = "Monthly closing", payroll.period_label(month)
        lo, hi = period(None if day else month, day, day)
        counts = db.one("""SELECT COUNT(*) FILTER (WHERE status='completed') AS done, COUNT(*) FILTER (WHERE status='booked') AS open,
                                  COUNT(*) FILTER (WHERE status='cancelled') AS cancelled, COUNT(*) FILTER (WHERE status='no_show') AS no_show,
                                  COUNT(*) AS total
                           FROM appointments WHERE spa_id=%s AND start_at >= %s AND start_at < %s""", (u["spa"], lo, hi))
        sold = db.one("SELECT COUNT(*) AS n FROM customer_plans WHERE spa_id=%s AND created_at >= %s AND created_at < %s",
                      (u["spa"], lo, hi))["n"]
        methods = {m["method"]: m["services"] + m["plans"] for m in r.get("by_method", [])}
        rows = [["Money received", ""],
                *[[f"  {payroll.METHODS.get(k, k)}", round(v, 2)] for k, v in methods.items()],
                ["  Total received", round(sum(methods.values()), 2)],
                ["  Refunds", round(-sum(m.get("refunds", 0) for m in r.get("by_method", [])), 2)] if any(m.get("refunds") for m in r.get("by_method", [])) else None,
                ["Services", ""],
                ["  Completed", counts["done"]], ["  Still booked", counts["open"]], ["  Cancelled", counts["cancelled"]],
                ["  No-shows", counts["no_show"]], ["  Service revenue", r["revenue"]], ["  Service time (hours)", round(r.get("minutes", 0) / 60, 1)],
                ["  Paid from memberships", r.get("paid_by_plan", 0)],
                ["Customers & memberships", ""],
                ["  New customers", r["new_customers"]], ["  Memberships sold", sold], ["  Membership sales", r.get("plan_sales", 0)],
                ["  Membership payments pending", r.get("plan_dues", 0)],
                ["Spending", ""], ["  Expenses", r.get("expenses", 0)]]
        if r.get("profit") is not None:
            rows += [["Profit", ""], ["  Money collected", r["collected"]], ["  Payroll", r["payroll"]], ["  Expenses", r["expenses"]],
                     ["  Net profit", r["profit"]]]
        rows = [x for x in rows if x]
        return {"title": title, "period": period_label, "columns": ["Item", "Value"], "rows": rows,
                "by_method": r.get("by_method", []), "counts": counts, "revenue": r["revenue"], "collected": r.get("collected"),
                "expenses": r.get("expenses", 0), "profit": r.get("profit"), "new_customers": r["new_customers"], "memberships_sold": sold,
                "plan_sales": r.get("plan_sales", 0), "paid_by_plan": r.get("paid_by_plan", 0), "payroll": r.get("payroll")}

    @app.get("/api/reports/closing")
    def closing_json(day: Optional[dt.date] = None, month: Optional[str] = None, u=Depends(admin)):
        if not day and not month:
            day = dt.date.today()
        return closing(day, month, u)

    @app.get("/api/reports/closing/{ext}")
    def closing_file(ext: Literal["pdf", "xlsx"], day: Optional[dt.date] = None, month: Optional[str] = None, u=Depends(admin)):
        if not day and not month:
            day = dt.date.today()
        r = closing(day, month, u)
        name = payroll.file_name(u["spa_name"], r["title"], str(day) if day else month)
        if ext == "pdf":
            vals = {str(x[0]).strip(): x[1] for x in r["rows"] if len(x) > 1}
            pick = [(k, vals[k]) for k in ("Total received", "Completed", "Service revenue", "Net profit", "Expenses") if k in vals]
            kp = [(k, (f"\u20b9{float(v):,.0f}" if isinstance(v, float) or k != "Completed" else str(v))) for k, v in pick][:4]
            body = payroll.table_pdf(u["spa_name"], r["title"], r["period"], r["columns"], r["rows"], kpis=kp)
            return Response(body, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook(); ws = wb.active; ws.title = r["title"]
        ws.append([u["spa_name"]]); ws["A1"].font = Font(bold=True, size=14)
        ws.append([f"{r['title']} · {r['period']} · generated {payroll.generated_at():%d %b %Y %H:%M} IST"]); ws.append([])
        for row in r["rows"]:
            ws.append(row)
            if row[1] == "":
                ws.cell(ws.max_row, 1).font = Font(bold=True)
        ws.column_dimensions["A"].width = 34; ws.column_dimensions["B"].width = 16
        out = io.BytesIO(); wb.save(out)
        return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    @app.get("/api/reports/insights/{kind}/pdf")
    def insight_pdf(kind: str, month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                    date_to: dt.date | None = Query(None, alias="to"), days: int = Query(30, ge=1, le=365), u=Depends(admin)):
        r = insight(kind, month, date_from, date_to, days, u)
        pdf = payroll.table_pdf(u["spa_name"], r["title"], f"{r['from']} to {r['to']}", r["columns"], r["rows"], r.get("total"))
        name = payroll.file_name(u["spa_name"], r["title"], month or f"{r['from']}_to_{r['to']}")
        return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @app.get("/api/reports/insights/{kind}/xlsx")
    def insight_xlsx(kind: str, month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                     date_to: dt.date | None = Query(None, alias="to"), days: int = Query(30, ge=1, le=365), u=Depends(admin)):
        r = insight(kind, month, date_from, date_to, days, u)
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        wb = Workbook(); ws = wb.active; ws.title = r["title"][:31]
        ws.append([u["spa_name"]]); ws["A1"].font = Font(bold=True, size=14)
        ws.append([f"{r['title']}  ·  {r['from']} to {r['to']}  ·  generated {payroll.generated_at():%d %b %Y %H:%M} IST"])
        ws.append([]); ws.append(r["columns"])
        for c in ws[4]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0E6E6A")
        for row in r["rows"]:
            ws.append(row)
        if r.get("total"):
            ws.append(r["total"])
        for i, col in enumerate(r["columns"], 1):
            ws.column_dimensions[chr(64 + i)].width = max(12, len(col) + 4)
        out = io.BytesIO(); wb.save(out)
        name = payroll.file_name(u["spa_name"], r["title"], month or f"{r['from']}_to_{r['to']}")
        return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    @app.get("/api/audit")
    def audit(page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200), user_id: Optional[int] = None,
              kind: str = "", ref: str = "",
              q: str = "", date_from: dt.date | None = Query(None, alias="from"), date_to: dt.date | None = Query(None, alias="to"),
              u=Depends(current_user)):
        """Newest first. Admins see their own spa; a superadmin sees the picked spa, or everything when none is picked."""
        if u["role"] not in ("admin", "superadmin"):
            raise HTTPException(403, "Admins only")
        where, args = [], []
        if u["role"] != "superadmin" or u["spa"] is not None:
            where.append("spa_id=%s"); args.append(u["spa"])
        if user_id:
            where.append("user_id=%s"); args.append(user_id)
        if kind in AUDIT_KINDS:
            where.append("path ~ %s"); args.append(AUDIT_KINDS[kind])
        if ref and re.fullmatch(r"[a-z]+:\d+", ref):
            k, i = ref.split(":")
            seg = {v: k2 for k2, v in SEG_KIND.items()}.get(k)
            if seg:
                where.append("(path ~ %s OR details->>%s = %s)"); args += [f"/{seg}/{i}(/|$)", f"{k}_id", i]
        if q.strip():
            where.append("(action ILIKE %s OR username ILIKE %s OR path ILIKE %s OR details::text ILIKE %s)")
            like = f"%{q.strip()}%"; args += [like] * 4
        if date_from:
            where.append("at >= %s"); args.append(date_from)
        if date_to:
            where.append("at < %s"); args.append(date_to + dt.timedelta(days=1))
        w = (" WHERE " + " AND ".join(where)) if where else ""
        total = db.one(f"SELECT COUNT(*) AS n FROM audit_log{w}", tuple(args))["n"]
        rows = db.all(f"SELECT * FROM audit_log{w} ORDER BY at DESC, id DESC LIMIT %s OFFSET %s",
                      (*args, size, (page - 1) * size))
        name_audit_rows(rows)
        return {"total": total, "page": page, "size": size, "items": rows}

    AUDIT_KINDS = {
        "bookings": r"^/api/(appointments|onboarding)", "memberships": r"/(plans|plan-packages|topup|plan-topups)(/|$)",
        "payments": r"/(payments|refunds|paid)(/|$)", "staff": r"^/api/(therapists|shifts|shift-assignments|absences|deductions|bonuses)",
        "users": r"^/api/(users|auth)", "expenses": r"^/api/(expenses|recurring)", "settings": r"^/api/(spa|platform|spas)",
        "customers": r"^/api/customers(/\d+)?$",
    }

    # what an id in an audit path or body points at -> SQL giving (id, readable name)
    AUDIT_NAMES = {
        "therapist": "SELECT id, name FROM therapists WHERE id = ANY(%s)",
        "customer": "SELECT id, name || ' (' || phone || ')' FROM customers WHERE id = ANY(%s)",
        "service": "SELECT id, name FROM services WHERE id = ANY(%s)",
        "user": "SELECT id, username FROM users WHERE id = ANY(%s)",
        "package": "SELECT id, name FROM plan_packages WHERE id = ANY(%s)",
        "plan": "SELECT id, name FROM customer_plans WHERE id = ANY(%s)",
        "shift": "SELECT id, name FROM shifts WHERE id = ANY(%s)",
        "appointment": """SELECT a.id, c.name || ' · ' || s.name || ' · ' || to_char(a.start_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon HH24:MI')
                          FROM appointments a JOIN customers c ON c.id=a.customer_id JOIN services s ON s.id=a.service_id
                          WHERE a.id = ANY(%s)""",
    }
    SEG_KIND = {"therapists": "therapist", "customers": "customer", "services": "service", "users": "user",
                "plan-packages": "package", "plans": "plan", "shifts": "shift", "appointments": "appointment"}

    def name_audit_rows(rows):
        """Adds `target` (e.g. "Therapist Asha") and `names` ({field: name}) so the log never shows bare ids."""
        want: dict[str, set] = {k: set() for k in AUDIT_NAMES}
        for r in rows:
            segs = (r.get("path") or "").split("/")[2:]
            r["_refs"] = [(SEG_KIND[segs[i]], int(segs[i + 1])) for i in range(len(segs) - 1)
                          if segs[i] in SEG_KIND and segs[i + 1].isdigit()]
            d = r.get("details") if isinstance(r.get("details"), dict) else {}
            r["_fields"] = [(k, k[:-3].replace("plan_package", "package"), v) for k, v in d.items()
                            if k.endswith("_id") and isinstance(v, int)]
            for kind, i in r["_refs"]:
                want[kind].add(i)
            for _, kind, v in r["_fields"]:
                if kind in want:
                    want[kind].add(v)
        found = {k: {v[0]: v[1] for v in (list(x.values()) for x in db.all(AUDIT_NAMES[k], (list(ids),)))} if ids else {}
                 for k, ids in want.items()}
        for r in rows:
            r["target"] = " › ".join(f"{k.capitalize()} {found[k].get(i, '#' + str(i) + ' (deleted)')}" for k, i in r.pop("_refs"))
            r["names"] = {f: found[k].get(v, f"#{v}") for f, k, v in r.pop("_fields") if k in found}


    # ---- support tickets -------------------------------------------------
    def ticket_access(ticket_id: int, u):
        ticket = db.one("SELECT * FROM support_tickets WHERE id=%s", (ticket_id,))
        if not ticket:
            raise HTTPException(404, "Support ticket not found")
        if u["role"] != "superadmin" and ticket["spa_id"] != u["spa_id"]:
            raise HTTPException(404, "Support ticket not found")
        return ticket

    def ticket_payload(ticket, include_contact=False):
        spa = db.one("SELECT name,contact_phone,contact_email,owner_name,owner_phone FROM spas WHERE id=%s", (ticket["spa_id"],))
        creator = db.one("SELECT username FROM users WHERE id=%s", (ticket["created_by"],))
        payload = {**ticket, "spa_name": spa["name"] if spa else None,
                   "requester": creator["username"] if creator else "Former user"}
        if include_contact and spa:
            payload.update({"contact_phone": spa["contact_phone"], "contact_email": spa["contact_email"],
                            "owner_name": spa["owner_name"], "owner_phone": spa["owner_phone"]})
        payload["messages"] = db.all(
            """SELECT m.id,m.sender_id,m.sender_role,m.message,m.created_at,u.username AS sender
               FROM support_ticket_messages m LEFT JOIN users u ON u.id=m.sender_id
               WHERE m.ticket_id=%s ORDER BY m.created_at,m.id""", (ticket["id"],))
        return payload

    @app.get("/api/support/tickets")
    def support_tickets(status: Optional[str] = Query(None), u=Depends(current_user)):
        if u["role"] == "superadmin":
            where, args = (" WHERE t.status=%s", (status,)) if status else ("", ())
            return db.all(
                """SELECT t.*,p.name AS spa_name,usr.username AS requester,p.contact_phone,p.contact_email,p.owner_name,p.owner_phone
                   FROM support_tickets t JOIN spas p ON p.id=t.spa_id
                   LEFT JOIN users usr ON usr.id=t.created_by""" + where +
                " ORDER BY CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END,t.updated_at DESC",
                args)
        if not u["spa_id"]:
            raise HTTPException(400, "A business account is required to view support tickets")
        where, args = (" AND status=%s", (status,)) if status else ("", ())
        return db.all(
            """SELECT id,spa_id,created_by,subject,category,priority,status,assigned_to,resolution,created_at,updated_at,resolved_at
               FROM support_tickets WHERE spa_id=%s""" + where + " ORDER BY updated_at DESC",
            (u["spa_id"], *args))

    @app.post("/api/support/tickets", status_code=201)
    def create_support_ticket(b: SupportTicketIn, u=Depends(current_user)):
        if not u["spa_id"] or u["role"] == "superadmin":
            raise HTTPException(400, "Select a business account before raising a ticket")
        with db.tx() as t:
            tid = t.insert(
                """INSERT INTO support_tickets(spa_id,created_by,subject,category,priority)
                   VALUES(%s,%s,%s,%s,%s)""",
                (u["spa_id"],u["id"],b.subject.strip(),b.category,b.priority))
            t.run(
                """INSERT INTO support_ticket_messages(ticket_id,sender_id,sender_role,message)
                   VALUES(%s,%s,%s,%s)""", (tid,u["id"],u["role"],b.message.strip()))
        return ticket_payload(db.one("SELECT * FROM support_tickets WHERE id=%s", (tid,)))

    @app.get("/api/support/tickets/{ticket_id}")
    def get_support_ticket(ticket_id: int, u=Depends(current_user)):
        return ticket_payload(ticket_access(ticket_id, u), include_contact=u["role"] == "superadmin")

    @app.post("/api/support/tickets/{ticket_id}/messages", status_code=201)
    def add_support_message(ticket_id: int, b: SupportMessageIn, u=Depends(current_user)):
        ticket = ticket_access(ticket_id, u)
        with db.tx() as t:
            t.run(
                """INSERT INTO support_ticket_messages(ticket_id,sender_id,sender_role,message)
                   VALUES(%s,%s,%s,%s)""", (ticket_id,u["id"],u["role"],b.message.strip()))
            if u["role"] == "superadmin":
                t.run("""UPDATE support_tickets SET status=CASE WHEN status IN ('resolved','closed') THEN status
                                  ELSE 'waiting_on_user' END,updated_at=now() WHERE id=%s""", (ticket_id,))
            else:
                t.run("""UPDATE support_tickets SET status=CASE WHEN status IN ('resolved','closed') THEN 'open'
                                  ELSE status END,updated_at=now(),resolved_at=NULL,resolution=NULL WHERE id=%s""",
                      (ticket_id,))
        return get_support_ticket(ticket_id, u)

    @app.patch("/api/support/tickets/{ticket_id}")
    def update_support_ticket(ticket_id: int, b: SupportTicketUpdate, u=Depends(superadmin)):
        ticket_access(ticket_id, u)
        if b.status == "resolved" and not (b.resolution or "").strip():
            raise HTTPException(422, "Add a resolution summary before resolving this ticket")
        if b.assigned_to is not None:
            assignee = db.one("SELECT id FROM users WHERE id=%s AND role='superadmin' AND is_active", (b.assigned_to,))
            if not assignee:
                raise HTTPException(422, "Assignee must be an active superadmin")
        db.run(
            """UPDATE support_tickets SET status=%s,priority=COALESCE(%s,priority),resolution=%s,
                       assigned_to=COALESCE(%s,assigned_to),resolved_at=CASE WHEN %s='resolved' THEN COALESCE(resolved_at,now())
                                                       WHEN %s IN ('open','in_progress','waiting_on_user') THEN NULL
                                                       ELSE resolved_at END,
                       updated_at=now() WHERE id=%s""",
            (b.status,b.priority,(b.resolution or "").strip() or None,b.assigned_to,b.status,b.status,ticket_id))
        return ticket_payload(db.one("SELECT * FROM support_tickets WHERE id=%s", (ticket_id,)), include_contact=True)

    return app

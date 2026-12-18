"""Request models and small pure helpers shared by the route modules."""
import datetime as dt
import re
from decimal import Decimal
from typing import Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator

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
    hourly_rate: float = Field(default=0, ge=0, le=100000)  # incentive per completed hour
    hourly_min_appointments: int = Field(default=0, ge=0, le=10000)  # month's appointments needed first; 0 = always
    hourly_min_hours: float = Field(default=0, ge=0, le=10000)  # month's hours needed first; 0 = none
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


THERAPIST_DETAILS = ("email", "gender", "dob", "address", "specialities", "experience_years", "notes", "emergency_name", "emergency_phone", "id_proof_type", "id_proof_number", "bank_name", "bank_account_name", "bank_account_number", "bank_ifsc", "upi_id", "hourly_rate", "hourly_min_appointments", "hourly_min_hours")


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
    plan_partial: bool = False  # balance too small: use what is left, the rest is paid another way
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
    # How the customer will pay when not paying from a membership; None on edit keeps what was chosen.
    pay_method: Optional[Literal["cash", "upi", "card", "bank_transfer", "other"]] = None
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
    # completing: write off what is still due after the membership and the payment (needs a reason)
    waive_amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    waive_reason: Optional[str] = Field(default=None, max_length=200)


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


class CurrencyIn(BaseModel):
    currency: Literal['INR', 'USD', 'EUR', 'GBP', 'AED', 'SAR', 'SGD', 'AUD', 'CAD']


class SpaSettingsIn(BaseModel):
    currency: Literal['INR', 'USD', 'EUR', 'GBP', 'AED', 'SAR', 'SGD', 'AUD', 'CAD']
    timezone: str = Field(min_length=3, max_length=64)
    phone_code: str = Field(pattern=r"^[0-9]{1,4}$")
    tax_label: str = Field(min_length=1, max_length=20)
    default_tax_rate: Decimal = Field(ge=0, le=28, max_digits=5, decimal_places=2)
    date_format: Literal['d MMM yyyy', 'dd/MM/yyyy', 'MM/dd/yyyy', 'yyyy-MM-dd']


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


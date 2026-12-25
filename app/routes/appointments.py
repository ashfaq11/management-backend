"""appointments routes."""
import datetime as dt
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg import errors as pgerr

from .. import currency
from ..schemas import (
    SLOT_TAKEN,
    AppointmentIn,
    AssignPlanIn,
    Status,
    StatusIn,
    apply_discount,
    assign_package,
    search_terms,
)


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    member = ctx.member
    payment_due = ctx.payment_due

    # Double-booking is refused by the database itself (appointments_no_overlap), so it holds even
    # with several API processes; we only translate that error into a 409. Two bookings racing for one slot can
    # also meet in a deadlock while PostgreSQL checks that constraint; the one it aborts lost the slot, so it is a 409 too.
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
            tax_amount = (Decimal(str(price)) * tax_rate / Decimal("100")).quantize(Decimal("0.01"), ROUND_HALF_UP) if apply_tax else Decimal("0.00")
            return t.insert("""INSERT INTO appointments(customer_id,therapist_id,service_id,start_at,duration_min,price,notes,
                                                        spa_id,discount,discount_type,discount_value,tax_applied,tax_rate,tax_amount,pay_method)
                               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (b.customer_id, th["id"], sv["id"], start, b.duration_min or sv["duration_min"],
                             price, b.notes, spa, off, dtype, dval, apply_tax, tax_rate if apply_tax else Decimal("0"), tax_amount,
                             b.pay_method))
        except (pgerr.ExclusionViolation, pgerr.DeadlockDetected):
            raise HTTPException(409, SLOT_TAKEN)

    @router.get("/api/appointments")
    def appointments(date: Optional[dt.date] = None, date_from: Optional[dt.date] = Query(None, alias="from"),
                     date_to: Optional[dt.date] = Query(None, alias="to"), therapist_id: Optional[int] = None,
                     status: Optional[Status] = None, q: Optional[str] = Query(None, max_length=80),
                     id: Optional[int] = Query(None, ge=1),
                     limit: int = Query(1500, ge=1, le=1500), offset: int = Query(0, ge=0),
                     newest_first: bool = False, response: Response = None, u=Depends(member)):
        """Appointments in a date range. `limit`/`offset` page through a long range, `q` filters by customer, phone,
        service or therapist, `newest_first` lists the latest first (search), and `X-Total-Count` says how many rows match in all."""
        sql = """SELECT a.*, c.name AS customer, c.phone, c.preferred_payment_method,
                         s.name AS service, t.name AS therapist,
                         COALESCE(pay.paid_amount,0) AS paid_amount,
                         GREATEST(a.price+COALESCE(a.tax_amount,0)-a.waived_amount-COALESCE(pay.paid_amount,0)-COALESCE((SELECT COALESCE(r.covered,a.price)
                                  FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id
                                  AND r.reversed_at IS NULL LIMIT 1),0),0) AS balance_due,
                         CASE WHEN a.price+COALESCE(a.tax_amount,0)-a.waived_amount<=0 OR COALESCE(pay.paid_amount,0) >= a.price+COALESCE(a.tax_amount,0)-a.waived_amount
                                   OR (COALESCE(pay.paid_amount,0) > 0 AND COALESCE(pay.paid_amount,0)
                                       + COALESCE((SELECT COALESCE(r.covered,a.price) FROM plan_redemptions r
                                                   WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id AND r.reversed_at IS NULL
                                                   LIMIT 1),0) >= a.price+COALESCE(a.tax_amount,0)-a.waived_amount - 0.005)
                              THEN 'paid'
                              WHEN EXISTS (SELECT 1 FROM plan_redemptions r WHERE r.appointment_id=a.id
                                           AND r.spa_id=a.spa_id AND r.reversed_at IS NULL)
                                   AND COALESCE(a.tax_amount,0)=0 THEN 'prepaid'
                              WHEN COALESCE(pay.paid_amount,0) > 0 OR EXISTS (
                                   SELECT 1 FROM plan_redemptions r WHERE r.appointment_id=a.id
                                   AND r.spa_id=a.spa_id AND r.reversed_at IS NULL) THEN 'partial'
                              ELSE 'pending' END AS payment_status,
                         (SELECT r.unit FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id
                           AND r.reversed_at IS NULL ORDER BY r.created_at DESC,r.id DESC LIMIT 1) AS plan_unit,
                         mp.id AS membership_id, mp.plan_type AS membership_unit, mp.balance AS membership_left
                 FROM appointments a JOIN customers c ON c.id=a.customer_id
                 JOIN services s ON s.id=a.service_id JOIN therapists t ON t.id=a.therapist_id
                 LEFT JOIN LATERAL (
                   -- the membership for messages: the one this visit used, else the customer's usable one with most left
                   SELECT p.id, p.plan_type, p.balance FROM customer_plans p
                   WHERE p.spa_id=a.spa_id AND p.customer_id=a.customer_id AND p.paid_at IS NOT NULL
                     AND (p.expires_on IS NULL OR p.expires_on >= CURRENT_DATE)
                   ORDER BY (p.id = (SELECT r.plan_id FROM plan_redemptions r WHERE r.appointment_id=a.id
                                     AND r.spa_id=a.spa_id AND r.reversed_at IS NULL
                                     ORDER BY r.created_at DESC, r.id DESC LIMIT 1)) DESC NULLS LAST,
                            (p.balance > 0) DESC, p.balance DESC, p.id DESC LIMIT 1
                 ) mp ON TRUE
                 LEFT JOIN LATERAL (
                   SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                                  WHERE rf.payment_id=p.id AND rf.spa_id=p.spa_id),0)) AS paid_amount
                   FROM payments p WHERE p.appointment_id=a.id AND p.spa_id=a.spa_id
                 ) pay ON TRUE WHERE a.spa_id=%s"""
        args = [u["spa"]]
        cond = ""
        if date_from or date_to:
            if not (date_from and date_to) or date_to < date_from:
                raise HTTPException(422, "give a valid from and to date range")
            if (date_to - date_from).days > 366:
                raise HTTPException(422, "at most one year at a time")
            cond += " AND a.start_at >= %s AND a.start_at < %s"
            args += [date_from, date_to + dt.timedelta(days=1)]
        elif date:
            cond += " AND a.start_at >= %s AND a.start_at < %s"
            args += [date, date + dt.timedelta(days=1)]
        if id:  # one appointment by number (the edit page), whatever its date
            cond += " AND a.id=%s"; args.append(id)
        if therapist_id:
            cond += " AND a.therapist_id=%s"; args.append(therapist_id)
        if status:
            cond += " AND a.status=%s"; args.append(status)
        if q and q.strip():
            like, digits = search_terms(q)
            cond += (" AND (c.name ILIKE %s OR s.name ILIKE %s OR t.name ILIKE %s"
                     " OR (%s <> '' AND regexp_replace(c.phone, '\\D', '', 'g') LIKE %s))")
            args += [like, like, like, digits, "%" + digits + "%"]
        if response is not None:
            response.headers["X-Total-Count"] = str(db.one(
                """SELECT count(*) AS n FROM appointments a JOIN customers c ON c.id=a.customer_id
                   JOIN services s ON s.id=a.service_id JOIN therapists t ON t.id=a.therapist_id
                   WHERE a.spa_id=%s""" + cond, args)["n"])
        order = " ORDER BY a.start_at DESC, a.id DESC" if newest_first else " ORDER BY a.start_at, a.id"
        return db.all(sql + cond + order + " LIMIT %s OFFSET %s", [*args, limit, offset])

    @router.post("/api/appointments", status_code=201)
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
                                            partial=b.plan_partial, by=u["id"], plan_id=b.plan_id)

                if b.complete_now:
                    t.run("UPDATE appointments SET status='completed', updated_at=now() WHERE id=%s", (aid,))

                payment = None
                if b.collect_amount is not None:
                    due = payment_due(t, a, u["spa"])
                    if float(b.collect_amount) - due > 0.005:
                        raise HTTPException(409, f"Payment exceeds the outstanding balance of {currency.sym()}{due:.2f}")
                    pid = t.insert("""INSERT INTO payments(spa_id,appointment_id,customer_id,amount,method,received_by)
                                      VALUES(%s,%s,%s,%s,%s,%s)""",
                                   (u["spa"], aid, b.customer_id, b.collect_amount, b.collect_method, u["id"]))
                    payment = {"id": pid, "receipt_number": f"SP-{pid:06d}",
                               "balance_due": round(due - float(b.collect_amount), 2)}
                if b.complete_now and t.one("SELECT start_at::date >= CURRENT_DATE AS live FROM appointments WHERE id=%s", (aid,))["live"]:
                    # a visit happening now is settled at checkout; only old records may be saved with money still due
                    left = payment_due(t, a, u["spa"])
                    if left > 0.005:
                        raise HTTPException(409, f"{currency.sym()}{left:.2f} is still due. Collect it to save the visit "
                                                 "as completed, or book it and complete it from the appointment")
                return {"id": aid, "plan_deduction": deduction, "membership_id": package_id, "payment": payment}
        except (pgerr.ExclusionViolation, pgerr.DeadlockDetected):
            raise HTTPException(409, SLOT_TAKEN)

    @router.put("/api/appointments/{aid}")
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
            if b.customer_id != a["customer_id"] and float(collected) > 0.005:
                raise HTTPException(409, "Payment has been collected from this customer; refund it before moving the appointment to another customer")
            apply_tax = bool(a.get("tax_applied")) if b.apply_tax is None else b.apply_tax
            if b.apply_tax is False and b.tax_rate not in (None, Decimal("0")):
                raise HTTPException(422, "A tax rate cannot be supplied when apply_tax=false")
            if b.apply_tax is None and b.tax_rate not in (None, Decimal("0")) and not a.get("tax_applied"):
                raise HTTPException(422, "Set apply_tax=true to enable appointment tax")
            tax_rate = (Decimal(str(a.get("tax_rate") or 0)) if b.tax_rate is None else b.tax_rate) if apply_tax else Decimal("0")
            tax_amount = (Decimal(str(price)) * tax_rate / Decimal("100")).quantize(Decimal("0.01"), ROUND_HALF_UP) if apply_tax else Decimal("0.00")
            if float(collected) - (float(price) + float(tax_amount)) > 0.005:
                raise HTTPException(409, "Refund the excess payment before reducing this appointment total")
            try:
                t.run("""UPDATE appointments SET customer_id=%s,therapist_id=%s,service_id=%s,start_at=%s,
                         duration_min=%s,price=%s,notes=%s,discount=%s,discount_type=%s,discount_value=%s,
                         tax_applied=%s,tax_rate=%s,tax_amount=%s,pay_method=COALESCE(%s,pay_method),updated_at=now() WHERE id=%s""",
                      (b.customer_id, th["id"], sv["id"], start, minutes, price, b.notes, off, dtype, dval,
                       apply_tax, tax_rate if apply_tax else Decimal("0"), tax_amount, b.pay_method, aid))
            except (pgerr.ExclusionViolation, pgerr.DeadlockDetected):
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
                "balance_due": round(float(a["price"]) + float(a.get("tax_amount") or 0) - covered, 2) if covered is not None
                               else round(float(a.get("tax_amount") or 0), 2),
                "remaining_balance": round(float(plan["balance"]) - amount, 2)}

    def reverse_plan(t, aid: int, spa: int) -> None:
        r = t.one("""SELECT * FROM plan_redemptions WHERE appointment_id=%s AND spa_id=%s AND reversed_at IS NULL FOR UPDATE""",
                  (aid, spa))
        if r:
            t.run("UPDATE customer_plans SET balance=balance+%s WHERE id=%s", (r["amount"], r["plan_id"]))
            t.run("UPDATE plan_redemptions SET reversed_at=now() WHERE id=%s", (r["id"],))

    @router.delete("/api/appointments/{aid}/plan", status_code=204)
    def drop_plan(aid: int, u=Depends(member)):
        """Undo a membership deduction: the balance goes back and the appointment is unpaid again."""
        with db.tx() as t:
            if not t.one("SELECT 1 FROM appointments WHERE id=%s AND spa_id=%s FOR UPDATE", (aid, u["spa"])):
                raise HTTPException(404, "Appointment not found")
            reverse_plan(t, aid, u["spa"])

    @router.post("/api/appointments/{aid}/plan")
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

    @router.patch("/api/appointments/{aid}/status")
    def set_status(aid: int, b: StatusIn, u=Depends(member)):
        try:
            with db.tx() as t:
                a = t.one("SELECT * FROM appointments WHERE id=%s AND spa_id=%s FOR UPDATE", (aid, u["spa"]))
                if not a:
                    raise HTTPException(404, "Appointment not found")
                if a["status"] == b.status:
                    return {"id": aid, "status": b.status, "plan_deduction": None, "payment": None, "waived": None}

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
                    # and a write-off made at checkout is undone: it is decided again at the next checkout
                    t.run("""UPDATE appointments SET waived_amount=0, waived_reason=NULL, waived_by=NULL, waived_at=NULL
                             WHERE id=%s""", (aid,))
                elif b.status == "completed" and b.plan_type and not held:
                    deduction = deduct_plan(t, a, b.plan_type, b.deduct_amount, u["spa"], False, b.partial, u["id"], b.plan_id)
                if b.status != "completed" and (b.collect_amount is not None or b.waive_amount is not None):
                    raise HTTPException(422, "Payments and write-offs are only taken when completing an appointment")
                payment = None
                # checkout: membership first (above), then money for the rest, then any write-off of what is left
                if b.collect_amount is not None:
                    if not b.collect_method:
                        raise HTTPException(422, "Choose a payment method")
                    due = payment_due(t, a, u["spa"])
                    if float(b.collect_amount) - due > 0.005:
                        raise HTTPException(409, f"Payment exceeds the outstanding balance of {currency.sym()}{due:.2f}")
                    pid = t.insert("""INSERT INTO payments(spa_id,appointment_id,customer_id,amount,method,received_by)
                                      VALUES(%s,%s,%s,%s,%s,%s)""",
                                   (u["spa"], aid, a["customer_id"], b.collect_amount, b.collect_method, u["id"]))
                    payment = {"id": pid, "receipt_number": f"SP-{pid:06d}",
                               "balance_due": round(due - float(b.collect_amount), 2)}
                waived = None
                if b.waive_amount is not None:
                    reason = (b.waive_reason or "").strip()
                    if len(reason) < 2:
                        raise HTTPException(422, "Give a reason for the write-off")
                    due = payment_due(t, a, u["spa"])
                    if float(b.waive_amount) - due > 0.005:
                        raise HTTPException(409, f"Only {currency.sym()}{due:.2f} is still due; the write-off cannot be more")
                    t.run("""UPDATE appointments SET waived_amount=waived_amount+%s, waived_reason=%s, waived_by=%s,
                             waived_at=now() WHERE id=%s""", (b.waive_amount, reason, u["id"], aid))
                    waived = round(float(b.waive_amount), 2)
                if b.status == "completed":
                    # no "pay later" at completion: what the membership does not cover is collected or written off
                    left = payment_due(t, t.one("SELECT * FROM appointments WHERE id=%s", (aid,)), u["spa"])
                    if left > 0.005:
                        raise HTTPException(409, f"{currency.sym()}{left:.2f} is still due. Collect it (cash, UPI, card…) "
                                                 "or write it off to complete the appointment")
                t.run("UPDATE appointments SET status=%s, updated_at=now() WHERE id=%s", (b.status, aid))
        except (pgerr.ExclusionViolation, pgerr.DeadlockDetected):
            raise HTTPException(409, SLOT_TAKEN)
        return {"id": aid, "status": b.status, "plan_deduction": deduction, "payment": payment, "waived": waived}

    ctx.insert_appointment = insert_appointment
    return router

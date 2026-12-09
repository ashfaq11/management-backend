"""customers routes."""
import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg import errors as pgerr

from ..schemas import (
    CustomerIn,
    CustomerPastVisitIn,
    PastPlanIn,
    PastSession,
    search_terms,
)


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    member = ctx.member

    PHONE_TAKEN = "A customer with this phone already exists"

    def insert_customer(t, b: CustomerIn, management: int) -> int:
        try:
            return t.insert("""INSERT INTO customers(name,phone,email,gender,dob,address,notes,preferred_payment_method,management_id)
                               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (b.name.strip(), b.phone.strip(), b.email, b.gender, b.dob, b.address, b.notes,
                             b.preferred_payment_method, management))
        except pgerr.UniqueViolation:
            raise HTTPException(409, PHONE_TAKEN)

    @router.get("/api/customers")
    def customers(q: str = "", u=Depends(member)):
        like, digits = search_terms(q)
        return db.all("""SELECT * FROM customers WHERE management_id=%s AND (name ILIKE %s OR phone ILIKE %s OR (%s <> '' AND regexp_replace(phone,'\\D','','g') LIKE %s))
                         ORDER BY lower(name) LIMIT 200""", (u["management"], like, like, digits, "%" + digits + "%"))

    @router.post("/api/customers", status_code=201)
    def add_customer(b: CustomerIn, u=Depends(member)):
        with db.tx() as t:
            return {"id": insert_customer(t, b, u["management"])}

    @router.get("/api/customers/page")
    def customer_page(q: str = "", page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
                      u=Depends(member)):
        like, digits = search_terms(q)
        total = db.one("""SELECT COUNT(*) AS n FROM customers
                          WHERE management_id=%s AND (name ILIKE %s OR phone ILIKE %s OR (%s <> '' AND regexp_replace(phone,'\\D','','g') LIKE %s))""",
                       (u["management"], like, like, digits, "%" + digits + "%"))["n"]
        items = db.all("""SELECT c.*, m.hours_left, m.rupees_left FROM customers c LEFT JOIN LATERAL (
                            SELECT SUM(balance) FILTER (WHERE plan_type='hours') AS hours_left,
                                   SUM(balance) FILTER (WHERE plan_type='rupees') AS rupees_left
                            FROM customer_plans p WHERE p.customer_id=c.id AND p.management_id=c.management_id AND p.balance > 0
                              AND (p.expires_on IS NULL OR p.expires_on >= CURRENT_DATE)) m ON true
                          WHERE c.management_id=%s AND (name ILIKE %s OR phone ILIKE %s OR (%s <> '' AND regexp_replace(phone,'\\D','','g') LIKE %s))
                          ORDER BY lower(name), id LIMIT %s OFFSET %s""",
                       (u["management"], like, like, digits, "%" + digits + "%", page_size, (page - 1) * page_size))
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    @router.get("/api/customers/{cid}")
    def customer(cid: int, u=Depends(member)):
        c = db.one("SELECT * FROM customers WHERE id=%s AND management_id=%s", (cid, u["management"]))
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
                   WHERE x.appointment_id=a.id AND x.management_id=a.management_id
                   ORDER BY x.created_at DESC, x.id DESC LIMIT 1
               ) r ON TRUE
               LEFT JOIN customer_plans p ON p.id=r.plan_id
               LEFT JOIN LATERAL (
                   SELECT SUM(pm.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                                  WHERE rf.payment_id=pm.id AND rf.management_id=pm.management_id),0)) AS paid_amount
                   FROM payments pm WHERE pm.appointment_id=a.id AND pm.management_id=a.management_id
               ) pay ON TRUE
               WHERE a.customer_id=%s AND a.management_id=%s ORDER BY a.start_at DESC""", (cid, u["management"]))
        # earlier visits entered as usage notes (old records, no therapist) appear in the visit history too
        old = db.all("""SELECT -x.id AS id, x.used_on::timestamp AS start_at, COALESCE(x.note, 'Earlier visit') AS service,
                               '—' AS therapist, CASE WHEN p.plan_type='hours' THEN (x.amount*60)::int ELSE NULL END AS duration_min,
                               0 AS price, 'completed' AS status, p.name AS plan_name, x.amount AS plan_deducted,
                               p.plan_type AS plan_unit, NULL AS plan_reversed_at, 0 AS paid_amount, 0 AS balance_due,
                               'prepaid' AS payment_status, true AS old_record
                        FROM plan_past_usage x JOIN customer_plans p ON p.id=x.plan_id
                        WHERE p.customer_id=%s AND x.management_id=%s""", (cid, u["management"]))
        if old:
            c["appointments"] = sorted(c["appointments"] + old, key=lambda r: str(r["start_at"]), reverse=True)
        c["plans"] = db.all(
            """SELECT p.*, COALESCE((SELECT SUM(r.amount) FROM plan_redemptions r
                                      WHERE r.plan_id=p.id AND r.reversed_at IS NULL),0) AS used_amount,
                      COALESCE((SELECT json_agg(json_build_object('id',x.id,'amount',x.amount,'price_paid',x.price_paid,
                                                                  'created_at',x.created_at) ORDER BY x.id)
                                FROM plan_topups x WHERE x.plan_id=p.id AND x.paid_at IS NULL),'[]'::json) AS pending_topups
               FROM customer_plans p WHERE p.customer_id=%s AND p.management_id=%s
               ORDER BY p.created_at DESC, p.id DESC""", (cid, u["management"]))
        c["payments"] = db.all(
             """SELECT p.id, p.appointment_id, p.pos_sale_id, ps.invoice_number, p.amount, p.method, p.reference, p.note, p.received_at,
                       COALESCE(r.amount,0) AS refunded_amount, p.amount-COALESCE(r.amount,0) AS net_amount
                FROM payments p LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.management_id=p.management_id
                LEFT JOIN LATERAL (
                    SELECT SUM(amount) AS amount FROM payment_refunds WHERE payment_id=p.id AND management_id=p.management_id
                ) r ON TRUE
                WHERE p.customer_id=%s AND p.management_id=%s ORDER BY p.received_at DESC, p.id DESC""", (cid, u["management"]))
        # money paid for memberships (bought / old records) -- shown with the visit payments
        c["plan_payments"] = db.all(
            """SELECT * FROM (SELECT id, name, plan_type, purchased_amount, price_paid, payment_method, paid_at, created_at,
                      imported, 'plan' AS receipt_kind, NULL::text AS note, NULL::bigint AS plan_id
               FROM customer_plans WHERE customer_id=%s AND management_id=%s AND (COALESCE(price_paid,0) > 0 OR paid_at IS NOT NULL)
               UNION ALL
               SELECT x.id, 'Top-up · ' || p.name AS name, p.plan_type, x.amount AS purchased_amount,
                      x.price_paid, x.payment_method, x.paid_at, x.created_at, false AS imported,
                      'topup' AS receipt_kind, x.note, p.id AS plan_id
               FROM plan_topups x JOIN customer_plans p ON p.id=x.plan_id AND p.management_id=x.management_id
               WHERE p.customer_id=%s AND x.management_id=%s AND (COALESCE(x.price_paid,0) > 0 OR x.paid_at IS NOT NULL)
               ) m ORDER BY COALESCE(paid_at, created_at) DESC, id DESC""",
            (cid, u["management"], cid, u["management"]))
        return c

    def record_past_visit(t, cid: int, pid: int, unit: str, x: "PastSession", u):
        """An earlier visit on a membership. With therapist and service it becomes a real completed appointment
        (shows in the visit history and therapist reports) paid from the membership; otherwise a usage note."""
        if x.used_on > dt.date.today():
            raise HTTPException(422, "A visit date cannot be in the future")
        note = (x.note or "").strip() or None
        if not (x.therapist_id and x.service_id):
            t.run("INSERT INTO plan_past_usage(plan_id,management_id,used_on,amount,note) VALUES(%s,%s,%s,%s,%s)",
                  (pid, u["management"], x.used_on, x.amount, note))
            return
        th = t.one("SELECT id FROM therapists WHERE id=%s AND management_id=%s", (x.therapist_id, u["management"]))
        sv = t.one("SELECT * FROM services WHERE id=%s AND management_id=%s", (x.service_id, u["management"]))
        if not th or not sv:
            raise HTTPException(404, "Therapist or service not found")
        minutes = int(round(x.amount * 60)) if unit == "hours" else int(sv["duration_min"])
        start = dt.datetime.combine(x.used_on, dt.time.fromisoformat(x.time or "10:00"))
        try:
            aid = t.insert("""INSERT INTO appointments(customer_id,therapist_id,service_id,start_at,duration_min,price,notes,
                                                       management_id,status)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'completed')""",
                           (cid, th["id"], sv["id"], start, max(minutes, 5), sv["price"],
                            ("Old records" + (f" · {note}" if note else "")), u["management"]))
        except Exception as e:  # noqa: BLE001 -- the therapist-overlap rule
            if "overlap" in str(e).lower() or "exclu" in str(e).lower():
                raise HTTPException(409, f"{x.used_on} {start:%H:%M}: the therapist already has a visit then; pick another time")
            raise
        t.insert("""INSERT INTO plan_redemptions(plan_id,appointment_id,management_id,amount,unit,at_booking,created_by)
                    VALUES(%s,%s,%s,%s,%s,false,%s)""", (pid, aid, u["management"], x.amount, unit, u["id"]))

    @router.post("/api/customers/{cid}/past-visits", status_code=201)
    def add_customer_past_visits(cid: int, visits: list[CustomerPastVisitIn], u=Depends(admin)):
        """Add multiple general completed visits to customer history in one transaction; no membership is changed."""
        if not visits:
            raise HTTPException(422, "Add at least one past visit")
        if len(visits) > 100:
            raise HTTPException(422, "Add at most 100 past visits at a time")
        ids: list[int] = []
        try:
            with db.tx() as t:
                if not t.one("SELECT 1 FROM customers WHERE id=%s AND management_id=%s FOR UPDATE", (cid, u["management"])):
                    raise HTTPException(404, "Customer not found")
                for x in visits:
                    if x.on_date > dt.date.today():
                        raise HTTPException(422, "A past visit cannot be dated in the future")
                    th = t.one("SELECT id FROM therapists WHERE id=%s AND management_id=%s", (x.therapist_id, u["management"]))
                    sv = t.one("SELECT * FROM services WHERE id=%s AND management_id=%s", (x.service_id, u["management"]))
                    if not th or not sv:
                        raise HTTPException(404, "Therapist or service not found for this business")
                    start = dt.datetime.combine(x.on_date, x.time)
                    minutes = x.duration_min or int(sv["duration_min"])
                    price = sv["price"] if x.price is None else x.price
                    note = (x.notes or "").strip() or "Past visit"
                    ids.append(t.insert(
                        """INSERT INTO appointments(customer_id,therapist_id,service_id,start_at,duration_min,price,notes,management_id,status)
                           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'completed')""",
                        (cid, th["id"], sv["id"], start, minutes, price, note, u["management"])))
        except pgerr.ExclusionViolation:
            raise HTTPException(409, "One of these past visits overlaps another appointment for the therapist. No visits were saved.")
        return {"created": len(ids), "appointment_ids": ids}

    @router.post("/api/customers/{cid}/plans/import", status_code=201)
    def import_plan(cid: int, b: PastPlanIn, u=Depends(admin)):
        with db.tx() as t:
            if not t.one("SELECT 1 FROM customers WHERE id=%s AND management_id=%s", (cid, u["management"])):
                raise HTTPException(404, "Customer not found")
            name, ptype, total, price, exp = b.name, b.plan_type, b.purchased_amount, b.price_paid, b.expires_on
            if b.package_id:
                k = t.one("SELECT * FROM plan_packages WHERE id=%s AND management_id=%s", (b.package_id, u["management"]))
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
            pid = t.insert("""INSERT INTO customer_plans(customer_id,management_id,name,plan_type,purchased_amount,balance,expires_on,
                                  notes,created_at,price_paid,paid_at,payment_method,package_id,imported)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true)""",
                           (cid, u["management"], name.strip(), ptype, total, round(total - used, 2), exp, "Entered from old records",
                            b.purchased_on, price, b.purchased_on if b.payment_method else None, b.payment_method,
                            b.package_id))
            if b.used_before:
                t.run("INSERT INTO plan_past_usage(plan_id,management_id,used_on,amount,note) VALUES(%s,%s,%s,%s,%s)",
                      (pid, u["management"], b.purchased_on, b.used_before, "Used before entry (no dates)"))
            for x in b.sessions:
                record_past_visit(t, cid, pid, ptype, x, u)
            return {"id": pid, "balance": round(total - used, 2)}

    @router.post("/api/customers/{cid}/plans/{pid}/past-sessions", status_code=201)
    def add_past_sessions(cid: int, pid: int, b: list[PastSession], u=Depends(admin)):
        """Earlier visits on an existing membership (taken before the app): each one lowers the balance."""
        with db.tx() as t:
            p = t.one("SELECT * FROM customer_plans WHERE id=%s AND customer_id=%s AND management_id=%s FOR UPDATE",
                      (pid, cid, u["management"]))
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

    @router.get("/api/customers/{cid}/plan-history")
    def plan_history(cid: int, u=Depends(member)):
        """Every membership deduction for a customer, newest first."""
        return db.all("""SELECT r.id, r.created_at, p.name AS plan, s.name AS service, a.start_at, r.amount, r.unit,
                                r.covered, r.reversed_at, us.username AS done_by
                         FROM plan_redemptions r JOIN customer_plans p ON p.id=r.plan_id
                         JOIN appointments a ON a.id=r.appointment_id JOIN services s ON s.id=a.service_id
                         LEFT JOIN users us ON us.id=r.created_by
                         WHERE p.customer_id=%s AND r.management_id=%s
                         UNION ALL
                         SELECT -x.id, x.used_on::timestamptz, p.name, COALESCE(x.note, 'Earlier session'), x.used_on::timestamp,
                                x.amount, p.plan_type, NULL, NULL, 'old records'
                         FROM plan_past_usage x JOIN customer_plans p ON p.id=x.plan_id
                         WHERE p.customer_id=%s AND x.management_id=%s
                         ORDER BY 2 DESC, 1 DESC""", (cid, u["management"], cid, u["management"]))

    @router.put("/api/customers/{cid}")
    def edit_customer(cid: int, b: CustomerIn, u=Depends(member)):
        try:
            n = db.run("""UPDATE customers SET name=%s,phone=%s,email=%s,gender=%s,dob=%s,address=%s,notes=%s,
                          preferred_payment_method=%s,updated_at=now() WHERE id=%s AND management_id=%s""",
                       (b.name.strip(), b.phone.strip(), b.email, b.gender, b.dob, b.address, b.notes,
                        b.preferred_payment_method, cid, u["management"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, PHONE_TAKEN)
        if not n:
            raise HTTPException(404, "Customer not found")
        return {"id": cid}

    ctx.insert_customer = insert_customer
    return router

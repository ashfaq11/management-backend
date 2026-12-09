"""plans routes."""
import datetime as dt

from fastapi import APIRouter, Depends, HTTPException
from psycopg import errors as pgerr

from ..schemas import (
    AssignPlanIn,
    CustomerPlanIn,
    CustomerPlanUpdate,
    PaidIn,
    PlanPackageIn,
    PlanTopUp,
    assign_package,
    need_method,
    paid_for,
)


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    member = ctx.member

    @router.post("/api/customers/{cid}/plans", status_code=201)
    def add_customer_plan(cid: int, b: CustomerPlanIn, u=Depends(admin)):
        raise HTTPException(403, "Custom plans are switched off. Assign a membership plan from the list.")
        with db.tx() as t:
            if not t.one("SELECT 1 FROM customers WHERE id=%s AND management_id=%s FOR UPDATE", (cid, u["management"])):
                raise HTTPException(404, "Customer not found")
            pid = t.insert(
                """INSERT INTO customer_plans(customer_id,management_id,name,plan_type,purchased_amount,balance,expires_on,notes,
                                               price_paid,paid_at,payment_method)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s)""",
                (cid, u["management"], b.name.strip(), b.plan_type, b.amount, b.amount, b.expires_on, b.notes,
                 paid_for(b.plan_type, b.amount, b.price_paid), b.paid, need_method(b.paid, b.payment_method)))
        return {"id": pid, "balance": b.amount, "plan_type": b.plan_type}

    @router.delete("/api/customers/{cid}/plans/{pid}")
    def remove_customer_plan(cid: int, pid: int, u=Depends(admin)):
        """Removes a membership: unused ones are deleted, used ones are emptied and ended so history stays.
        Recorded in the audit log like every change."""
        with db.tx() as t:
            p = t.one("SELECT id FROM customer_plans WHERE id=%s AND customer_id=%s AND management_id=%s FOR UPDATE", (pid, cid, u["management"]))
            if not p:
                raise HTTPException(404, "Membership not found")
            if t.one("SELECT 1 FROM plan_redemptions WHERE plan_id=%s LIMIT 1", (pid,)):
                t.run("""UPDATE customer_plans SET balance=0, expires_on=LEAST(COALESCE(expires_on, CURRENT_DATE), CURRENT_DATE - 1),
                                notes=concat_ws(' ', notes, '[removed by ' || %s || ' on ' || CURRENT_DATE || ']') WHERE id=%s""",
                      (u.get("username") or str(u["id"]), pid))
                return {"removed": "ended"}
            t.run("DELETE FROM customer_plans WHERE id=%s", (pid,))
            return {"removed": "deleted"}

    @router.put("/api/customers/{cid}/plans/{pid}")
    def edit_customer_plan(cid: int, pid: int, b: CustomerPlanUpdate, u=Depends(admin)):
        """Rename a plan, change or clear its expiry, edit notes. Amounts change only through a top-up."""
        if b.purchased_on and b.purchased_on > dt.date.today():
            raise HTTPException(422, "The purchase date cannot be in the future")
        if not db.run("""UPDATE customer_plans SET name=%s, expires_on=%s, notes=%s, balance=COALESCE(%s, balance),
                                purchased_amount=GREATEST(purchased_amount, COALESCE(%s, 0)),
                                created_at=COALESCE(%s::date::timestamptz, created_at)
                         WHERE id=%s AND customer_id=%s AND management_id=%s""",
                      (b.name.strip(), b.expires_on, (b.notes or "").strip() or None, b.balance, b.balance,
                       b.purchased_on, pid, cid, u["management"])):
            raise HTTPException(404, "Plan not found")
        return {"id": pid}

    @router.post("/api/customers/{cid}/plans/assign", status_code=201)
    def assign_customer_plan(cid: int, b: AssignPlanIn, u=Depends(member)):
        """Staff and admins: give a customer a plan from the management's packages."""
        with db.tx() as t:
            if not t.one("SELECT 1 FROM customers WHERE id=%s AND management_id=%s FOR UPDATE", (cid, u["management"])):
                raise HTTPException(404, "Customer not found")
            pid = assign_package(t, cid, u["management"], b)
        return {"id": pid}

    @router.get("/api/plan-packages")
    def plan_packages(u=Depends(member)):
        return db.all("SELECT * FROM plan_packages WHERE management_id=%s ORDER BY NOT is_active, plan_type, price", (u["management"],))

    @router.post("/api/plan-packages", status_code=201)
    def add_plan_package(b: PlanPackageIn, u=Depends(admin)):
        try:
            return {"id": db.insert("""INSERT INTO plan_packages(management_id,name,plan_type,amount,price,validity_days,is_active)
                                       VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                                    (u["management"], b.name.strip(), b.plan_type, b.amount, b.price, b.validity_days, b.is_active))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A package with this name already exists")

    @router.put("/api/plan-packages/{kid}")
    def edit_plan_package(kid: int, b: PlanPackageIn, u=Depends(admin)):
        """Changes apply to future assignments only; plans already sold keep their terms."""
        try:
            n = db.run("""UPDATE plan_packages SET name=%s,plan_type=%s,amount=%s,price=%s,validity_days=%s,is_active=%s
                          WHERE id=%s AND management_id=%s""",
                       (b.name.strip(), b.plan_type, b.amount, b.price, b.validity_days, b.is_active, kid, u["management"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A package with this name already exists")
        if not n:
            raise HTTPException(404, "Plan package not found")
        return {"id": kid}

    @router.put("/api/customers/{cid}/plans/{pid}/paid")
    def set_plan_paid(cid: int, pid: int, b: PaidIn, u=Depends(member)):
        """Mark a plan's cost received (revenue counts it today) or back to pending."""
        if not db.run("""UPDATE customer_plans SET paid_at = CASE WHEN %s THEN COALESCE(paid_at, now()) END,
                                                  payment_method = %s
                         WHERE id=%s AND customer_id=%s AND management_id=%s""",
                      (b.paid, need_method(b.paid, b.payment_method), pid, cid, u["management"])):
            raise HTTPException(404, "Plan not found")
        return {"id": pid, "paid": b.paid}

    @router.put("/api/plan-topups/{tid}/paid")
    def set_topup_paid(tid: int, b: PaidIn, u=Depends(member)):
        if not db.run("""UPDATE plan_topups SET paid_at = CASE WHEN %s THEN COALESCE(paid_at, now()) END, payment_method=%s
                         WHERE id=%s AND management_id=%s""", (b.paid, need_method(b.paid, b.payment_method), tid, u["management"])):
            raise HTTPException(404, "Top-up not found")
        return {"id": tid, "paid": b.paid}

    @router.post("/api/customers/{cid}/plans/{pid}/topup", status_code=201)
    def top_up_plan(cid: int, pid: int, b: PlanTopUp, u=Depends(admin)):
        """Add hours or rupees to a plan: both the purchased amount and the balance grow."""
        with db.tx() as t:
            p = t.one("SELECT * FROM customer_plans WHERE id=%s AND customer_id=%s AND management_id=%s FOR UPDATE",
                      (pid, cid, u["management"]))
            if not p:
                raise HTTPException(404, "Plan not found")
            t.run("UPDATE customer_plans SET purchased_amount=purchased_amount+%s, balance=balance+%s WHERE id=%s",
                  (b.amount, b.amount, pid))
            topup_id = t.insert("""INSERT INTO plan_topups(plan_id,management_id,amount,note,created_by,price_paid,paid_at,payment_method)
                                  VALUES(%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s)""",
                               (pid, u["management"], b.amount, (b.note or "").strip() or None, u["id"],
                                paid_for(p["plan_type"], b.amount, b.price_paid), b.paid, need_method(b.paid, b.payment_method)))
        return {"id": pid, "topup_id": topup_id, "balance": round(float(p["balance"]) + b.amount, 2),
                "purchased_amount": round(float(p["purchased_amount"]) + b.amount, 2)}

    return router

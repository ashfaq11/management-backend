"""onboarding routes."""

from fastapi import APIRouter, Depends, HTTPException

from ..schemas import OnboardIn, assign_package, need_method, paid_for


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    insert_appointment = ctx.insert_appointment
    insert_customer = ctx.insert_customer
    member = ctx.member

    @router.post("/api/onboarding", status_code=201)
    def onboard(b: OnboardIn, u=Depends(member)):
        if b.plan and u["role"] not in ("admin", "superadmin"):
            raise HTTPException(403, "Only admins can add prepaid plans during onboarding")
        with db.tx() as t:  # customer, first appointment and optional plan either all commit or all roll back
            cid = insert_customer(t, b, u["management"])
            aid = None
            if b.first_appointment:
                aid = insert_appointment(t, b.first_appointment.model_copy(update={"customer_id": cid}), u["management"])
            pid = None
            if b.package:
                pid = assign_package(t, cid, u["management"], b.package)
            elif b.plan:
                raise HTTPException(403, "Custom plans are switched off. Assign a membership plan from the list.")
                pid = t.insert("""INSERT INTO customer_plans(customer_id,management_id,name,plan_type,purchased_amount,balance,expires_on,notes,price_paid,paid_at,payment_method)
                                  VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s)""",
                               (cid, u["management"], b.plan.name.strip(), b.plan.plan_type, b.plan.amount, b.plan.amount,
                                b.plan.expires_on, b.plan.notes, paid_for(b.plan.plan_type,b.plan.amount,b.plan.price_paid),
                                b.plan.paid, need_method(b.plan.paid, b.plan.payment_method)))
        return {"customer_id": cid, "appointment_id": aid, "plan_id": pid}

    return router

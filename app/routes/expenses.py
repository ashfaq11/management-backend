"""expenses routes."""
import datetime as dt
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import payroll
from ..schemas import ExpenseIn, RecurringExpenseIn, expenses_in


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    period = ctx.period

    @router.get("/api/expenses")
    def list_expenses(month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                      date_to: dt.date | None = Query(None, alias="to"), u=Depends(admin)):
        """The period's costs (one-off + regular as they fall due), totals by category, and the regular list."""
        lo, hi = period(month, date_from, date_to)
        rows = expenses_in(db, u["management"], lo, hi)
        cats: dict[str, Decimal] = {}
        for x in rows:
            cats[x["category"]] = cats.get(x["category"], Decimal(0)) + payroll.money(x["amount"])
        return {"from": lo.isoformat(), "to": (hi - dt.timedelta(days=1)).isoformat(), "lines": rows,
                "total": float(sum(cats.values(), Decimal(0))),
                "by_category": [{"category": k, "amount": float(v)} for k, v in sorted(cats.items(), key=lambda kv: -kv[1])],
                "regular": db.all("SELECT * FROM recurring_expenses WHERE management_id=%s ORDER BY ends_on NULLS FIRST, lower(name)",
                                  (u["management"],))}

    @router.post("/api/expenses", status_code=201)
    def add_expense(b: ExpenseIn, u=Depends(admin)):
        return {"id": db.insert("""INSERT INTO expenses(management_id,on_date,category,amount,note,created_by,payment_method)
                                   VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                                (u["management"], b.on_date, b.category.strip(), b.amount, (b.note or "").strip() or None, u["id"],
                                 b.payment_method))}

    @router.put("/api/expenses/{eid}")
    def edit_expense(eid: int, b: ExpenseIn, u=Depends(admin)):
        if not db.run("UPDATE expenses SET on_date=%s,category=%s,amount=%s,note=%s,payment_method=%s WHERE id=%s AND management_id=%s",
                      (b.on_date, b.category.strip(), b.amount, (b.note or "").strip() or None, b.payment_method, eid,
                       u["management"])):
            raise HTTPException(404, "Expense not found")
        return {"id": eid}

    @router.delete("/api/expenses/{eid}", status_code=204)
    def delete_expense(eid: int, u=Depends(admin)):
        if not db.run("DELETE FROM expenses WHERE id=%s AND management_id=%s", (eid, u["management"])):
            raise HTTPException(404, "Expense not found")

    def check_recurring(b: RecurringExpenseIn):
        if b.ends_on and b.ends_on < b.starts_on:
            raise HTTPException(422, "End date must not be before the start date")

    @router.post("/api/expenses/recurring", status_code=201)
    def add_recurring(b: RecurringExpenseIn, u=Depends(admin)):
        check_recurring(b)
        return {"id": db.insert("""INSERT INTO recurring_expenses(management_id,name,category,amount,day_of_month,starts_on,ends_on,notes,payment_method)
                                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                (u["management"], b.name.strip(), b.category.strip(), b.amount, b.day_of_month, b.starts_on,
                                 b.ends_on, (b.notes or "").strip() or None, b.payment_method))}

    @router.put("/api/expenses/recurring/{rid}")
    def edit_recurring(rid: int, b: RecurringExpenseIn, u=Depends(admin)):
        """Change a regular cost. To stop it, set ends_on: past months keep counting it."""
        check_recurring(b)
        if not db.run("""UPDATE recurring_expenses SET name=%s,category=%s,amount=%s,day_of_month=%s,starts_on=%s,
                         ends_on=%s,notes=%s,payment_method=%s WHERE id=%s AND management_id=%s""",
                      (b.name.strip(), b.category.strip(), b.amount, b.day_of_month, b.starts_on, b.ends_on,
                       (b.notes or "").strip() or None, b.payment_method, rid, u["management"])):
            raise HTTPException(404, "Regular expense not found")
        return {"id": rid}

    @router.delete("/api/expenses/recurring/{rid}", status_code=204)
    def delete_recurring(rid: int, u=Depends(admin)):
        """Remove a regular cost entirely (also from past months). Prefer an end date to stop it."""
        if not db.run("DELETE FROM recurring_expenses WHERE id=%s AND management_id=%s", (rid, u["management"])):
            raise HTTPException(404, "Regular expense not found")

    return router

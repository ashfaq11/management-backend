"""analytics routes."""
import datetime as dt
import io
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from .. import insights, payroll
from ..schemas import expenses_in


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    absences = ctx.absences
    admin = ctx.admin
    member = ctx.member
    period = ctx.period
    summary = ctx.summary

    def insight(kind, month, date_from, date_to, days, u):
        if kind not in insights.KINDS:
            raise HTTPException(404, "Unknown report")
        if kind == "memberships":  # every membership ever sold: no period needed (a month, if sent, is ignored)
            lo, hi = dt.date(2000, 1, 1), dt.date.today() + dt.timedelta(days=1)
        else:
            lo, hi = period(month, date_from, date_to)
        r = insights.run(db, kind, u["management"], lo, hi, days, expenses_in)
        if kind == "therapists" and month:
            # attendance and pay for the month, matched by therapist name (names are unique enough per management)
            att = {x["therapist"]: x for x in absences(month, u)["attendance"]}
            pay = {}
            for t in db.all("SELECT * FROM therapists WHERE management_id=%s", (u["management"],)):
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

    @router.post("/api/export/{ext}")
    def export_table(ext: Literal["pdf", "xlsx"], b: ExportIn, u=Depends(member)):
        """Any on-screen table as a branded PDF or Excel file (the page sends what it shows)."""
        name = payroll.file_name(u["management_name"], b.title, b.period or dt.date.today().isoformat())
        if ext == "pdf":
            return Response(payroll.table_pdf(u["management_name"], b.title, b.period, b.columns, b.rows), media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        wb = Workbook(); ws = wb.active; ws.title = b.title[:31]
        ws.append([u["management_name"]]); ws["A1"].font = Font(bold=True, size=14)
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

    @router.get("/api/reports/overview")
    def overview(month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                 date_to: dt.date | None = Query(None, alias="to"), u=Depends(admin)):
        """High-level counts only -- no customer or therapist names (those live in the detailed tabs)."""
        lo, hi = period(month, date_from, date_to)
        q = {"management": u["management"], "lo": lo, "hi": hi}
        b = db.one("""SELECT COUNT(*) total, COUNT(*) FILTER (WHERE status='completed') completed,
                             COUNT(*) FILTER (WHERE status='booked') booked, COUNT(*) FILTER (WHERE status='cancelled') cancelled,
                             COUNT(*) FILTER (WHERE status='no_show') no_show,
                             COALESCE(SUM(duration_min) FILTER (WHERE status='completed'),0)/60.0 hours,
                             COUNT(DISTINCT customer_id) FILTER (WHERE status='completed') customers
                      FROM appointments WHERE management_id=%(management)s AND start_at >= %(lo)s AND start_at < %(hi)s""", q)
        c = db.one("""WITH v AS (SELECT customer_id, MIN(start_at)::date first FROM appointments
                                 WHERE management_id=%(management)s AND status='completed' GROUP BY 1),
                           p AS (SELECT DISTINCT customer_id FROM appointments WHERE management_id=%(management)s AND status='completed'
                                 AND start_at >= %(lo)s AND start_at < %(hi)s)
                      SELECT COUNT(*) FILTER (WHERE v.first >= %(lo)s) new_visitors,
                             COUNT(*) FILTER (WHERE v.first < %(lo)s) AS returning_visitors
                      FROM p JOIN v USING (customer_id)""", q)
        c["signed_up"] = db.one("SELECT COUNT(*) n FROM customers WHERE management_id=%(management)s AND created_at >= %(lo)s AND created_at < %(hi)s", q)["n"]
        m = db.one("""SELECT COUNT(*) FILTER (WHERE created_at >= %(lo)s AND created_at < %(hi)s) sold,
                             COUNT(*) FILTER (WHERE balance > 0 AND (expires_on IS NULL OR expires_on >= CURRENT_DATE)) active,
                             COUNT(*) FILTER (WHERE balance > 0 AND expires_on BETWEEN CURRENT_DATE AND CURRENT_DATE + 7) expiring_week,
                             COUNT(*) FILTER (WHERE paid_at IS NULL AND balance > 0) unpaid
                      FROM customer_plans WHERE management_id=%(management)s""", q)
        m["hours_used"] = db.one("""SELECT COALESCE(SUM(amount),0) n FROM plan_redemptions WHERE management_id=%(management)s AND unit='hours'
                                    AND reversed_at IS NULL AND created_at >= %(lo)s AND created_at < %(hi)s""", q)["n"]
        pay = db.all("""SELECT method, COUNT(*) n, SUM(amount) amount FROM payments WHERE management_id=%(management)s
                        AND received_at >= %(lo)s AND received_at < %(hi)s GROUP BY 1 ORDER BY 3 DESC""", q)
        day = db.one("""SELECT to_char(start_at,'FMDay') d, COUNT(*) n FROM appointments WHERE management_id=%(management)s
                        AND status<>'cancelled' AND start_at >= %(lo)s AND start_at < %(hi)s GROUP BY 1 ORDER BY 2 DESC LIMIT 1""", q)
        hour = db.one("""SELECT EXTRACT(HOUR FROM start_at)::int h, COUNT(*) n FROM appointments WHERE management_id=%(management)s
                         AND status<>'cancelled' AND start_at >= %(lo)s AND start_at < %(hi)s GROUP BY 1 ORDER BY 2 DESC LIMIT 1""", q)
        svc = db.all("""SELECT s.name, COUNT(*) n, SUM(a.price) revenue FROM appointments a JOIN services s ON s.id=a.service_id
                        WHERE a.management_id=%(management)s AND a.status='completed' AND a.start_at >= %(lo)s AND a.start_at < %(hi)s
                        GROUP BY 1 ORDER BY 2 DESC""", q)
        staff = db.one("""SELECT COUNT(*) FILTER (WHERE is_active) active FROM therapists WHERE management_id=%(management)s""", q)
        return {"from": lo, "to": hi, "bookings": b, "customers": c, "memberships": m, "payments": pay,
                "busiest_day": day, "busiest_hour": hour, "services": svc, "therapists_active": staff["active"]}

    @router.get("/api/reports/insights/{kind}")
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
                           FROM appointments WHERE management_id=%s AND start_at >= %s AND start_at < %s""", (u["management"], lo, hi))
        sold = db.one("SELECT COUNT(*) AS n FROM customer_plans WHERE management_id=%s AND created_at >= %s AND created_at < %s",
                      (u["management"], lo, hi))["n"]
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

    @router.get("/api/reports/closing")
    def closing_json(day: Optional[dt.date] = None, month: Optional[str] = None, u=Depends(admin)):
        if not day and not month:
            day = dt.date.today()
        return closing(day, month, u)

    @router.get("/api/reports/closing/{ext}")
    def closing_file(ext: Literal["pdf", "xlsx"], day: Optional[dt.date] = None, month: Optional[str] = None, u=Depends(admin)):
        if not day and not month:
            day = dt.date.today()
        r = closing(day, month, u)
        name = payroll.file_name(u["management_name"], r["title"], str(day) if day else month)
        if ext == "pdf":
            vals = {str(x[0]).strip(): x[1] for x in r["rows"] if len(x) > 1}
            pick = [(k, vals[k]) for k in ("Total received", "Completed", "Service revenue", "Net profit", "Expenses") if k in vals]
            kp = [(k, (f"\u20b9{float(v):,.0f}" if isinstance(v, float) or k != "Completed" else str(v))) for k, v in pick][:4]
            body = payroll.table_pdf(u["management_name"], r["title"], r["period"], r["columns"], r["rows"], kpis=kp)
            return Response(body, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook(); ws = wb.active; ws.title = r["title"]
        ws.append([u["management_name"]]); ws["A1"].font = Font(bold=True, size=14)
        ws.append([f"{r['title']} · {r['period']} · generated {payroll.generated_at():%d %b %Y %H:%M} IST"]); ws.append([])
        for row in r["rows"]:
            ws.append(row)
            if row[1] == "":
                ws.cell(ws.max_row, 1).font = Font(bold=True)
        ws.column_dimensions["A"].width = 34; ws.column_dimensions["B"].width = 16
        out = io.BytesIO(); wb.save(out)
        return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    @router.get("/api/reports/insights/{kind}/pdf")
    def insight_pdf(kind: str, month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                    date_to: dt.date | None = Query(None, alias="to"), days: int = Query(30, ge=1, le=365), u=Depends(admin)):
        r = insight(kind, month, date_from, date_to, days, u)
        pdf = payroll.table_pdf(u["management_name"], r["title"], f"{r['from']} to {r['to']}", r["columns"], r["rows"], r.get("total"))
        name = payroll.file_name(u["management_name"], r["title"], month or f"{r['from']}_to_{r['to']}")
        return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @router.get("/api/reports/insights/{kind}/xlsx")
    def insight_xlsx(kind: str, month: str | None = Query(None), date_from: dt.date | None = Query(None, alias="from"),
                     date_to: dt.date | None = Query(None, alias="to"), days: int = Query(30, ge=1, le=365), u=Depends(admin)):
        r = insight(kind, month, date_from, date_to, days, u)
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        wb = Workbook(); ws = wb.active; ws.title = r["title"][:31]
        ws.append([u["management_name"]]); ws["A1"].font = Font(bold=True, size=14)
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
        name = payroll.file_name(u["management_name"], r["title"], month or f"{r['from']}_to_{r['to']}")
        return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    return router

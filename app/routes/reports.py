"""reports routes."""
import csv
import datetime as dt
import io
import re
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .. import payroll
from ..schemas import MONTH, expenses_in


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin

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

    @router.get("/api/reports/shifts")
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

    @router.get("/api/reports/summary")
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
        lines = db.all(f"""SELECT a.id, a.start_at, a.duration_min, a.price, a.discount, c.name AS customer, s.name AS service,
                                  t.id AS therapist_id, t.name AS therapist,
                                  COALESCE((SELECT string_agg(DISTINCT p.method, ',') FROM payments p
                                            WHERE p.appointment_id=a.id AND p.spa_id=a.spa_id
                                              AND p.amount > COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                                                       WHERE rf.payment_id=p.id AND rf.spa_id=p.spa_id),0)),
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
                         AS amount, COALESCE(p.price_paid,0) AS price_paid, p.payment_method,
                       EXISTS (SELECT 1 FROM pos_sale_items i WHERE i.customer_plan_id=p.id AND i.spa_id=p.spa_id) AS via_pos
                FROM customer_plans p JOIN customers c ON c.id=p.customer_id
                WHERE p.spa_id=%s AND p.paid_at >= %s AND p.paid_at < %s{cust}
                UNION ALL
                SELECT 'topup', x.paid_at, c.name, p.name, p.plan_type, x.amount, COALESCE(x.price_paid,0), x.payment_method, FALSE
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
        # Money in by payment method, on the day it moved, as the daily settlement counts it: payments received in the
        # period less refunds issued in the period (by the refunded payment's method). Appointment payments are
        # "services" (POS-settled visits included), other POS tenders are "pos", plans sold outside POS are "plans".
        methods: dict[str, dict] = {}

        def bump(m, key, v):
            row = methods.setdefault(m or "other", {"method": m or "other", "services": 0.0, "pos": 0.0,
                                                     "plans": 0.0, "expenses": 0.0})
            row[key] += float(v or 0)
        pay_filter, pay_args = "", []
        if customer_id is not None:
            pay_filter += " AND p.customer_id=%s"; pay_args.append(customer_id)
        for col, val in (("therapist_id", therapist_id), ("service_id", service_id)):
            if val is not None:
                pay_filter += f" AND a.{col}=%s"; pay_args.append(val)
        for sign, sql in ((1, """SELECT p.method, p.appointment_id IS NOT NULL AS visit, SUM(p.amount) AS v
                                 FROM payments p LEFT JOIN appointments a ON a.id=p.appointment_id AND a.spa_id=p.spa_id
                                 WHERE p.spa_id=%s AND p.received_at >= %s AND p.received_at < %s{f} GROUP BY 1,2"""),
                          (-1, """SELECT p.method, p.appointment_id IS NOT NULL AS visit, SUM(r.amount) AS v
                                  FROM payment_refunds r JOIN payments p ON p.id=r.payment_id AND p.spa_id=r.spa_id
                                  LEFT JOIN appointments a ON a.id=p.appointment_id AND a.spa_id=p.spa_id
                                  WHERE r.spa_id=%s AND r.refunded_at >= %s AND r.refunded_at < %s{f} GROUP BY 1,2""")):
            for r in db.all(sql.format(f=pay_filter), (u["spa"], lo, hi, *pay_args)):
                if r["visit"] or (therapist_id is None and service_id is None):
                    bump(r["method"], "services" if r["visit"] else "pos", sign * float(r["v"] or 0))
        for x in plan_rows:
            if not x["via_pos"]:  # a membership sold on a POS invoice is already in that invoice's payments
                bump(x["payment_method"], "plans", x["price_paid"])
        # a partly covered visit counts only the part the plan paid; the rest was paid in money
        by_plan = db.one(f"""SELECT COALESCE(SUM(COALESCE(r.covered, a.price)),0) AS v FROM appointments a
                              JOIN plan_redemptions r ON r.appointment_id=a.id AND r.spa_id=a.spa_id AND r.reversed_at IS NULL
                              WHERE a.status='completed' AND a.start_at >= %s AND a.start_at < %s{who}""", args)["v"]
        paid_by_plan = payroll.money(by_plan)
        # amounts written off at checkout were billed but will never be paid
        waived = payroll.money(db.one(f"""SELECT COALESCE(SUM(a.waived_amount),0) AS v FROM appointments a
                                          WHERE a.status='completed' AND a.start_at >= %s AND a.start_at < %s{who}""", args)["v"])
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
        by_method = sorted(({**{k: round(v, 2) if isinstance(v, float) else v for k, v in m.items()},
                             "net": round(m["services"] + m["pos"] + m["plans"] - m["expenses"], 2)} for m in methods.values()),
                           key=lambda m: -(m["services"] + m["pos"] + m["plans"]))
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
                "waived": float(waived),
                "billed": float(rev) - float(paid_by_plan) - float(waived) + float(plan_sales) + float(pos_totals["retail_sales"]) + float(pos_totals["pos_tax"]) + float(pos_totals["tips"]),
                "collected": round(sum(m["services"] + m["pos"] + m["plans"] for m in by_method), 2), "plan_lines": plan_rows,
                "payroll": None if pay is None else float(pay),
                "expenses": float(exp_total), "expense_lines": exp_rows, "by_method": by_method,
                "profit": None if pay is None else (float(rev) - float(paid_by_plan) + float(plan_sales) + float(pos_totals["retail_sales"]) + float(pos_totals["tips"]) - float(pos_totals["retail_cost"]) - float(pay) - float(exp_total)),
                "services_count": len(lines), "discount_total": round(sum(r["discount"] for r in lines), 2), "minutes": sum(r["duration_min"] for r in lines), "new_customers": new_c, "by_status": by_status,
                "by_service": sorted((out(v) for v in by_service.values()), key=lambda x: -x["revenue"]),
                "by_therapist": therapists, "lines": lines}

    @router.get("/api/reports/yearly")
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
                "billed": r["billed"], "collected": r["collected"], "payroll": r["payroll"] or 0,
                "expenses": r["expenses"], "profit": r["profit"] or 0,
                "pos_tax": r.get("pos_tax", 0), "tips": r.get("tips", 0),
                "services_count": r["services_count"], "new_customers": r["new_customers"],
            })
            cursor = dt.date(cursor.year + (cursor.month == 12), 1 if cursor.month == 12 else cursor.month + 1, 1)
        money_fields = ("revenue", "plan_sales", "retail_sales", "retail_cost", "billed", "collected", "payroll", "expenses", "profit")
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
                row = by_method.setdefault(item["method"], {"method": item["method"], "services": 0, "pos": 0, "plans": 0, "expenses": 0, "net": 0})
                for key in ("services", "pos", "plans", "expenses", "net"): row[key] += item.get(key, 0)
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

    @router.get("/api/reports/summary/pdf")
    def summary_pdf(month: str | None = Query(None), therapist_id: int | None = Query(None),
                    method: Optional[str] = Query(None),
                    date_from: dt.date | None = Query(None, alias="from"),
                    date_to: dt.date | None = Query(None, alias="to"),
                    customer_id: int | None = Query(None), service_id: int | None = Query(None), user=Depends(admin)):
        """The same report as /api/reports/summary (same filters), as a PDF to download or print."""
        r, name = report_for(month, therapist_id, date_from, date_to, customer_id, service_id, user, method)
        return Response(payroll.report_pdf(r, user["spa_name"], user.get("username", "")), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @router.get("/api/reports/summary/xlsx")
    def summary_xlsx(month: str | None = Query(None), therapist_id: int | None = Query(None),
                    method: Optional[str] = Query(None),
                     date_from: dt.date | None = Query(None, alias="from"),
                     date_to: dt.date | None = Query(None, alias="to"),
                     customer_id: int | None = Query(None), service_id: int | None = Query(None), user=Depends(admin)):
        """The same report as an Excel workbook (Summary, Services done, By therapist, Plan sales)."""
        r, name = report_for(month, therapist_id, date_from, date_to, customer_id, service_id, user, method)
        return Response(payroll.report_xlsx(r, user["spa_name"], user.get("username", "")),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})

    @router.get("/api/reports/summary/csv")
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

    @router.get("/api/reports/plans")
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

    ctx.check_month = check_month
    ctx.period = period
    ctx.summary = summary
    return router

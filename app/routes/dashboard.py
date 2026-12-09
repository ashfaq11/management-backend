"""dashboard routes."""

from fastapi import APIRouter, Depends


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    member = ctx.member

    @router.get("/api/operations/alerts")
    def operations_alerts(u=Depends(admin)):
        """Operational exceptions and financial reconciliation signals for the active management."""
        low_stock = db.one("""SELECT COUNT(*) AS count FROM products
                              WHERE management_id=%s AND is_active AND stock_qty <= low_stock_qty""", (u["management"],))
        appointment_dues = db.one("""WITH due_rows AS (
            SELECT GREATEST(a.price + COALESCE(a.tax_amount,0)
                     - COALESCE(red.covered,0) - COALESCE(pay.net_paid,0),0) AS due
            FROM appointments a
            LEFT JOIN LATERAL (
              SELECT CASE WHEN r.covered IS NULL THEN a.price ELSE r.covered END AS covered
              FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.management_id=a.management_id
                AND r.reversed_at IS NULL ORDER BY r.id DESC LIMIT 1
            ) red ON TRUE
            LEFT JOIN LATERAL (
              SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                    WHERE rf.payment_id=p.id AND rf.management_id=p.management_id),0)) AS net_paid
              FROM payments p WHERE p.appointment_id=a.id AND p.management_id=a.management_id
            ) pay ON TRUE
            WHERE a.management_id=%s AND a.status='completed'
          )
          SELECT COUNT(*) FILTER (WHERE due > 0.01) AS count,
                 COALESCE(SUM(due),0) AS amount FROM due_rows""", (u["management"],))
        membership_dues = db.one("""SELECT
            (SELECT COUNT(*) FROM customer_plans WHERE management_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0)
            + (SELECT COUNT(*) FROM plan_topups WHERE management_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0) AS count,
            COALESCE((SELECT SUM(price_paid) FROM customer_plans WHERE management_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0),0)
            + COALESCE((SELECT SUM(price_paid) FROM plan_topups WHERE management_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0),0) AS amount""",
            (u["management"],u["management"],u["management"],u["management"]))
        expiring = db.one("""SELECT COUNT(*) AS count FROM customer_plans
                             WHERE management_id=%s AND balance > 0 AND expires_on BETWEEN CURRENT_DATE AND CURRENT_DATE+7""",
                          (u["management"],))
        invoice_mismatches = db.one("""SELECT COUNT(*) AS count,
             COALESCE(SUM(ABS(ps.total-COALESCE(tenders.gross,0))),0) AS difference
             FROM pos_sales ps
             LEFT JOIN LATERAL (SELECT SUM(p.amount) AS gross FROM payments p
                                WHERE p.pos_sale_id=ps.id AND p.management_id=ps.management_id) tenders ON TRUE
             WHERE ps.management_id=%s AND ABS(ps.total-COALESCE(tenders.gross,0)) > 0.01""", (u["management"],))
        refund_exceptions = db.one("""SELECT COUNT(*) AS count FROM (
             SELECT p.id FROM payments p
             JOIN payment_refunds r ON r.payment_id=p.id AND r.management_id=p.management_id
             WHERE p.management_id=%s GROUP BY p.id,p.amount
             HAVING SUM(r.amount) > p.amount + 0.01
          ) exceptions""", (u["management"],))
        tickets = db.one("""SELECT COUNT(*) AS count FROM support_tickets
                            WHERE management_id=%s AND status NOT IN ('resolved','closed')""", (u["management"],))
        return {
            "low_stock": int(low_stock["count"]),
            "appointment_dues": {"count": int(appointment_dues["count"]), "amount": float(appointment_dues["amount"])},
            "membership_dues": {"count": int(membership_dues["count"]), "amount": float(membership_dues["amount"])},
            "expiring_memberships": int(expiring["count"]),
            "invoice_mismatches": {"count": int(invoice_mismatches["count"]), "difference": float(invoice_mismatches["difference"])},
            "refund_exceptions": int(refund_exceptions["count"]),
            "open_support_tickets": int(tickets["count"])
        }

    @router.get("/api/dashboard")
    def dashboard(u=Depends(member)):
        today_row = db.one("""SELECT COUNT(*) AS total,
                                      COUNT(*) FILTER (WHERE status='booked') AS booked,
                                      COUNT(*) FILTER (WHERE status='completed') AS completed,
                                      COUNT(*) FILTER (WHERE status='cancelled') AS cancelled,
                                      COUNT(*) FILTER (WHERE status='no_show') AS no_show,
                                      COALESCE(SUM(price) FILTER (WHERE status='completed'),0) AS completed_value
                               FROM appointments WHERE management_id=%s AND start_at::date=CURRENT_DATE""", (u["management"],))
        collections = db.one("""SELECT COALESCE(SUM(p.amount),0) AS gross,
                                       COALESCE((SELECT SUM(r.amount) FROM payment_refunds r
                                                 WHERE r.management_id=%s AND r.refunded_at::date=CURRENT_DATE),0) AS refunds
                                FROM payments p WHERE p.management_id=%s AND p.received_at::date=CURRENT_DATE""",
                             (u["management"], u["management"]))
        customers_today = db.one("SELECT COUNT(*) AS n FROM customers WHERE management_id=%s AND created_at::date=CURRENT_DATE",
                                 (u["management"],))["n"]
        total_customers = db.one("SELECT COUNT(*) AS n FROM customers WHERE management_id=%s", (u["management"],))["n"]
        monthly = db.all("""WITH months AS (
                               SELECT generate_series(date_trunc('month',CURRENT_DATE)-interval '5 months',
                                                      date_trunc('month',CURRENT_DATE),interval '1 month') AS m),
                             visits AS (
                               SELECT date_trunc('month',start_at) AS m,
                                      COUNT(*) FILTER (WHERE status='completed') AS completed,
                                      COALESCE(SUM(price) FILTER (WHERE status='completed'),0) AS revenue
                               FROM appointments WHERE management_id=%s AND start_at >= date_trunc('month',CURRENT_DATE)-interval '5 months'
                                 AND start_at < date_trunc('month',CURRENT_DATE)+interval '1 month'
                               GROUP BY 1),
                             customers_month AS (
                               SELECT date_trunc('month',created_at AT TIME ZONE current_setting('TimeZone')) AS m, COUNT(*) AS new_customers
                               FROM customers WHERE management_id=%s AND created_at >= date_trunc('month',CURRENT_DATE)-interval '5 months'
                                 AND created_at < date_trunc('month',CURRENT_DATE)+interval '1 month'
                               GROUP BY 1)
                             SELECT to_char(months.m,'YYYY-MM') AS month,
                                    COALESCE(visits.completed,0) AS completed,
                                    COALESCE(visits.revenue,0) AS revenue,
                                    COALESCE(customers_month.new_customers,0) AS new_customers
                             FROM months LEFT JOIN visits USING(m) LEFT JOIN customers_month USING(m)
                             ORDER BY months.m""", (u["management"],u["management"]))
        upcoming = db.all("""SELECT a.id, a.start_at, a.duration_min, a.price, a.status,
                                    c.name AS customer, c.phone, s.name AS service, t.name AS therapist,
                                    COALESCE(pay.paid_amount,0) AS paid_amount,
                                    CASE WHEN EXISTS (SELECT 1 FROM plan_redemptions r WHERE r.appointment_id=a.id
                                                      AND r.management_id=a.management_id AND r.reversed_at IS NULL)
                                         THEN 0 ELSE GREATEST(a.price-COALESCE(pay.paid_amount,0),0) END AS balance_due
                             FROM appointments a JOIN customers c ON c.id=a.customer_id
                             JOIN services s ON s.id=a.service_id JOIN therapists t ON t.id=a.therapist_id
                             LEFT JOIN LATERAL (SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                WHERE rf.payment_id=p.id AND rf.management_id=p.management_id),0)) AS paid_amount
                                FROM payments p WHERE p.appointment_id=a.id AND p.management_id=a.management_id) pay ON TRUE
                             WHERE a.management_id=%s AND a.status='booked' AND a.start_at::date=CURRENT_DATE
                               AND a.start_at >= localtimestamp ORDER BY a.start_at LIMIT 10""", (u["management"],))
        on_shift = db.one("""SELECT COUNT(*) AS n FROM therapists t
                             WHERE t.management_id=%s AND t.is_active AND (
                               (NOT EXISTS (SELECT 1 FROM therapist_shift_assignments a WHERE a.management_id=t.management_id AND a.therapist_id=t.id)
                                AND localtime >= TIME '09:00' AND localtime < TIME '21:00')
                               OR EXISTS (SELECT 1 FROM therapist_shift_assignments a
                                          JOIN shifts sh ON sh.id=a.shift_id AND sh.management_id=a.management_id AND sh.is_active
                                          WHERE a.management_id=t.management_id AND a.therapist_id=t.id
                                            AND a.day_of_week=((EXTRACT(ISODOW FROM CURRENT_DATE)::int)-1)
                                            AND localtime >= sh.start_time AND localtime < sh.end_time)
                             )""", (u["management"],))["n"]
        today_shifts = db.all("""SELECT t.id AS therapist_id, t.name AS therapist, t.phone, sh.name AS shift,
                                         to_char(sh.start_time,'HH24:MI') AS start_time, to_char(sh.end_time,'HH24:MI') AS end_time,
                                         (localtime >= sh.start_time AND localtime < sh.end_time) AS on_duty,
                                         (SELECT COUNT(*) FROM appointments ap WHERE ap.management_id=t.management_id AND ap.therapist_id=t.id
                                            AND ap.start_at::date=CURRENT_DATE AND ap.status IN ('booked','completed')) AS bookings
                                  FROM therapist_shift_assignments a
                                  JOIN therapists t ON t.id=a.therapist_id AND t.management_id=a.management_id AND t.is_active
                                  JOIN shifts sh ON sh.id=a.shift_id AND sh.management_id=a.management_id AND sh.is_active
                                  WHERE a.management_id=%s AND a.day_of_week=((EXTRACT(ISODOW FROM CURRENT_DATE)::int)-1)
                                  ORDER BY sh.start_time, lower(t.name)""", (u["management"],))
        team_performance = db.all("""SELECT t.id AS therapist_id, t.name AS therapist,
                                             COUNT(a.id) FILTER (WHERE a.status='booked') AS booked,
                                             COUNT(a.id) FILTER (WHERE a.status='completed') AS completed,
                                             COUNT(a.id) FILTER (WHERE a.status='cancelled') AS cancelled,
                                             COUNT(a.id) FILTER (WHERE a.status='no_show') AS no_show,
                                             COALESCE(SUM(a.price) FILTER (WHERE a.status='completed'),0) AS revenue
                                      FROM therapists t
                                      LEFT JOIN appointments a ON a.therapist_id=t.id AND a.management_id=t.management_id
                                           AND a.start_at::date=CURRENT_DATE
                                      WHERE t.management_id=%s AND t.is_active
                                      GROUP BY t.id, t.name
                                      HAVING COUNT(a.id) > 0
                                      ORDER BY revenue DESC, completed DESC, lower(t.name)""", (u["management"],))
        return {"date": db.one("SELECT CURRENT_DATE AS day")["day"], "today": today_row,
                "today_shifts": today_shifts, "team_performance": team_performance,
                "collections": {"gross": float(collections["gross"]), "refunds": float(collections["refunds"]),
                                "net": float(collections["gross"]-collections["refunds"])},
                "customers_today": customers_today, "total_customers": total_customers,
                "therapists_on_shift": on_shift, "monthly": monthly, "upcoming": upcoming}

    return router

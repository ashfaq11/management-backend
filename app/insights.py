"""Report tabs: each kind is one query returning a titled table (columns + rows), scoped to a management and a period.
The page renders any of them the same way, and the same result exports to Excel."""
import datetime as dt
from decimal import Decimal

from psycopg.rows import tuple_row

C = "a.management_id=%(management)s AND a.start_at >= %(lo)s AND a.start_at < %(hi)s"

REPORTS = {
    "therapists": ("Therapist performance", ["Therapist", "Services", "Hours", "Revenue", "Incentive %", "Incentive", "Extra incentive", "No-shows", "Cancelled"],
        f"""SELECT t.name, COUNT(*) FILTER (WHERE a.status='completed'),
                   ROUND(COALESCE(SUM(a.duration_min) FILTER (WHERE a.status='completed'),0)/60.0,1),
                   COALESCE(SUM(a.price) FILTER (WHERE a.status='completed'),0), t.incentive_percent,
                   ROUND(COALESCE(SUM(a.price) FILTER (WHERE a.status='completed'),0)*t.incentive_percent/100.0,2),
                   COALESCE((SELECT SUM(b.amount) FROM therapist_bonuses b WHERE b.therapist_id=t.id AND b.on_date >= %(lo)s::date AND b.on_date < %(hi)s::date),0),
                   COUNT(*) FILTER (WHERE a.status='no_show'), COUNT(*) FILTER (WHERE a.status='cancelled')
            FROM therapists t LEFT JOIN appointments a ON a.therapist_id=t.id AND {C}
            WHERE t.management_id=%(management)s GROUP BY t.id ORDER BY 4 DESC"""),
    "plans": ("Plans", ["Customer", "Plan", "Type", "Bought", "Used", "Balance", "Price", "Payment", "Expires", "Phone", "Purchased"],
        """SELECT c.name, p.name, p.plan_type, p.purchased_amount, p.purchased_amount-p.balance, p.balance, COALESCE(p.price_paid,0),
                  CASE WHEN p.paid_at IS NULL THEN 'Pending' ELSE COALESCE(p.payment_method,'paid') END, p.expires_on, c.phone, p.created_at::date
           FROM customer_plans p JOIN customers c ON c.id=p.customer_id
           WHERE p.management_id=%(management)s AND p.created_at >= %(lo)s AND p.created_at < %(hi)s ORDER BY p.balance DESC, c.name"""),
    # Every membership the management has ever sold, whatever the period: the Customer Memberships page. (The "plans" report
    # above is *sales in a period*, so a plan bought last month, or a past membership entered with an old date, is not in it.)
    "memberships": ("Customer memberships",
        ["Customer", "Plan", "Type", "Bought", "Used", "Balance", "Price", "Payment", "Expires", "Phone", "Purchased",
         "Last used", "Sessions used", "Top-ups", "Notes"],
        """SELECT c.name, p.name, p.plan_type, p.purchased_amount, p.purchased_amount-p.balance, p.balance, COALESCE(p.price_paid,0),
                  CASE WHEN p.paid_at IS NULL THEN 'Pending' ELSE COALESCE(p.payment_method,'paid') END, p.expires_on, c.phone,
                  p.created_at::date,
                  GREATEST((SELECT max(r.created_at)::date FROM plan_redemptions r WHERE r.plan_id=p.id AND r.reversed_at IS NULL),
                           (SELECT max(x.used_on) FROM plan_past_usage x WHERE x.plan_id=p.id)),
                  (SELECT count(*) FROM plan_redemptions r WHERE r.plan_id=p.id AND r.reversed_at IS NULL)
                    + (SELECT count(*) FROM plan_past_usage x WHERE x.plan_id=p.id),
                  (SELECT count(*) FROM plan_topups x WHERE x.plan_id=p.id),
                  COALESCE(p.notes,'')
           FROM customer_plans p JOIN customers c ON c.id=p.customer_id
           WHERE p.management_id=%(management)s ORDER BY lower(c.name), p.created_at DESC, p.id DESC"""),
    "services": ("Services", ["Service", "Done", "Revenue", "Avg price", "Hours", "Cancelled", "No-shows"],
        f"""SELECT s.name, COUNT(*) FILTER (WHERE a.status='completed'), COALESCE(SUM(a.price) FILTER (WHERE a.status='completed'),0),
                   ROUND(COALESCE(AVG(a.price) FILTER (WHERE a.status='completed'),0),2),
                   ROUND(COALESCE(SUM(a.duration_min) FILTER (WHERE a.status='completed'),0)/60.0,1),
                   COUNT(*) FILTER (WHERE a.status='cancelled'), COUNT(*) FILTER (WHERE a.status='no_show')
            FROM services s LEFT JOIN appointments a ON a.service_id=s.id AND {C}
            WHERE s.management_id=%(management)s GROUP BY s.id ORDER BY 3 DESC"""),
    "customers": ("Customers", ["Customer", "Phone", "Visits", "Spent", "Last visit", "Plan balance (hrs)", "Plan balance (Rs)"],
        f"""SELECT c.name, c.phone, COUNT(a.id), COALESCE(SUM(a.price),0), MAX(a.start_at)::date,
                   COALESCE((SELECT SUM(balance) FROM customer_plans p WHERE p.customer_id=c.id AND p.plan_type='hours' AND (p.expires_on IS NULL OR p.expires_on >= CURRENT_DATE)),0),
                   COALESCE((SELECT SUM(balance) FROM customer_plans p WHERE p.customer_id=c.id AND p.plan_type='rupees' AND (p.expires_on IS NULL OR p.expires_on >= CURRENT_DATE)),0)
            FROM customers c JOIN appointments a ON a.customer_id=c.id AND a.status='completed' AND {C}
            WHERE c.management_id=%(management)s GROUP BY c.id ORDER BY 4 DESC LIMIT 500"""),
    "payments": ("Payments by source", ["Source", "Payments", "Received", "Refunded", "Net"],
        """WITH p AS (SELECT method, COUNT(*) n, SUM(amount) v FROM payments
                      WHERE management_id=%(management)s AND received_at >= %(lo)s AND received_at < %(hi)s GROUP BY 1),
                r AS (SELECT p.method, SUM(r.amount) v FROM payment_refunds r JOIN payments p ON p.id=r.payment_id
                      WHERE r.management_id=%(management)s AND r.refunded_at >= %(lo)s AND r.refunded_at < %(hi)s GROUP BY 1)
           SELECT COALESCE(p.method,r.method), COALESCE(p.n,0), COALESCE(p.v,0), COALESCE(r.v,0), COALESCE(p.v,0)-COALESCE(r.v,0)
           FROM p FULL JOIN r ON r.method=p.method ORDER BY 3 DESC"""),
    "lapsed": ("Customers not seen lately", ["Customer", "Phone", "Last visit", "Days since", "Visits", "Spent"],
        """SELECT c.name, c.phone, MAX(a.start_at)::date, CURRENT_DATE - MAX(a.start_at)::date, COUNT(*), SUM(a.price)
           FROM customers c JOIN appointments a ON a.customer_id=c.id AND a.status='completed'
           WHERE c.management_id=%(management)s GROUP BY c.id
           HAVING MAX(a.start_at) < CURRENT_DATE - (%(days)s || ' days')::interval
              AND NOT EXISTS (SELECT 1 FROM appointments b WHERE b.customer_id=c.id AND b.status='booked' AND b.start_at >= now())
           ORDER BY 6 DESC LIMIT 500"""),
    "repeat": ("Repeat customers", ["Customer", "Phone", "Visits in period", "Spent in period", "Lifetime visits", "Lifetime spent", "First visit", "Last visit", "Avg gap (days)", "Type"],
        """WITH v AS (SELECT a.customer_id, a.start_at::date d, a.price FROM appointments a
                       WHERE a.management_id=%(management)s AND a.status='completed'),
                period_activity AS (
                  SELECT customer_id,COUNT(*) AS period_visits,SUM(price) AS period_spent
                  FROM v WHERE d >= %(lo)s AND d < %(hi)s GROUP BY customer_id
                ),
                lifetime AS (
                  SELECT customer_id,COUNT(*) AS visits,SUM(price) AS spent,MIN(d) AS first_visit,MAX(d) AS last_visit
                  FROM v GROUP BY customer_id
                )
           SELECT c.name,c.phone,pa.period_visits,pa.period_spent,l.visits,l.spent,l.first_visit,l.last_visit,
                  CASE WHEN l.visits > 1 THEN ROUND((l.last_visit-l.first_visit)::numeric/(l.visits-1)) END,
                  CASE WHEN l.first_visit >= %(lo)s THEN 'New' ELSE 'Returning' END
           FROM period_activity pa JOIN lifetime l ON l.customer_id=pa.customer_id
           JOIN customers c ON c.id=pa.customer_id
           WHERE l.visits > 1 ORDER BY pa.period_visits DESC,pa.period_spent DESC LIMIT 500"""),
    "busy": ("Busy hours (bookings)", ["Day", "Hour", "Bookings", "Completed"],
        f"""SELECT to_char(a.start_at,'Dy'), to_char(a.start_at,'HH24":00"'), COUNT(*), COUNT(*) FILTER (WHERE a.status='completed')
            FROM appointments a WHERE {C} AND a.status<>'cancelled'
            GROUP BY EXTRACT(ISODOW FROM a.start_at), 1, 2 ORDER BY 3 DESC, EXTRACT(ISODOW FROM a.start_at), 2"""),
    "utilisation": ("Therapist utilisation", ["Therapist", "Shift hours", "Booked hours", "Utilisation %", "Idle hours"],
        f"""WITH days AS (SELECT d::date AS day FROM generate_series(%(lo)s::date, %(hi)s::date - 1, '1 day') d),
                staff AS (
                  SELECT t.id,t.management_id FROM therapists t
                  WHERE t.management_id=%(management)s AND (t.is_active OR EXISTS (
                    SELECT 1 FROM appointments a WHERE a.management_id=t.management_id AND a.therapist_id=t.id
                      AND a.start_at >= %(lo)s AND a.start_at < %(hi)s
                  ))
                ),
                shift_days AS (
                  SELECT days.day,x.therapist_id,
                         SUM(GREATEST(EXTRACT(EPOCH FROM (s.end_time-s.start_time)),0)/3600.0) h
                  FROM days JOIN therapist_shift_assignments x
                    ON x.day_of_week=EXTRACT(ISODOW FROM days.day)::int-1
                  JOIN staff st ON st.id=x.therapist_id AND st.management_id=x.management_id
                  JOIN shifts s ON s.id=x.shift_id AND s.management_id=x.management_id AND s.is_active
                  JOIN therapists t ON t.id=x.therapist_id AND t.management_id=x.management_id
                  WHERE x.management_id=%(management)s AND (t.joined_on IS NULL OR days.day >= t.joined_on)
                  GROUP BY days.day,x.therapist_id
                  UNION ALL
                  SELECT days.day,t.id,12.0
                  FROM days JOIN staff st ON TRUE JOIN therapists t ON t.id=st.id AND t.management_id=st.management_id
                  WHERE (t.joined_on IS NULL OR days.day >= t.joined_on)
                    AND NOT EXISTS (SELECT 1 FROM therapist_shift_assignments x
                                    WHERE x.management_id=t.management_id AND x.therapist_id=t.id)
                ),
                sh AS (SELECT therapist_id,SUM(h) h FROM shift_days GROUP BY therapist_id),
                bk AS (SELECT a.therapist_id,SUM(a.duration_min)/60.0 h FROM appointments a
                       WHERE {C} AND a.status IN ('booked','completed') GROUP BY 1)
           SELECT t.name,ROUND(COALESCE(sh.h,0),1),ROUND(COALESCE(bk.h,0),1),
                  CASE WHEN COALESCE(sh.h,0)>0 THEN ROUND(100*COALESCE(bk.h,0)/sh.h) END,
                  ROUND(GREATEST(COALESCE(sh.h,0)-COALESCE(bk.h,0),0),1)
           FROM therapists t JOIN staff st ON st.id=t.id AND st.management_id=t.management_id
           LEFT JOIN sh ON sh.therapist_id=t.id LEFT JOIN bk ON bk.therapist_id=t.id
           ORDER BY 4 DESC NULLS LAST"""),
    "cancellations": ("Cancellations and no-shows", ["Customer", "Phone", "Cancelled", "No-shows", "Booked total", "Rate %"],
        f"""SELECT c.name, c.phone, COUNT(*) FILTER (WHERE a.status='cancelled'), COUNT(*) FILTER (WHERE a.status='no_show'), COUNT(*),
                   ROUND(100.0*COUNT(*) FILTER (WHERE a.status IN ('cancelled','no_show'))/COUNT(*))
            FROM appointments a JOIN customers c ON c.id=a.customer_id WHERE {C}
            GROUP BY c.id HAVING COUNT(*) FILTER (WHERE a.status IN ('cancelled','no_show')) > 0 ORDER BY 6 DESC, 5 DESC"""),
    "expiring": ("Plans expiring soon", ["Customer", "Phone", "Plan", "Balance", "Type", "Expires", "Days left"],
        """SELECT c.name, c.phone, p.name, p.balance, p.plan_type, p.expires_on, p.expires_on - CURRENT_DATE
           FROM customer_plans p JOIN customers c ON c.id=p.customer_id
           WHERE p.management_id=%(management)s AND p.balance > 0 AND p.expires_on IS NOT NULL
             AND p.expires_on BETWEEN CURRENT_DATE AND CURRENT_DATE + (%(days)s || ' days')::interval
           ORDER BY p.expires_on"""),
    "dues": ("Pending dues", ["Type", "Customer", "Phone", "What", "Date", "Due (Rs)"],
        """SELECT 'Appointment', c.name, c.phone, s.name, a.start_at::date,
                  GREATEST(a.price + COALESCE(a.tax_amount,0)
                    - COALESCE(red.covered,0) - COALESCE(pay.net_paid,0),0)
           FROM appointments a JOIN customers c ON c.id=a.customer_id JOIN services s ON s.id=a.service_id
           LEFT JOIN LATERAL (
             SELECT CASE WHEN r.covered IS NULL THEN a.price ELSE r.covered END AS covered
             FROM plan_redemptions r
             WHERE r.appointment_id=a.id AND r.management_id=a.management_id AND r.reversed_at IS NULL
             ORDER BY r.id DESC LIMIT 1
           ) red ON TRUE
           LEFT JOIN LATERAL (
             SELECT SUM(p.amount - COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                                               WHERE rf.payment_id=p.id AND rf.management_id=p.management_id),0)) AS net_paid
             FROM payments p WHERE p.appointment_id=a.id AND p.management_id=a.management_id
           ) pay ON TRUE
           WHERE a.management_id=%(management)s AND a.status='completed'
             AND a.price + COALESCE(a.tax_amount,0)
                 - COALESCE(red.covered,0) - COALESCE(pay.net_paid,0) > 0.005
           UNION ALL
           SELECT 'Plan', c.name, c.phone, p.name, p.created_at::date, COALESCE(p.price_paid,0)
           FROM customer_plans p JOIN customers c ON c.id=p.customer_id WHERE p.management_id=%(management)s AND p.paid_at IS NULL
           UNION ALL
           SELECT 'Top-up', c.name, c.phone, p.name, x.created_at::date, COALESCE(x.price_paid,0)
           FROM plan_topups x JOIN customer_plans p ON p.id=x.plan_id JOIN customers c ON c.id=p.customer_id
           WHERE x.management_id=%(management)s AND x.paid_at IS NULL
           ORDER BY 5"""),
}


def run(db, kind: str, management: int, lo: dt.date, hi: dt.date, days: int, expenses_in=None) -> dict:
    if kind == "expenses":
        rows = expenses_in(db, management, lo, hi)
        cats: dict = {}
        for x in rows:
            c = cats.setdefault(x["category"], [x["category"], 0, 0.0])
            c[1] += 1
            c[2] += float(x["amount"])
        out = sorted(cats.values(), key=lambda r: -r[2])
        return {"title": "Expenses by type", "columns": ["Type", "Entries", "Amount"], "rows": out,
                "total": ["Total", sum(r[1] for r in out), round(sum(r[2] for r in out), 2)]}
    title, cols, sql = REPORTS[kind]
    with db.pool.connection() as conn, conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(sql, {"management": management, "lo": lo, "hi": hi, "days": str(days)})
        rows = [[float(v) if isinstance(v, Decimal) else (v.isoformat() if isinstance(v, dt.date) else v)
                 for v in r] for r in cur.fetchall()]
    return {"title": title, "columns": cols, "rows": rows}


KINDS = ["therapists", "plans", "memberships", "services", "customers", "payments", "expenses", "lapsed", "repeat", "busy", "utilisation",
         "cancellations", "expiring", "dues"]

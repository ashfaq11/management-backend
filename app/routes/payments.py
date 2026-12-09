"""payments routes."""
import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

from .. import payroll
from ..idempotency import begin as begin_idempotency
from ..idempotency import finish as finish_idempotency
from ..schemas import PaymentIn, RefundIn


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    member = ctx.member
    payment_due = ctx.payment_due
    pos_invoice_response = ctx.pos_invoice_response

    @router.post("/api/appointments/{aid}/payments", status_code=201)
    def collect_payment(aid: int, b: PaymentIn, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), u=Depends(member)):
        with db.tx() as t:
            cached, idem_id = begin_idempotency(t, u, f"POST /api/appointments/{aid}/payments", idempotency_key, b)
            if cached is not None:
                return cached
            a = t.one("SELECT * FROM appointments WHERE id=%s AND management_id=%s FOR UPDATE", (aid, u["management"]))
            if not a:
                raise HTTPException(404, "Appointment not found")
            if a["status"] in ("cancelled", "no_show"):
                raise HTTPException(409, "Payments cannot be collected for a cancelled or no-show appointment")
            due = payment_due(t, a, u["management"])
            if float(b.amount) - due > 0.005:
                raise HTTPException(409, f"Payment exceeds the outstanding balance of Rs {due:.2f}")
            pid = t.insert("""INSERT INTO payments(management_id,appointment_id,customer_id,amount,method,reference,note,received_by)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
                           (u["management"], aid, a["customer_id"], b.amount, b.method,
                            (b.reference or "").strip() or None, (b.note or "").strip() or None, u["id"]))
            remaining = round(due - float(b.amount), 2)
            result = {"id": pid, "receipt_number": f"SP-{pid:06d}", "balance_due": remaining}
            finish_idempotency(t, idem_id, result)
        return result

    @router.get("/api/payments")
    def payments(received_on: dt.date | None = None, u=Depends(member)):
        """Payment and refund activity for the selected settlement day."""
        day = received_on or db.one("SELECT CURRENT_DATE AS d")["d"]
        return db.all("""SELECT activity.*, activity.activity_at AS received_at FROM (
                           SELECT 'payment'::text AS event_type, p.id AS id, p.id AS payment_id,
                                  p.appointment_id, p.pos_sale_id, ps.invoice_number, p.customer_id, p.amount, p.method, p.reference, p.note,
                                  p.received_at AS activity_at, c.name AS customer, c.phone,
                                  COALESCE(a.start_at, ps.created_at AT TIME ZONE current_setting('TimeZone')) AS start_at,
                                  COALESCE(r.amount,0) AS refunded_amount, p.amount-COALESCE(r.amount,0) AS net_amount
                           FROM payments p JOIN customers c ON c.id=p.customer_id
                           LEFT JOIN appointments a ON a.id=p.appointment_id AND a.management_id=p.management_id
                           LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.management_id=p.management_id
                           LEFT JOIN LATERAL (SELECT SUM(amount) AS amount FROM payment_refunds
                              WHERE payment_id=p.id AND management_id=p.management_id) r ON TRUE
                           WHERE p.management_id=%s AND p.received_at::date=%s
                           UNION ALL
                           SELECT 'refund'::text AS event_type, r.id AS id, p.id AS payment_id,
                                  p.appointment_id, p.pos_sale_id, ps.invoice_number, p.customer_id, r.amount, p.method, p.reference,
                                  r.reason AS note, r.refunded_at AS activity_at, c.name AS customer, c.phone,
                                  COALESCE(a.start_at, ps.created_at AT TIME ZONE current_setting('TimeZone')) AS start_at,
                                  0::numeric AS refunded_amount, -r.amount AS net_amount
                           FROM payment_refunds r JOIN payments p ON p.id=r.payment_id AND p.management_id=r.management_id
                           JOIN customers c ON c.id=p.customer_id
                           LEFT JOIN appointments a ON a.id=p.appointment_id AND a.management_id=p.management_id
                           LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.management_id=p.management_id
                           WHERE r.management_id=%s AND r.refunded_at::date=%s
                         ) activity ORDER BY activity_at DESC, event_type DESC, id DESC LIMIT 1000""",
                         (u["management"], day, u["management"], day))

    @router.post("/api/payments/{pid}/refunds", status_code=201)
    def refund_payment(pid: int, b: RefundIn, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), u=Depends(admin)):
        with db.tx() as t:
            cached, idem_id = begin_idempotency(t, u, f"POST /api/payments/{pid}/refunds", idempotency_key, b)
            if cached is not None:
                return cached
            p = t.one("SELECT * FROM payments WHERE id=%s AND management_id=%s FOR UPDATE", (pid, u["management"]))
            if not p:
                raise HTTPException(404, "Payment not found")
            # A POS invoice can create a live membership balance. A generic payment
            # refund must not silently leave that membership usable after refund.
            if p.get("pos_sale_id") and t.one("""SELECT 1 FROM pos_sale_items
                                                  WHERE sale_id=%s AND management_id=%s AND item_type='membership'
                                                  LIMIT 1""", (p["pos_sale_id"], u["management"])):
                raise HTTPException(409, "This invoice contains a membership. Membership cancellation and balance reversal must be completed before refunding it.")
            refunded = t.one("SELECT COALESCE(SUM(amount),0) AS total FROM payment_refunds WHERE payment_id=%s AND management_id=%s",
                             (pid, u["management"]))["total"]
            remaining = round(float(p["amount"])-float(refunded), 2)
            if float(b.amount) - remaining > 0.005:
                raise HTTPException(409, f"Refund exceeds the refundable balance of Rs {remaining:.2f}")
            rid = t.insert("""INSERT INTO payment_refunds(management_id,payment_id,amount,reason,refunded_by)
                              VALUES(%s,%s,%s,%s,%s)""",
                           (u["management"], pid, b.amount, (b.reason or "").strip() or None, u["id"]))
            result = {"id": rid, "refundable_balance": round(remaining-float(b.amount),2)}
            finish_idempotency(t, idem_id, result)
        return result

    @router.get("/api/payments/reconciliation")
    def payment_reconciliation(date_from: dt.date | None = Query(None, alias="from"),
                               date_to: dt.date | None = Query(None, alias="to"), u=Depends(admin)):
        """Compare invoice totals with gross tenders; show refunds separately in the settlement totals."""
        if date_from and date_to and date_from > date_to:
            raise HTTPException(422, "from must be on or before to")
        start, end = date_from or date_to, date_to or date_from
        base = """WITH invoice_ledger AS (
                    SELECT ps.id, ps.invoice_number, ps.created_at::date AS invoice_date, ps.total,
                           COALESCE(pay.gross,0) AS gross_collected, COALESCE(ref.refunded,0) AS refunded,
                           COALESCE(pay.gross,0)-COALESCE(ref.refunded,0) AS net_collected
                    FROM pos_sales ps
                    LEFT JOIN LATERAL (SELECT SUM(p.amount) AS gross FROM payments p
                      WHERE p.pos_sale_id=ps.id AND p.management_id=ps.management_id) pay ON TRUE
                    LEFT JOIN LATERAL (SELECT SUM(r.amount) AS refunded FROM payment_refunds r
                      JOIN payments p ON p.id=r.payment_id AND p.management_id=r.management_id
                      WHERE p.pos_sale_id=ps.id AND p.management_id=ps.management_id) ref ON TRUE
                    WHERE ps.management_id=%s AND (%s::date IS NULL OR ps.created_at::date >= %s)
                      AND (%s::date IS NULL OR ps.created_at::date <= %s)
                  )"""
        args = (u["management"], start, start, end, end)
        mismatches = db.all(base + """ SELECT id,invoice_number,invoice_date,total,gross_collected,refunded,net_collected,
                                      round((total-gross_collected)::numeric,2) AS difference
                                      FROM invoice_ledger WHERE abs(total-gross_collected)>0.01
                                      ORDER BY invoice_date DESC,id DESC LIMIT 500""", args)
        totals = db.one(base + """ SELECT COUNT(*) AS invoice_count,COALESCE(SUM(total),0) AS invoice_total,
                                  COALESCE(SUM(gross_collected),0) AS gross_collected,COALESCE(SUM(refunded),0) AS refunded,
                                  COALESCE(SUM(net_collected),0) AS net_collected,
                                  COUNT(*) FILTER (WHERE abs(total-gross_collected)>0.01) AS mismatch_count
                                  FROM invoice_ledger""", args)
        return {"from":start,"to":end,"invoice_count":int(totals["invoice_count"]),
                "invoice_total":float(totals["invoice_total"]),"gross_collected":float(totals["gross_collected"]),
                "refunded":float(totals["refunded"]),"net_collected":float(totals["net_collected"]),
                "difference":round(float(totals["invoice_total"])-float(totals["gross_collected"]),2),
                "mismatch_count":int(totals["mismatch_count"]),"mismatches":mismatches}

    @router.get("/api/payments/settlement")
    def payment_settlement(received_on: dt.date | None = None, u=Depends(member)):
        day = received_on or db.one("SELECT CURRENT_DATE AS d")["d"]
        gross_rows = db.all("""SELECT method, COUNT(*) AS count, COALESCE(SUM(amount),0) AS gross
                               FROM payments WHERE management_id=%s AND received_at::date=%s
                               GROUP BY method ORDER BY method""", (u["management"], day))
        refund_rows = db.all("""SELECT p.method, COALESCE(SUM(r.amount),0) AS refunds
                                FROM payment_refunds r JOIN payments p ON p.id=r.payment_id AND p.management_id=r.management_id
                                WHERE r.management_id=%s AND r.refunded_at::date=%s GROUP BY p.method""", (u["management"], day))
        by_method = {x["method"]: {"method": x["method"], "count": int(x["count"]),
                                   "gross": float(x["gross"]), "refunds": 0.0} for x in gross_rows}
        for x in refund_rows:
            by_method.setdefault(x["method"], {"method": x["method"], "count": 0, "gross": 0.0, "refunds": 0.0})["refunds"] = float(x["refunds"])
        gross = sum(x["gross"] for x in by_method.values())
        refunds = sum(x["refunds"] for x in by_method.values())
        return {"date": day, "methods": sorted(by_method.values(), key=lambda x: x["method"]),
                "gross": round(gross,2), "refunds": round(refunds,2), "net": round(gross-refunds,2)}

    @router.get("/api/payments/settlement/pdf")
    def payment_settlement_pdf(received_on: dt.date | None = None, u=Depends(member)):
        r = payment_settlement(received_on, u)
        lines = db.all("""SELECT p.id, p.received_at, p.amount, p.method, c.name AS customer,
                                  COALESCE(s.name, 'POS ' || ps.invoice_number) AS service
                          FROM payments p JOIN customers c ON c.id=p.customer_id
                          LEFT JOIN appointments a ON a.id=p.appointment_id AND a.management_id=p.management_id
                          LEFT JOIN services s ON s.id=a.service_id
                          LEFT JOIN pos_sales ps ON ps.id=p.pos_sale_id AND ps.management_id=p.management_id
                          WHERE p.management_id=%s AND p.received_at::date=%s ORDER BY p.received_at""", (u["management"], r["date"]))
        name = payroll.file_name(u["management_name"], "Settlement", str(r["date"])[:10])
        return Response(payroll.settlement_pdf(r, lines, u["management_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @router.get("/api/appointments/{aid}/receipt")
    def appointment_receipt(aid: int, u=Depends(member)):
        """Receipt of a visit: its latest payment."""
        p = db.one("SELECT id FROM payments WHERE appointment_id=%s AND management_id=%s ORDER BY received_at DESC, id DESC LIMIT 1",
                   (aid, u["management"]))
        if not p:
            raise HTTPException(404, "No payment recorded for this visit yet")
        return payment_receipt(p["id"], u)

    @router.get("/api/payments/{pid}/receipt")
    def payment_receipt(pid: int, u=Depends(member)):
        source = db.one("SELECT pos_sale_id FROM payments WHERE id=%s AND management_id=%s", (pid, u["management"]))
        if not source:
            raise HTTPException(404, "Receipt not found")
        if source["pos_sale_id"]:
            return pos_invoice_response(source["pos_sale_id"], u)
        p = db.one("""SELECT p.*, c.name AS customer, c.phone, a.start_at, a.duration_min, a.price AS service_price,
                             a.discount, a.discount_type, a.discount_value, a.tax_applied, a.tax_rate, a.tax_amount, s.name AS service,
                             t.name AS therapist, sp.name AS management_name, sp.logo_data_url, sp.address AS management_address,
                             sp.gstin, sp.contact_phone AS management_contact_phone, sp.contact_email AS management_contact_email
                      FROM payments p JOIN customers c ON c.id=p.customer_id
                      JOIN appointments a ON a.id=p.appointment_id JOIN services s ON s.id=a.service_id
                      JOIN therapists t ON t.id=a.therapist_id JOIN managements sp ON sp.id=p.management_id
                      WHERE p.id=%s AND p.management_id=%s""", (pid, u["management"]))
        if not p:
            raise HTTPException(404, "Receipt not found")
        refunds = db.all("SELECT amount, reason, refunded_at FROM payment_refunds WHERE payment_id=%s AND management_id=%s ORDER BY refunded_at",
                         (pid, u["management"]))
        name = payroll.file_name(p["management_name"], "Receipt", f"SP-{pid:06d}")
        return Response(payroll.receipt_pdf(p, refunds, p["management_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @router.get("/api/customers/{cid}/plans/{pid}/receipt")
    def customer_plan_receipt(cid: int, pid: int, u=Depends(member)):
        """Receipt for a paid membership-plan purchase; scoped to the signed-in management and customer."""
        p = db.one("""SELECT cp.*, c.name AS customer, c.phone, sp.name AS management_name,
                             sp.logo_data_url, sp.address AS management_address, sp.gstin, sp.contact_phone, sp.contact_email
                      FROM customer_plans cp
                      JOIN customers c ON c.id=cp.customer_id AND c.management_id=cp.management_id
                      JOIN managements sp ON sp.id=cp.management_id
                      WHERE cp.id=%s AND cp.customer_id=%s AND cp.management_id=%s""",
                   (pid, cid, u["management"]))
        if not p:
            raise HTTPException(404, "Membership plan not found")
        if not p.get("paid_at"):
            raise HTTPException(409, "A receipt is available after the plan payment is recorded")
        name = payroll.file_name(p["management_name"], "Plan-Receipt", f"MEM-{pid:06d}")
        return Response(payroll.plan_receipt_pdf(p, p["management_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @router.get("/api/customers/{cid}/plans/{pid}/topups/{tid}/receipt")
    def customer_plan_topup_receipt(cid: int, pid: int, tid: int, u=Depends(member)):
        """Receipt for one paid membership top-up, not the plan's cumulative balance."""
        p = db.one("""SELECT x.id, x.amount, x.price_paid, x.payment_method, x.paid_at, x.created_at, x.note,
                             cp.name, cp.plan_type, c.name AS customer, c.phone,
                             sp.name AS management_name, sp.logo_data_url, sp.address AS management_address, sp.gstin,
                             sp.contact_phone, sp.contact_email
                      FROM plan_topups x
                      JOIN customer_plans cp ON cp.id=x.plan_id AND cp.management_id=x.management_id
                      JOIN customers c ON c.id=cp.customer_id AND c.management_id=cp.management_id
                      JOIN managements sp ON sp.id=x.management_id
                      WHERE x.id=%s AND x.plan_id=%s AND cp.customer_id=%s AND x.management_id=%s""",
                   (tid, pid, cid, u["management"]))
        if not p:
            raise HTTPException(404, "Membership top-up not found")
        if not p.get("paid_at"):
            raise HTTPException(409, "A receipt is available after the top-up payment is recorded")
        p["receipt_kind"] = "topup"
        p["receipt_title"] = "MEMBERSHIP TOP-UP<br/>RECEIPT"
        p["receipt_number"] = f"TOP-{tid:06d}"
        p["balance"] = p["amount"]
        name = payroll.file_name(p["management_name"], "Top-up-Receipt", f"TOP-{tid:06d}")
        return Response(payroll.plan_receipt_pdf(p, p["management_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    return router

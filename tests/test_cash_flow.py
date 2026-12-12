"""Money through an appointment: what is due, what was collected, and how the month reports it."""

from tests.test_spa import Base, spa_today


class TestAppointmentCashFlow(Base):
    def book(self, t, s, c, when, **extra):
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at=when, **extra)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def row(self, aid, day):
        return next(x for x in self.c.get(f"/api/appointments?date={day}", headers=self.h).json() if x["id"] == aid)

    def test_monthly_collected_is_money_received_less_refunds(self):
        t, s, c = self.seed()
        day = spa_today()
        a = self.book(t, s, c, f"{day}T10:00")
        r = self.done(a, collect_amount=1000, collect_method="cash", waive_amount=1000, waive_reason="Regular, goodwill")
        self.assertEqual(r.status_code, 200, r.text)
        month = day[:7]
        rep = self.c.get(f"/api/reports/summary?month={month}", headers=self.h).json()
        # the write-off is billed and then taken off again; it is never money in
        self.assertEqual((rep["revenue"], rep["waived"], rep["billed"], rep["collected"]), (2000.0, 1000.0, 1000.0, 1000.0))
        pid = r.json()["payment"]["id"]
        self.assertEqual(self.post(f"/api/payments/{pid}/refunds", amount=200).status_code, 201)
        rep = self.c.get(f"/api/reports/summary?month={month}", headers=self.h).json()
        self.assertEqual(rep["collected"], 800.0)
        cash = next(m for m in rep["by_method"] if m["method"] == "cash")
        self.assertEqual((cash["services"], cash["pos"], cash["net"]), (800.0, 0.0, 800.0))
        settle = self.c.get(f"/api/payments/settlement?received_on={day}", headers=self.h).json()
        self.assertEqual(settle["net"], rep["collected"])  # monthly matches the daily closing

    def test_partly_covered_visit_is_paid_and_reports_only_the_covered_part(self):
        t, s, c = self.seed()
        self.post(f"/api/customers/{c}/plans", name="Wallet", plan_type="rupees", amount=500)
        day = spa_today()
        a = self.book(t, s, c, f"{day}T10:00")
        r = self.c.patch(f"/api/appointments/{a}/status",
                         json={"status": "completed", "plan_type": "rupees", "partial": True,
                               "collect_amount": 1500, "collect_method": "upi"}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)  # membership and money for the rest in one checkout
        self.assertEqual(r.json()["plan_deduction"]["balance_due"], 1500.0)
        self.assertEqual(r.json()["payment"]["balance_due"], 0.0)
        row = self.row(a, day)
        self.assertEqual((row["payment_status"], row["balance_due"]), ("paid", 0.0))
        rep = self.c.get(f"/api/reports/summary?month={day[:7]}", headers=self.h).json()
        self.assertEqual(rep["paid_by_plan"], 500.0)

    def test_plan_covering_price_still_shows_tax_due(self):
        t, s, c = self.seed()
        self.post(f"/api/customers/{c}/plans", name="Wallet", plan_type="rupees", amount=3000)
        a = self.book(t, s, c, "2026-11-20T10:00", apply_tax=True, tax_rate=18)
        r = self.c.patch(f"/api/appointments/{a}/status", json={"status": "completed", "plan_type": "rupees"}, headers=self.h)
        self.assertEqual(r.status_code, 409, r.text)  # the tax is still due: no completing without it
        self.assertIn("360.00 is still due", r.json()["detail"])
        self.assertEqual(self.row(a, "2026-11-20")["balance_due"], 2360.0)  # nothing was deducted
        r = self.done(a, plan_type="rupees", collect_amount=360, collect_method="cash")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["plan_deduction"]["balance_due"], 360.0)
        self.assertEqual(self.row(a, "2026-11-20")["payment_status"], "paid")

    def test_tax_rounds_half_up_to_the_paisa(self):
        t, s, c = self.seed()
        a = self.book(t, s, c, "2026-11-20T10:00", price=1001.25, apply_tax=True, tax_rate=18)
        self.assertEqual(float(self.row(a, "2026-11-20")["tax_amount"]), 180.23)

    def test_paid_appointment_cannot_move_to_another_customer(self):
        t, s, c = self.seed()
        c2 = self.post("/api/customers", name="Meena", phone="9990002222").json()["id"]
        a = self.book(t, s, c, "2026-11-20T10:00")
        self.post(f"/api/appointments/{a}/payments", amount=500, method="cash")
        body = {"customer_id": c2, "therapist_id": t, "service_id": s, "start_at": "2026-11-20T10:00"}
        self.assertEqual(self.c.put(f"/api/appointments/{a}", json=body, headers=self.h).status_code, 409)
        body["customer_id"] = c
        self.assertEqual(self.c.put(f"/api/appointments/{a}", json=body, headers=self.h).status_code, 200)




class TestCheckoutAtCompletion(Base):
    """Completing a visit settles it: membership first, money for the rest, and any write-off; never "pay later"."""

    def book(self, t, s, c, when, **extra):
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at=when, **extra)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def row(self, aid):
        return self.c.get(f"/api/appointments?id={aid}", headers=self.h).json()[0]

    def status(self, aid, **body):
        return self.c.patch(f"/api/appointments/{aid}/status", json=body, headers=self.h)

    def test_completing_with_money_due_needs_a_payment_or_a_write_off(self):
        t, s, c = self.seed()
        a = self.book(t, s, c, f"{spa_today()}T10:00")
        r = self.status(a, status="completed")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("2000.00 is still due", r.json()["detail"])
        self.assertEqual(self.row(a)["status"], "booked")  # nothing changed
        r = self.status(a, status="completed", collect_amount=1500, collect_method="cash")
        self.assertEqual(r.status_code, 409, r.text)  # part payment alone leaves money due
        self.assertEqual(self.c.get(f"/api/customers/{c}", headers=self.h).json()["appointments"][0]["paid_amount"], 0)
        r = self.status(a, status="completed", collect_amount=2000, collect_method="upi")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((self.row(a)["payment_status"], self.row(a)["balance_due"]), ("paid", 0.0))

    def test_advance_at_booking_leaves_only_the_rest_to_collect(self):
        t, s, c = self.seed()
        a = self.book(t, s, c, f"{spa_today()}T10:00")
        self.assertEqual(self.post(f"/api/appointments/{a}/payments", amount=500, method="cash").status_code, 201)
        self.assertEqual(self.status(a, status="completed", collect_amount=1600, collect_method="cash").status_code, 409)
        r = self.status(a, status="completed", collect_amount=1500, collect_method="cash")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["payment"]["balance_due"], 0.0)

    def test_short_membership_then_cash_then_write_off_in_one_checkout(self):
        t, s, c = self.seed()
        self.post(f"/api/customers/{c}/plans", name="Wallet", plan_type="rupees", amount=500)
        day = spa_today()
        a = self.book(t, s, c, f"{day}T10:00")
        body = dict(status="completed", plan_type="rupees", partial=True, collect_amount=1400, collect_method="cash")
        self.assertEqual(self.status(a, **body, waive_amount=100).status_code, 422)  # a write-off needs a reason
        self.assertEqual(self.status(a, **body, waive_amount=200, waive_reason="Rounded off").status_code, 409)  # more than due
        r = self.status(a, **body, waive_amount=100, waive_reason="Rounded off")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["plan_deduction"]["amount"], r.json()["payment"]["balance_due"], r.json()["waived"]),
                         (500.0, 100.0, 100.0))
        row = self.row(a)
        self.assertEqual((row["payment_status"], row["balance_due"], float(row["waived_amount"]), row["waived_reason"]),
                         ("paid", 0.0, 100.0, "Rounded off"))
        rep = self.c.get(f"/api/reports/summary?month={day[:7]}", headers=self.h).json()
        # the 500 wallet was sold (and paid) this month too, so it is in both billed and collected
        self.assertEqual((rep["paid_by_plan"], rep["waived"], rep["billed"], rep["collected"]), (500.0, 100.0, 1900.0, 1900.0))
        self.assertEqual(self.c.get("/api/dues", headers=self.h).json()["totals"]["total_due"], 0)

    def test_reopening_undoes_the_write_off(self):
        t, s, c = self.seed()
        a = self.book(t, s, c, f"{spa_today()}T10:00")
        r = self.status(a, status="completed", waive_amount=2000, waive_reason="Complimentary")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.status(a, status="booked").status_code, 200)
        row = self.row(a)
        self.assertEqual((float(row["waived_amount"]), row["waived_reason"], row["balance_due"]), (0.0, None, 2000.0))

    def test_write_off_and_payment_only_at_completion(self):
        t, s, c = self.seed()
        a = self.book(t, s, c, f"{spa_today()}T10:00")
        self.assertEqual(self.status(a, status="no_show", waive_amount=10, waive_reason="x y").status_code, 422)

    def test_saving_a_visit_of_today_as_completed_must_collect_but_old_records_may_owe(self):
        t, s, c = self.seed()
        today = spa_today()
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at=f"{today}T11:00", complete_now=True)
        self.assertEqual(r.status_code, 409, r.text)
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at=f"{today}T11:00", complete_now=True,
                      collect_amount=2000, collect_method="cash")
        self.assertEqual(r.status_code, 201, r.text)
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-01-05T11:00", complete_now=True)
        self.assertEqual(r.status_code, 201, r.text)

    def test_payment_method_chosen_at_booking_is_kept(self):
        t, s, c = self.seed()
        a = self.book(t, s, c, "2026-11-20T10:00", pay_method="upi")
        self.assertEqual(self.row(a)["pay_method"], "upi")
        body = {"customer_id": c, "therapist_id": t, "service_id": s, "start_at": "2026-11-20T11:00"}
        self.assertEqual(self.c.put(f"/api/appointments/{a}", json=body, headers=self.h).status_code, 200)
        self.assertEqual(self.row(a)["pay_method"], "upi")  # an edit without it keeps it
        self.assertEqual(self.c.put(f"/api/appointments/{a}", json={**body, "pay_method": "cash"}, headers=self.h).status_code, 200)
        self.assertEqual(self.row(a)["pay_method"], "cash")

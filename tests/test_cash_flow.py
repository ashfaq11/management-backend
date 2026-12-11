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
        self.c.patch(f"/api/appointments/{a}/status", json={"status": "completed"}, headers=self.h)
        month = day[:7]
        rep = self.c.get(f"/api/reports/summary?month={month}", headers=self.h).json()
        self.assertEqual((rep["revenue"], rep["billed"], rep["collected"]), (2000.0, 2000.0, 0.0))  # unpaid is billed, not money in
        pid = self.post(f"/api/appointments/{a}/payments", amount=1000, method="cash").json()["id"]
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
                         json={"status": "completed", "plan_type": "rupees", "partial": True}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["plan_deduction"]["balance_due"], 1500.0)
        self.assertEqual(self.post(f"/api/appointments/{a}/payments", amount=1500, method="upi").status_code, 201)
        row = self.row(a, day)
        self.assertEqual((row["payment_status"], row["balance_due"]), ("paid", 0.0))
        rep = self.c.get(f"/api/reports/summary?month={day[:7]}", headers=self.h).json()
        self.assertEqual(rep["paid_by_plan"], 500.0)

    def test_plan_covering_price_still_shows_tax_due(self):
        t, s, c = self.seed()
        self.post(f"/api/customers/{c}/plans", name="Wallet", plan_type="rupees", amount=3000)
        a = self.book(t, s, c, "2026-11-20T10:00", apply_tax=True, tax_rate=18)
        r = self.c.patch(f"/api/appointments/{a}/status", json={"status": "completed", "plan_type": "rupees"}, headers=self.h)
        self.assertEqual(r.json()["plan_deduction"]["balance_due"], 360.0)
        self.assertEqual(self.row(a, "2026-11-20")["balance_due"], 360.0)
        self.assertEqual(self.post(f"/api/appointments/{a}/payments", amount=360, method="cash").status_code, 201)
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



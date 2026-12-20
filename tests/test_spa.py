import os
import re
import threading
import unittest
import uuid
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
from fastapi.testclient import TestClient

from app.main import create_app

DSN = os.environ.get("TEST_PG_DSN")  # e.g. postgresql://management:management@localhost:5432/management (needs CREATE SCHEMA rights)


def spa_today() -> str:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()


@unittest.skipUnless(DSN, "set TEST_PG_DSN to run the tests against a Postgres database")
class Base(unittest.TestCase):
    def setUp(self):
        self.schema = "t_" + uuid.uuid4().hex[:12]  # every test gets its own throwaway schema
        with patch.dict(os.environ, {"ADMIN_PASSWORD": "TestAdmin!2345", "SUPERADMIN_PASSWORD": "TestSuper!2345"}):
            self.app = create_app(DSN, self.schema)
        self.c = TestClient(self.app)
        tok = self.c.post("/api/auth/login", json={"username": "admin", "password": "TestAdmin!2345"}).json()["token"]
        self.h = {"Authorization": f"Bearer {tok}"}
        raw = self.c.post
        n = iter(range(1, 10_000))

        def post(url, json=None, headers=None, **kw):
            # Custom plans are switched off: tests that sold one as admin now sell a matching package and assign it.
            m = re.fullmatch(r"/api/customers/(\d+)/plans", url)
            if m and headers == self.h and json and "plan_type" in json:
                price = json.get("price_paid")
                if price is None:
                    price = json["amount"] if json["plan_type"] == "rupees" else 0
                k = raw("/api/plan-packages", json={"name": f"{json.get('name', 'Plan')} #{next(n)}", "plan_type": json["plan_type"],
                                                    "amount": json["amount"], "price": price}, headers=headers).json()["id"]
                paid = json.get("paid", True)
                r = raw(f"/api/customers/{m.group(1)}/plans/assign",
                        json={"package_id": k, "paid": paid, "payment_method": json.get("payment_method", "cash") if paid else None},
                        headers=headers)
                if r.status_code == 201 and json.get("expires_on"):
                    pid = r.json()["id"]
                    self.c.put(f"/api/customers/{m.group(1)}/plans/{pid}",
                               json={"name": json.get("name", "Plan"), "expires_on": json["expires_on"]}, headers=headers)
                return r
            if url == "/api/spas" and json is not None:
                json = {"contact_phone": "9990001234", "address": "1 Main Road, Town", "rooms": 3, "therapist_count": 2,
                        "owner_name": "Owner", "owner_phone": "9990005678", **json}
            return raw(url, json=json, headers=headers, **kw)
        self.c.post = post

    def tearDown(self):
        self.app.state.db.close()
        with psycopg.connect(DSN, autocommit=True) as c:
            c.execute(f"DROP SCHEMA {self.schema} CASCADE")

    def post(self, url, **j):
        if re.search(r"/plans(/assign|/\d+/topup)?$|/api/expenses$", url):
            j.setdefault("payment_method", "cash")
        return self.c.post(url, json=j, headers=self.h)

    def done(self, aid, **body):
        """Complete an appointment the way the till does: what is still due is collected in cash unless said otherwise."""
        if not ({"plan_type", "collect_amount", "waive_amount"} & set(body)):
            due = self.c.get(f"/api/appointments?id={aid}", headers=self.h).json()[0]["balance_due"]
            if float(due) > 0:
                body.update(collect_amount=float(due), collect_method="cash")
        return self.c.patch(f"/api/appointments/{aid}/status", json={"status": "completed", **body}, headers=self.h)

    def seed(self, pct=10, salary=20000):
        t = self.post("/api/therapists", name="Asha", fixed_salary=salary, incentive_percent=pct).json()["id"]
        s = self.post("/api/services", name="Massage", price=2000, duration_min=60).json()["id"]
        c = self.post("/api/customers", name="Ravi", phone="9990001111").json()["id"]
        return t, s, c


class TestHourlyIncentive(Base):
    def _month(self, rate, need, n, min_hours=0):
        t = self.post("/api/therapists", name="Asha", fixed_salary=1000, incentive_percent=0,
                      hourly_rate=rate, hourly_min_appointments=need, hourly_min_hours=min_hours).json()["id"]
        s = self.post("/api/services", name="Massage", price=100, duration_min=90).json()["id"]
        c = self.post("/api/customers", name="Ravi", phone="9990001111").json()["id"]
        for i in range(n):
            a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                          start_at=f"2026-11-{10 + i:02d}T10:00").json()["id"]
            self.done(a)
        return t

    def test_rate_times_completed_hours(self):
        t = self._month(30, 0, 2)  # 2 x 90 min = 3 h x 30
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["hours"], p["hourly_incentive"], p["hourly_qualified"], p["net_pay"]), (3.0, 90.0, True, 1090.0))
        inc = self.c.get("/api/reports/incentives?month=2026-11", headers=self.h).json()
        self.assertEqual(inc["total_incentive"], 90.0)

    def test_minimum_appointments_gate(self):
        t = self._month(30, 3, 2)  # needs 3, did 2
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["hours"], p["hourly_qualified"], p["hourly_incentive"], p["net_pay"]), (3.0, False, 0.0, 1000.0))
        self.assertTrue(self.c.get(f"/api/payroll/{t}/2026-11/pdf", headers=self.h).content.startswith(b"%PDF"))

    def test_minimum_hours_gate_and_none(self):
        t = self._month(30, 0, 2, min_hours=4)  # 3 h done, needs 4
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["hourly_qualified"], p["hourly_incentive"]), (False, 0.0))
        self.c.put(f"/api/therapists/{t}", json={"name": "Asha", "fixed_salary": 1000, "incentive_percent": 0, "hourly_rate": 30,
                                                "hourly_min_hours": 3}, headers=self.h)
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["hourly_qualified"], p["hourly_incentive"]), (True, 90.0))

    def test_gate_met_pays(self):
        t = self._month(30, 2, 2)
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["hourly_qualified"], p["hourly_incentive"]), (True, 90.0))


class TestMembershipOnAppointments(Base):
    def test_list_carries_membership_for_messages(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-10T10:00").json()["id"]
        self.assertIsNone(self.c.get(f"/api/appointments?id={a}", headers=self.h).json()[0]["membership_id"])
        pid = self.post(f"/api/customers/{c}/plans/import", name="Plus", plan_type="hours", purchased_amount=10,
                        purchased_on="2026-11-01", price_paid=8000, payment_method="cash", sessions=[]).json()["id"]
        row = self.c.get(f"/api/appointments?id={a}", headers=self.h).json()[0]
        self.assertEqual((row["membership_id"], row["membership_unit"], float(row["membership_left"])), (pid, "hours", 10.0))
        self.c.patch(f"/api/appointments/{a}/status", json={"status": "completed", "plan_type": "hours"}, headers=self.h)
        row = self.c.get(f"/api/appointments?id={a}", headers=self.h).json()[0]
        self.assertEqual((row["membership_id"], float(row["membership_left"])), (pid, 9.0))

    def test_message_templates_can_be_saved(self):
        r = self.c.put("/api/spa/templates", json={"confirmation": "Hi {name}", "thankyou": "Thanks {name}", "dues": "Pay"}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(set(r.json()), {"confirmation", "thankyou", "dues"})


class TestAuth(Base):
    def test_requires_login(self):
        self.assertEqual(self.c.get("/api/customers").status_code, 401)

    def test_bad_password(self):
        r = self.c.post("/api/auth/login", json={"username": "admin", "password": "nope"})
        self.assertEqual(r.status_code, 401)

    def test_logout_kills_token(self):
        self.assertEqual(self.c.post("/api/auth/logout", headers=self.h).status_code, 204)
        self.assertEqual(self.c.get("/api/auth/me", headers=self.h).status_code, 401)

    def test_staff_cannot_see_payroll(self):
        self.post("/api/users", username="front", password="frontdesk1", role="staff")
        tok = self.c.post("/api/auth/login", json={"username": "front", "password": "frontdesk1"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        self.assertEqual(self.c.get("/api/reports/incentives?month=2026-11", headers=h).status_code, 403)
        self.assertEqual(self.c.get("/api/customers", headers=h).status_code, 200)


class TestFlow(Base):
    def test_spa_logo_is_scoped_and_validated(self):
        logo = "data:image/png;base64,aGVsbG8="
        saved = self.c.put("/api/spa/logo", json={"logo_data_url": logo}, headers=self.h)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.c.get("/api/spa/logo", headers=self.h).json()["logo_data_url"], logo)
        bad = self.c.put("/api/spa/logo", json={"logo_data_url": "https://example.com/logo.png"}, headers=self.h)
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.c.put("/api/spa/logo", json={"logo_data_url": None}, headers=self.h).status_code, 200)
        self.assertIsNone(self.c.get("/api/spa/logo", headers=self.h).json()["logo_data_url"])

    def test_duplicate_phone(self):
        self.seed()
        self.assertEqual(self.post("/api/customers", name="X", phone="9990001111").status_code, 409)

    def test_overlap_rejected_but_back_to_back_ok(self):
        t, s, c = self.seed()
        a = dict(customer_id=c, therapist_id=t, service_id=s)
        self.assertEqual(self.post("/api/appointments", start_at="2026-11-10T10:00", **a).status_code, 201)
        self.assertEqual(self.post("/api/appointments", start_at="2026-11-10T10:30", **a).status_code, 409)
        self.assertEqual(self.post("/api/appointments", start_at="2026-11-10T11:00", **a).status_code, 201)

    def test_cancelled_frees_slot(self):
        t, s, c = self.seed()
        a = dict(customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-10T10:00")
        aid = self.post("/api/appointments", **a).json()["id"]
        self.c.patch(f"/api/appointments/{aid}/status", json={"status": "cancelled"}, headers=self.h)
        self.assertEqual(self.post("/api/appointments", **a).status_code, 201)

    def test_onboarding_with_first_appointment(self):
        t, s, _ = self.seed()
        r = self.post("/api/onboarding", name="Meena", phone="8880002222",
                      first_appointment=dict(customer_id=0, therapist_id=t, service_id=s,
                                             start_at="2026-11-12T15:00"))
        self.assertEqual(r.status_code, 201)
        body = r.json()
        self.assertIsNotNone(body["appointment_id"])
        det = self.c.get(f"/api/customers/{body['customer_id']}", headers=self.h).json()
        self.assertEqual(len(det["appointments"]), 1)

    def test_onboarding_rolls_back_on_clash(self):
        t, s, c = self.seed()
        self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-12T15:00")
        r = self.post("/api/onboarding", name="Meena", phone="8880002222",
                      first_appointment=dict(customer_id=0, therapist_id=t, service_id=s,
                                             start_at="2026-11-12T15:00"))
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(self.c.get("/api/customers?q=8880002222", headers=self.h).json()), 0)


class TestPayroll(Base):
    def test_salary_plus_incentive_only_completed(self):
        t, s, c = self.seed(pct=10, salary=20000)
        ids = []
        for hr in ("09", "11", "13", "15"):
            ids.append(self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                                 start_at=f"2026-11-10T{hr}:00").json()["id"])
        for i, st in zip(ids, ["completed", "completed", "cancelled", "booked"]):
            if st == "completed":
                self.done(i)
            else:
                self.c.patch(f"/api/appointments/{i}/status", json={"status": st}, headers=self.h)
        # a completed one in another month must not count
        o = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-10-31T10:00").json()["id"]
        self.done(o)
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["services_count"], p["service_revenue"], p["incentive"], p["net_pay"]),
                         (2, 4000.0, 400.0, 20400.0))
        inc = self.c.get("/api/reports/incentives?month=2026-11", headers=self.h).json()
        self.assertEqual(inc["total_payroll"], 20400.0)

    def test_extra_incentives(self):
        t, s, c = self.seed(pct=10, salary=20000)
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T09:00").json()["id"]
        self.done(a)
        b1 = self.post("/api/bonuses", therapist_id=t, on_date="2026-11-14", amount=500, note="Festival bonus")
        self.assertEqual(b1.status_code, 201)
        self.post("/api/bonuses", therapist_id=t, on_date="2026-11-10", amount=150, appointment_id=a)
        self.post("/api/bonuses", therapist_id=t, on_date="2026-12-01", amount=999)  # next month
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["incentive"], p["extra_incentive"], p["net_pay"], len(p["bonuses"])), (200.0, 650.0, 20850.0, 2))
        self.assertTrue(self.c.get(f"/api/payroll/{t}/2026-11/pdf", headers=self.h).content.startswith(b"%PDF"))
        inc = self.c.get("/api/reports/incentives?month=2026-11", headers=self.h).json()
        self.assertEqual((inc["total_incentive"], inc["total_payroll"]), (850.0, 20850.0))
        listed = self.c.get(f"/api/bonuses?month=2026-11&therapist_id={t}", headers=self.h).json()
        self.assertEqual([x["amount"] for x in listed], [500.0, 150.0])
        self.assertEqual(self.c.delete(f"/api/bonuses/{b1.json()['id']}", headers=self.h).status_code, 204)
        self.assertEqual(self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()["extra_incentive"], 150.0)
        self.assertEqual(self.post("/api/bonuses", therapist_id=t, on_date="2026-11-14", amount=0).status_code, 422)

    def test_price_override_and_snapshot(self):
        t, s, c = self.seed(pct=10)
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T09:00", price=1500).json()["id"]
        self.done(a)
        self.c.put(f"/api/services/{s}", json=dict(name="Massage", price=9999), headers=self.h)
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual(p["service_revenue"], 1500.0)

    def test_pdf(self):
        t, s, c = self.seed()
        r = self.c.get(f"/api/payroll/{t}/2026-11/pdf", headers=self.h)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"%PDF"))

    def test_bad_month(self):
        t, *_ = self.seed()
        self.assertEqual(self.c.get(f"/api/payroll/{t}/2026-13", headers=self.h).status_code, 422)

    def test_duration_override(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T09:00", duration_min=90).json()["id"]
        # 90 minutes: 10:00 now clashes, 10:30 does not
        self.assertEqual(self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                                   start_at="2026-11-10T10:00").status_code, 409)
        self.assertEqual(self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                                   start_at="2026-11-10T10:30").status_code, 201)
        body = dict(customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-10T08:00")
        self.assertEqual(self.c.put(f"/api/appointments/{a}", json=body, headers=self.h).status_code, 200)
        row = [x for x in self.c.get("/api/appointments?date=2026-11-10", headers=self.h).json() if x["id"] == a][0]
        self.assertEqual(row["duration_min"], 90)  # kept when not given
        self.c.put(f"/api/appointments/{a}", json={**body, "duration_min": 45}, headers=self.h)
        row = [x for x in self.c.get("/api/appointments?date=2026-11-10", headers=self.h).json() if x["id"] == a][0]
        self.assertEqual(row["duration_min"], 45)

    def test_summary(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T09:00").json()["id"]
        self.done(a)
        r = self.c.get("/api/reports/summary?month=2026-11", headers=self.h).json()
        self.assertEqual(r["revenue"], 2000.0)

    def test_summary_details_by_therapist(self):
        t, s, c = self.seed()
        t2 = self.post("/api/therapists", name="Meena", fixed_salary=0, incentive_percent=5).json()["id"]
        s2 = self.post("/api/services", name="Facial", duration_min=30, price=800).json()["id"]
        done = [(t, s, "09"), (t, s2, "11"), (t2, s, "09"), (t, s, "13")]
        for th, sv, hr in done:
            a = self.post("/api/appointments", customer_id=c, therapist_id=th, service_id=sv,
                          start_at=f"2026-11-12T{hr}:00").json()["id"]
            self.done(a)
        # booked (not done) does not count as revenue
        self.post("/api/appointments", customer_id=c, therapist_id=t2, service_id=s2, start_at="2026-11-13T09:00")
        r = self.c.get("/api/reports/summary?month=2026-11", headers=self.h).json()
        self.assertEqual((r["revenue"], r["services_count"], len(r["lines"])), (6800.0, 4, 4))
        first = r["by_therapist"][0]
        self.assertEqual((first["therapist_id"], first["count"], first["revenue"]), (t, 3, 4800.0))
        self.assertEqual([(x["service"], x["count"], x["revenue"]) for x in first["services"]],
                         [("Massage", 2, 4000.0), ("Facial", 1, 800.0)])
        self.assertEqual({x["therapist"] for x in r["lines"]}, {"Asha", "Meena"})
        one = self.c.get(f"/api/reports/summary?month=2026-11&therapist_id={t2}", headers=self.h).json()
        self.assertEqual((one["revenue"], one["services_count"], len(one["by_therapist"])), (2000.0, 1, 1))
        self.assertEqual(sum(x["count"] for x in one["by_status"]), 2)  # the booked one shows in by_status
        for q in ("", f"&therapist_id={t2}"):
            pdf = self.c.get(f"/api/reports/summary/pdf?month=2026-11{q}", headers=self.h)
            self.assertEqual(pdf.status_code, 200)
            self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertIn("Meena", self.c.get(f"/api/reports/summary/pdf?month=2026-11&therapist_id={t2}",
                                          headers=self.h).headers["content-disposition"])
        rng = self.c.get("/api/reports/summary?from=2026-11-12&to=2026-11-12", headers=self.h).json()
        self.assertEqual((rng["revenue"], rng["from"], rng["to"]), (6800.0, "2026-11-12", "2026-11-12"))
        self.assertEqual(self.c.get("/api/reports/summary?from=2026-11-13&to=2026-11-30", headers=self.h).json()["revenue"], 0.0)
        self.assertEqual(self.c.get("/api/reports/summary?from=2026-11-13", headers=self.h).status_code, 422)
        self.assertEqual(self.c.get("/api/reports/summary?from=2026-11-13&to=2026-11-01", headers=self.h).status_code, 422)
        self.assertTrue(self.c.get("/api/reports/summary/pdf?from=2026-11-01&to=2026-11-15", headers=self.h).content.startswith(b"%PDF"))
        by_svc = self.c.get(f"/api/reports/summary?month=2026-11&service_id={s2}", headers=self.h).json()
        self.assertEqual((by_svc["revenue"], by_svc["services_count"]), (800.0, 1))
        by_cust = self.c.get(f"/api/reports/summary?month=2026-11&customer_id={c}&therapist_id={t}", headers=self.h).json()
        self.assertEqual(by_cust["services_count"], 3)
        csv_ = self.c.get(f"/api/reports/summary/csv?month=2026-11&therapist_id={t}", headers=self.h)
        self.assertEqual(csv_.status_code, 200)
        text = csv_.content.decode("utf-8-sig").splitlines()
        self.assertEqual(text[0], "Date,Time,Customer,Service,Therapist,Minutes,Price")
        self.assertEqual(len(text), 6)
        self.assertTrue(text[-2].startswith("Total,,,,,") and text[-2].endswith(",4800.00"))
        rep = self.c.get(f"/api/reports/summary?month=2026-11&therapist_id={t}", headers=self.h).json()
        self.assertEqual(rep["minutes"], sum(x["duration_min"] for x in rep["lines"]))
        self.assertEqual(rep["by_therapist"][0]["minutes"], rep["minutes"])
        self.assertIn("Asha", csv_.headers["content-disposition"])
        self.assertEqual(self.c.get("/api/reports/summary/pdf?month=2026-11&therapist_id=99999",
                                    headers=self.h).status_code, 404)


class TestCors(Base):
    def test_ui_origin_allowed(self):
        r = self.c.options("/api/auth/login", headers={"Origin": "http://localhost:4200",
                           "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"})
        self.assertEqual(r.headers.get("access-control-allow-origin"), "http://localhost:4200")


class TestEdits(Base):
    def put(self, url, **j):
        return self.c.put(url, json=j, headers=self.h)

    def test_edit_customer_and_phone_conflict(self):
        _, _, c = self.seed()
        d = self.post("/api/customers", name="Other", phone="7770001111").json()["id"]
        self.assertEqual(self.put(f"/api/customers/{c}", name="Ravi K", phone="9990001111").status_code, 200)
        self.assertEqual(self.c.get(f"/api/customers/{c}", headers=self.h).json()["name"], "Ravi K")
        self.assertEqual(self.put(f"/api/customers/{d}", name="Other", phone="9990001111").status_code, 409)

    def test_edit_therapist_changes_future_pay_rule(self):
        t, *_ = self.seed()
        self.put(f"/api/therapists/{t}", name="Asha", fixed_salary=25000, incentive_percent=12, is_active=True)
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["fixed_salary"], p["incentive_percent"]), (25000.0, 12.0))

    def test_edit_appointment_reschedule_keeps_price_and_ignores_self_clash(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T10:00", price=1500).json()["id"]
        body = dict(customer_id=c, therapist_id=t, service_id=s, notes="moved")
        # overlaps its own old slot: must be allowed
        self.assertEqual(self.put(f"/api/appointments/{a}", start_at="2026-11-10T10:30", **body).status_code, 200)
        row = self.c.get("/api/appointments?date=2026-11-10", headers=self.h).json()[0]
        self.assertEqual((row["start_at"], row["price"], row["notes"]), ("2026-11-10T10:30", 1500.0, "moved"))

    def test_edit_appointment_clash_and_service_price(self):
        t, s, c = self.seed()
        s2 = self.post("/api/services", name="Facial", price=800, duration_min=30).json()["id"]
        self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-10T10:00")
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T12:00").json()["id"]
        body = dict(customer_id=c, therapist_id=t, service_id=s)
        self.assertEqual(self.put(f"/api/appointments/{a}", start_at="2026-11-10T10:30", **body).status_code, 409)
        body["service_id"] = s2  # new service -> its list price
        self.assertEqual(self.put(f"/api/appointments/{a}", start_at="2026-11-10T12:00", **body).status_code, 200)
        rows = self.c.get("/api/appointments?date=2026-11-10", headers=self.h).json()
        self.assertEqual([r["price"] for r in rows if r["id"] == a], [800.0])

    def test_completed_appointment_cannot_be_edited(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T10:00").json()["id"]
        self.done(a)
        r = self.put(f"/api/appointments/{a}", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-10T11:00")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.put("/api/appointments/999", customer_id=c, therapist_id=t, service_id=s,
                                  start_at="2026-11-10T11:00").status_code, 404)


class TestUsers(Base):
    def login(self, u, p):
        r = self.c.post("/api/auth/login", json={"username": u, "password": p})
        return r, {"Authorization": f"Bearer {r.json().get('token', '')}"}

    def make_staff(self, name="front", pw="frontdesk1"):
        return self.post("/api/users", username=name, password=pw, role="staff").json()["id"]

    def test_list_users_admin_only_and_hides_hashes(self):
        self.make_staff()
        rows = self.c.get("/api/users", headers=self.h).json()
        self.assertEqual({r["username"] for r in rows}, {"admin", "front"})
        self.assertTrue(all("password_hash" not in r for r in rows))
        _, h = self.login("front", "frontdesk1")
        self.assertEqual(self.c.get("/api/users", headers=h).status_code, 403)

    def test_deactivate_user_blocks_login_and_kills_session(self):
        uid = self.make_staff()
        _, h = self.login("front", "frontdesk1")
        self.assertEqual(self.c.get("/api/customers", headers=h).status_code, 200)
        r = self.c.put(f"/api/users/{uid}", json={"role": "staff", "is_active": False}, headers=self.h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get("/api/customers", headers=h).status_code, 401)
        self.assertEqual(self.login("front", "frontdesk1")[0].status_code, 401)

    def test_admin_manages_staff_only(self):
        uid = self.make_staff()
        r = self.c.put(f"/api/users/{uid}", json={"role": "admin", "is_active": True}, headers=self.h)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.post("/api/users", username="boss2", password="boss12345", role="admin").status_code, 403)

    def test_cannot_lock_yourself_out(self):
        me = self.c.get("/api/auth/me", headers=self.h).json()["id"]
        for body in ({"role": "staff", "is_active": True}, {"role": "admin", "is_active": False}):
            self.assertIn(self.c.put(f"/api/users/{me}", json=body, headers=self.h).status_code, (400, 403))

    def test_admin_reset_password_revokes_sessions(self):
        uid = self.make_staff()
        _, h = self.login("front", "frontdesk1")
        r = self.c.post(f"/api/users/{uid}/password", json={"password": "brandnew99"}, headers=self.h)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(self.c.get("/api/customers", headers=h).status_code, 401)
        self.assertEqual(self.login("front", "frontdesk1")[0].status_code, 401)
        self.assertEqual(self.login("front", "brandnew99")[0].status_code, 200)
        self.assertEqual(self.c.post("/api/users/999/password", json={"password": "brandnew99"}, headers=self.h).status_code, 404)

    def test_change_own_password(self):
        self.make_staff()
        _, h1 = self.login("front", "frontdesk1")
        _, h2 = self.login("front", "frontdesk1")  # another device
        bad = self.c.post("/api/auth/password", json={"current_password": "x", "new_password": "newpass123"}, headers=h1)
        self.assertEqual(bad.status_code, 400)
        short = self.c.post("/api/auth/password", json={"current_password": "frontdesk1", "new_password": "short"}, headers=h1)
        self.assertEqual(short.status_code, 422)
        ok = self.c.post("/api/auth/password", json={"current_password": "frontdesk1", "new_password": "newpass123"}, headers=h1)
        self.assertEqual(ok.status_code, 204)
        self.assertEqual(self.c.get("/api/auth/me", headers=h1).status_code, 200)   # this device stays in
        self.assertEqual(self.c.get("/api/auth/me", headers=h2).status_code, 401)   # others signed out
        self.assertEqual(self.login("front", "newpass123")[0].status_code, 200)


class TestPostgres(Base):
    def booking(self, t, s, c, start="2026-11-10T10:00"):
        return self.c.post("/api/appointments", headers=self.h,
                           json=dict(customer_id=c, therapist_id=t, service_id=s, start_at=start))

    def test_concurrent_bookings_only_one_wins(self):
        """The database, not the app, refuses a double booking - so it holds across processes too."""
        t, s, c = self.seed()
        codes, gate = [], threading.Barrier(8)

        def go():
            gate.wait()
            codes.append(self.booking(t, s, c).status_code)
        th = [threading.Thread(target=go) for _ in range(8)]
        [x.start() for x in th]; [x.join() for x in th]
        self.assertEqual(sorted(codes), [201] + [409] * 7)

    def test_reopening_a_cancelled_slot_someone_took_is_refused(self):
        t, s, c = self.seed()
        a = self.booking(t, s, c).json()["id"]
        self.c.patch(f"/api/appointments/{a}/status", json={"status": "cancelled"}, headers=self.h)
        self.assertEqual(self.booking(t, s, c).status_code, 201)  # someone else takes the freed slot
        r = self.c.patch(f"/api/appointments/{a}/status", json={"status": "booked"}, headers=self.h)
        self.assertEqual(r.status_code, 409)

    def test_username_is_case_insensitive(self):
        self.assertEqual(self.post("/api/users", username="ADMIN", password="whatever123").status_code, 409)
        r = self.c.post("/api/auth/login", json={"username": "Admin", "password": "TestAdmin!2345"})
        self.assertEqual(r.status_code, 200)

    def test_service_name_unique_ignoring_case(self):
        self.post("/api/services", name="Massage", price=1)
        self.assertEqual(self.post("/api/services", name="massage", price=2).status_code, 409)

    def test_bad_dates_are_422_not_500(self):
        r = self.post("/api/customers", name="X", phone="5551234567", dob="31-12-1990")
        self.assertEqual(r.status_code, 422)
        ok = self.post("/api/customers", name="X", phone="5551234567", dob="1990-12-31")
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(self.c.get(f"/api/customers/{ok.json()['id']}", headers=self.h).json()["dob"], "1990-12-31")

    def test_search_is_case_insensitive_and_escapes_wildcards(self):
        self.seed()
        self.assertEqual(len(self.c.get("/api/customers?q=rav", headers=self.h).json()), 1)
        self.assertEqual(len(self.c.get("/api/customers?q=%25", headers=self.h).json()), 0)

    def test_money_roundtrips_exactly(self):
        t, s, c = self.seed(pct=7.5)
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-10T09:00", price=333.33).json()["id"]
        self.done(a)
        p = self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()
        self.assertEqual((p["service_revenue"], p["incentive"]), (333.33, 25.0))  # 24.99975 -> 25.00

    def test_month_boundaries_are_half_open(self):
        t, s, c = self.seed()
        for start in ("2026-10-31T23:00", "2026-11-01T00:00", "2026-11-30T23:00", "2026-12-01T00:00"):
            a = self.booking(t, s, c, start).json()["id"]
            self.done(a)
        self.assertEqual(self.c.get(f"/api/payroll/{t}/2026-11", headers=self.h).json()["services_count"], 2)

    def test_december_rolls_into_next_year(self):
        t, s, c = self.seed()
        a = self.booking(t, s, c, "2026-12-31T20:00").json()["id"]
        self.done(a)
        self.assertEqual(self.c.get(f"/api/payroll/{t}/2026-12", headers=self.h).json()["services_count"], 1)

    def test_timestamps_render_as_iso_strings(self):
        _, _, c = self.seed()
        row = self.c.get(f"/api/customers/{c}", headers=self.h).json()
        self.assertRegex(row["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")

    def test_schemas_are_isolated_and_migrations_idempotent(self):
        from app.migrate import migrate
        self.assertEqual(migrate(DSN, self.schema), [])  # already applied
        other = "t_" + uuid.uuid4().hex[:12]
        with patch.dict(os.environ, {"ADMIN_PASSWORD": "TestAdmin!2345", "SUPERADMIN_PASSWORD": "TestSuper!2345"}):
            app2 = create_app(DSN, other)
        try:
            self.seed()
            self.assertEqual(app2.state.db.one("SELECT COUNT(*) AS n FROM customers")["n"], 0)
        finally:
            app2.state.db.close()
            with psycopg.connect(DSN, autocommit=True) as c:
                c.execute(f"DROP SCHEMA {other} CASCADE")

    def test_health_checks_the_database(self):
        self.assertEqual(self.c.get("/api/health").json(), {"ok": True})

    def test_rejects_unsafe_schema_name(self):
        with self.assertRaises(ValueError):
            create_app(DSN, "x; drop table users")

    def _fresh_app(self, env):
        """create_app on a new schema with exactly these bootstrap variables (others removed); returns (app, schema)."""
        schema = "t_" + uuid.uuid4().hex[:12]
        self.addCleanup(self._drop_schema, schema)
        with patch.dict(os.environ, env):
            for k in ("ADMIN_PASSWORD", "SUPERADMIN_PASSWORD", "SUPERADMIN_USER"):
                if k not in env:
                    os.environ.pop(k, None)
            app = create_app(DSN, schema)
        self.addCleanup(app.state.db.close)
        return app, schema

    @staticmethod
    def _drop_schema(schema):
        with psycopg.connect(DSN, autocommit=True) as c:
            c.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

    def test_starts_without_superadmin_password(self):
        with self.assertLogs("spa", level="WARNING") as logs:
            app, _ = self._fresh_app({"ADMIN_PASSWORD": "TestAdmin!2345"})
        self.assertTrue(any("SUPERADMIN_PASSWORD" in m for m in logs.output))
        roles = [r["role"] for r in app.state.db.all("SELECT role FROM users ORDER BY id")]
        self.assertEqual(roles, ["admin"])
        c = TestClient(app)
        self.assertEqual(c.get("/api/health").json(), {"ok": True})
        self.assertEqual(c.post("/api/auth/login", json={"username": "admin", "password": "TestAdmin!2345"}).status_code, 200)

    def test_existing_install_without_superadmin_restarts(self):
        # an install created before superadmins existed, upgraded with an env file that lacks SUPERADMIN_PASSWORD
        app, schema = self._fresh_app({"ADMIN_PASSWORD": "TestAdmin!2345"})
        app.state.db.close()
        with patch.dict(os.environ, {}):
            for k in ("ADMIN_PASSWORD", "SUPERADMIN_PASSWORD"):
                os.environ.pop(k, None)
            again = create_app(DSN, schema)
        self.addCleanup(again.state.db.close)
        self.assertEqual(again.state.db.one("SELECT COUNT(*) AS n FROM users WHERE role='superadmin'")["n"], 0)

    def test_superadmin_seeded_later_when_password_added(self):
        app, schema = self._fresh_app({"ADMIN_PASSWORD": "TestAdmin!2345"})
        app.state.db.close()
        with patch.dict(os.environ, {"SUPERADMIN_PASSWORD": "TestSuper!2345"}):
            os.environ.pop("ADMIN_PASSWORD", None)
            again = create_app(DSN, schema)
        self.addCleanup(again.state.db.close)
        r = TestClient(again).post("/api/auth/login", json={"username": "superadmin", "password": "TestSuper!2345"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["role"], "superadmin")

    def test_empty_database_still_requires_admin_password(self):
        with self.assertRaises(RuntimeError):
            self._fresh_app({"SUPERADMIN_PASSWORD": "TestSuper!2345"})



class TestPOS(Base):
    def test_pos_checkout_combines_appointment_retail_membership_tax_tip_and_split_tenders(self):
        t, service, customer = self.seed()
        product = self.post("/api/products", name="Massage oil", sku="OIL-1", category="Retail",
                            price=300, cost_price=100, stock_qty=5, low_stock_qty=1).json()["id"]
        package = self.post("/api/plan-packages", name="POS 5 Hours", plan_type="hours",
                            amount=5, price=1200, validity_days=30).json()["id"]
        appointment = self.post("/api/appointments", customer_id=customer, therapist_id=t, service_id=service,
                                start_at="2026-11-20T10:00").json()["id"]

        checkout = self.post("/api/pos/checkout", customer_id=customer, appointment_id=appointment,
                             products=[{"product_id": product, "quantity": 2}],
                             packages=[{"package_id": package}], discount_type="percent", discount_value=10,
                             tax_rate=5, tip_amount=100,
                             payments=[{"amount": 2000, "method": "cash"},
                                       {"amount": 1691, "method": "upi", "reference": "UPI-POS-1"}])
        self.assertEqual(checkout.status_code, 201, checkout.text)
        invoice = checkout.json()
        self.assertEqual(invoice["invoice_number"], "INV-000001")
        self.assertEqual((invoice["subtotal"], invoice["discount"], invoice["tax_amount"], invoice["tip_amount"], invoice["total"]),
                         (3800.0, 380.0, 171.0, 100.0, 3691.0))

        detail = self.c.get(f"/api/customers/{customer}", headers=self.h).json()
        self.assertEqual(detail["appointments"][0]["status"], "completed")
        self.assertEqual(detail["appointments"][0]["balance_due"], 0.0)
        self.assertEqual(detail["plans"][0]["balance"], 5.0)
        self.assertEqual(detail["plans"][0]["price_paid"], 1080.0)
        product_row = self.c.get("/api/products", headers=self.h).json()[0]
        self.assertEqual(product_row["stock_qty"], 3.0)

        invoice_pdf = self.c.get(f"/api/pos/sales/{invoice['id']}/invoice", headers=self.h)
        self.assertEqual(invoice_pdf.status_code, 200)
        self.assertTrue(invoice_pdf.content.startswith(b"%PDF"))
        payment_receipt = self.c.get(f"/api/payments/{invoice['payment_ids'][0]}/receipt", headers=self.h)
        self.assertEqual(payment_receipt.status_code, 200)
        self.assertTrue(payment_receipt.content.startswith(b"%PDF"))
        self.assertEqual(self.c.get(f"/api/pos/sales?received_on={spa_today()}", headers=self.h).json()[0]["invoice_number"],
                         invoice["invoice_number"])
        self.assertEqual(self.c.get(f"/api/pos/appointments?customer_id={customer}", headers=self.h).json(), [])
        activity = self.c.get(f"/api/payments?received_on={spa_today()}", headers=self.h).json()
        self.assertTrue(any(x["invoice_number"] == invoice["invoice_number"] for x in activity))
        refreshed_customer = self.c.get(f"/api/customers/{customer}", headers=self.h).json()
        self.assertTrue(any(x["invoice_number"] == invoice["invoice_number"] for x in refreshed_customer["payments"]))
        settlement = self.c.get(f"/api/payments/settlement?received_on={spa_today()}", headers=self.h).json()
        self.assertEqual(settlement["gross"], 3691.0)
        summary = self.c.get(f"/api/reports/summary?month={spa_today()[:7]}", headers=self.h).json()  # the sale is made now
        self.assertEqual((summary["retail_sales"], summary["retail_cost"], summary["retail_gross_margin"]),
                         (540.0, 200.0, 340.0))
        self.assertEqual(summary["product_lines"], [{
            "product": "Massage oil", "quantity": 2.0, "revenue": 540.0,
            "cost": 200.0, "gross_margin": 340.0,
        }])

    def test_pos_checkout_rolls_back_stock_and_appointment_when_tender_or_stock_fails(self):
        t, service, customer = self.seed()
        product = self.post("/api/products", name="One bottle", sku="ONE-1", price=500,
                            stock_qty=1).json()["id"]
        appointment = self.post("/api/appointments", customer_id=customer, therapist_id=t, service_id=service,
                                start_at="2026-11-21T10:00").json()["id"]
        too_many = self.post("/api/pos/checkout", customer_id=customer, appointment_id=appointment,
                             products=[{"product_id": product, "quantity": 2}],
                             payments=[{"amount": 3000, "method": "cash"}])
        self.assertEqual(too_many.status_code, 409, too_many.text)
        row = self.c.get("/api/appointments?date=2026-11-21", headers=self.h).json()[0]
        self.assertEqual(row["status"], "booked")
        self.assertEqual(self.c.get("/api/products", headers=self.h).json()[0]["stock_qty"], 1.0)

        wrong_tender = self.post("/api/pos/checkout", customer_id=customer, appointment_id=appointment,
                                 products=[{"product_id": product, "quantity": 1}],
                                 payments=[{"amount": 1, "method": "cash"}])
        self.assertEqual(wrong_tender.status_code, 422, wrong_tender.text)
        self.assertEqual(self.c.get("/api/products", headers=self.h).json()[0]["stock_qty"], 1.0)
        self.assertEqual(self.c.get("/api/appointments?date=2026-11-21", headers=self.h).json()[0]["status"], "booked")

    def test_membership_pos_refund_is_blocked_until_balance_can_be_reversed(self):
        customer = self.post("/api/customers", name="Member Refund", phone="9991234567").json()["id"]
        package = self.post("/api/plan-packages", name="Refundable 5 Hours", plan_type="hours",
                            amount=5, price=1200, validity_days=30).json()["id"]
        sale = self.post("/api/pos/checkout", customer_id=customer,
                         packages=[{"package_id": package}],
                         payments=[{"amount": 1200, "method": "cash"}])
        self.assertEqual(sale.status_code, 201, sale.text)
        payment_id = sale.json()["payment_ids"][0]
        refund = self.c.post(f"/api/payments/{payment_id}/refunds",
                             json={"amount": 1200, "reason": "Membership refund"}, headers=self.h)
        self.assertEqual(refund.status_code, 409, refund.text)
        detail = self.c.get(f"/api/customers/{customer}", headers=self.h).json()
        self.assertEqual(detail["plans"][0]["balance"], 5.0)
        settlement = self.c.get(f"/api/payments/settlement?received_on={spa_today()}", headers=self.h).json()
        self.assertEqual((settlement["gross"], settlement["refunds"], settlement["net"]),
                         (1200.0, 0.0, 1200.0))

    def test_split_tender_refunds_reconcile_to_net_settlement(self):
        product = self.post("/api/products", name="Refund test oil", sku="REF-1", price=300,
                            cost_price=100, stock_qty=4).json()["id"]
        sale = self.post("/api/pos/checkout", products=[{"product_id": product, "quantity": 1}],
                         payments=[{"amount": 100, "method": "cash"},
                                   {"amount": 200, "method": "upi"}])
        self.assertEqual(sale.status_code, 201, sale.text)
        payment_ids = sale.json()["payment_ids"]
        self.assertEqual(len(payment_ids), 2)
        first = self.c.post(f"/api/payments/{payment_ids[0]}/refunds",
                            json={"amount": 40, "reason": "Customer return"}, headers=self.h)
        second = self.c.post(f"/api/payments/{payment_ids[1]}/refunds",
                             json={"amount": 60, "reason": "Customer return"}, headers=self.h)
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        over = self.c.post(f"/api/payments/{payment_ids[0]}/refunds",
                           json={"amount": 61, "reason": "Over refund"}, headers=self.h)
        self.assertEqual(over.status_code, 409)
        settlement = self.c.get(f"/api/payments/settlement?received_on={spa_today()}", headers=self.h).json()
        self.assertEqual((settlement["gross"], settlement["refunds"], settlement["net"]),
                         (300.0, 100.0, 200.0))

    def test_pos_products_are_tenant_scoped_and_stock_cannot_go_negative(self):
        product = self.post("/api/products", name="Cream", price=150, stock_qty=2).json()["id"]
        adjust = self.c.post(f"/api/products/{product}/stock",
                             json={"quantity_delta": -3, "reason": "Incorrect count"}, headers=self.h)
        self.assertEqual(adjust.status_code, 409)
        self.assertEqual(self.c.get("/api/products", headers=self.h).json()[0]["stock_qty"], 2.0)

if __name__ == "__main__":
    unittest.main()


class TestTenancy(Base):
    def sa(self):
        tok = self.c.post("/api/auth/login", json={"username": "superadmin", "password": "TestSuper!2345"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}

    def test_spas_are_isolated(self):
        sa = self.sa()
        t1, sv1, cust1 = self.seed()
        r = self.c.post("/api/spas", json={"name": "Lotus", "admin_username": "lotus", "admin_password": "lotus12345"},
                        headers=sa)
        self.assertEqual(r.status_code, 201, r.text)
        spa2 = r.json()["id"]
        tok = self.c.post("/api/auth/login", json={"username": "lotus", "password": "lotus12345"}).json()["token"]
        h2 = {"Authorization": f"Bearer {tok}"}
        self.assertEqual(self.c.get("/api/customers", headers=h2).json(), [])
        self.assertEqual(self.c.get("/api/therapists", headers=h2).json(), [])
        # same phone is fine in another spa
        self.assertEqual(self.c.post("/api/customers", json={"name": "R", "phone": "9990001111"}, headers=h2).status_code, 201)
        cid1 = self.c.get("/api/customers", headers=self.h).json()[0]["id"]
        self.assertEqual(self.c.get(f"/api/customers/{cid1}", headers=h2).status_code, 404)
        # Resource IDs from another tenant must not be usable through POS endpoints.
        product1 = self.post("/api/products", name="Tenant one product", sku="TEN-1", price=100, stock_qty=2).json()["id"]
        self.post("/api/appointments", customer_id=cust1, therapist_id=t1, service_id=sv1,
                  start_at="2026-11-25T10:00")
        self.assertEqual(self.c.get(f"/api/pos/appointments?customer_id={cust1}", headers=h2).status_code, 404)
        foreign_checkout = self.c.post("/api/pos/checkout", headers=h2,
                                       json={"products":[{"product_id":product1,"quantity":1}],
                                             "payments":[{"amount":100,"method":"cash"}]})
        self.assertEqual(foreign_checkout.status_code, 404)
        self.assertEqual(self.c.get("/api/products", headers=h2).json(), [])
        sale1 = self.post("/api/pos/checkout", products=[{"product_id":product1,"quantity":1}],
                          payments=[{"amount":100,"method":"cash"}])
        self.assertEqual(sale1.status_code, 201, sale1.text)
        foreign_sale_id = sale1.json()["id"]
        foreign_payment_id = sale1.json()["payment_ids"][0]
        self.assertEqual(self.c.get(f"/api/pos/sales/{foreign_sale_id}/invoice", headers=h2).status_code, 404)
        self.assertEqual(self.c.post(f"/api/payments/{foreign_payment_id}/refunds",
                                     json={"amount":10,"reason":"cross tenant"}, headers=h2).status_code, 404)
        # the lotus admin sees only its own logins
        self.assertEqual({u["username"] for u in self.c.get("/api/users", headers=h2).json()}, {"lotus"})
        # superadmin picks a spa with the header
        self.assertEqual(self.c.get("/api/customers", headers=sa).status_code, 400)
        self.assertEqual(len(self.c.get("/api/customers", headers={**sa, "X-Spa-Id": str(spa2)}).json()), 1)
        self.assertEqual(len(self.c.get("/api/spas", headers=sa).json()), 2)
        self.assertEqual([p["id"] for p in self.c.get("/api/spas", headers=h2).json()], [spa2])

    def test_deactivated_spa_blocks_its_users(self):
        sa = self.sa()
        spa2 = self.c.post("/api/spas", json={"name": "Lotus", "admin_username": "lotus", "admin_password": "lotus12345"},
                           headers=sa).json()["id"]
        self.assertEqual(self.c.put(f"/api/spas/{spa2}", json={"name": "Lotus", "is_active": False}, headers=sa).status_code, 200)
        r = self.c.post("/api/auth/login", json={"username": "lotus", "password": "lotus12345"})
        self.assertEqual(r.status_code, 401)


class TestTherapistDetails(Base):
    def test_details_saved_and_edited(self):
        tid = self.post("/api/therapists", name="Asha", fixed_salary=1, incentive_percent=1,
                        specialities="Thai", bank_ifsc="HDFC0001", experience_years=3.5).json()["id"]
        row = next(t for t in self.c.get("/api/therapists", headers=self.h).json() if t["id"] == tid)
        self.assertEqual((row["specialities"], row["bank_ifsc"], float(row["experience_years"])), ("Thai", "HDFC0001", 3.5))
        self.c.put(f"/api/therapists/{tid}", json={"name": "Asha", "fixed_salary": 1, "incentive_percent": 1,
                                                    "upi_id": "asha@upi", "specialities": " "}, headers=self.h)
        row = next(t for t in self.c.get("/api/therapists", headers=self.h).json() if t["id"] == tid)
        self.assertEqual((row["upi_id"], row["specialities"]), ("asha@upi", None))


class TestTherapistShifts(Base):
    def create_shift(self, name="Day shift", start_time="09:00", end_time="17:00"):
        return self.post("/api/shifts", name=name, start_time=start_time, end_time=end_time).json()["id"]

    def assign(self, therapist, shift, weekday):
        return self.post("/api/shift-assignments", therapist_id=therapist, shift_id=shift,
                         day_of_week=weekday)

    def test_assigned_shift_restricts_booking_window_and_weekday(self):
        t, s, c = self.seed()
        shift = self.create_shift()
        assigned = self.assign(t, shift, 4)  # Friday
        self.assertEqual(assigned.status_code, 201, assigned.text)

        inside = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                           start_at="2026-11-20T10:00")
        self.assertEqual(inside.status_code, 201, inside.text)

        before = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                           start_at="2026-11-20T08:30")
        self.assertEqual(before.status_code, 409)

        wrong_day = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                              start_at="2026-11-21T10:00")
        self.assertEqual(wrong_day.status_code, 409)

    def test_appointment_must_finish_before_shift_end(self):
        t, s, c = self.seed()
        shift = self.create_shift("Short", "09:00", "11:00")
        self.assign(t, shift, 4)
        too_long = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                             start_at="2026-11-20T10:30", duration_min=60)
        self.assertEqual(too_long.status_code, 409)

    def test_weekday_assignment_is_upserted_not_duplicated(self):
        t, _, _ = self.seed()
        morning = self.create_shift("Morning", "09:00", "13:00")
        evening = self.create_shift("Evening", "14:00", "20:00")
        first = self.assign(t, morning, 0)
        second = self.assign(t, evening, 0)
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        rows = self.c.get(f"/api/shift-assignments?therapist_id={t}", headers=self.h).json()
        monday = [x for x in rows if x["day_of_week"] == 0]
        self.assertEqual(len(monday), 1)
        self.assertEqual(monday[0]["shift_id"], evening)

    def test_shift_report_shows_weekly_roster_and_completed_work(self):
        t, s, c = self.seed()
        shift = self.create_shift("Friday", "09:00", "17:00")
        self.assign(t, shift, 4)
        aid = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                        start_at="2026-11-20T10:00", duration_min=90).json()["id"]
        completed = self.done(aid)
        self.assertEqual(completed.status_code, 200, completed.text)

        report = self.c.get("/api/reports/shifts?month=2026-11", headers=self.h)
        self.assertEqual(report.status_code, 200, report.text)
        body = report.json()
        self.assertEqual(body["summary"]["shift_templates"], 1)
        self.assertEqual(body["summary"]["assigned_therapists"], 1)
        self.assertEqual(body["summary"]["completed"], 1)
        self.assertEqual(body["summary"]["completed_minutes"], 90)
        self.assertEqual(body["assignments"][0]["day_name"], "Friday")

    def test_staff_cannot_create_or_assign_shifts_or_view_shift_reports(self):
        t, _, _ = self.seed()
        self.post("/api/users", username="shiftstaff", password="shiftstaff1", role="staff")
        token = self.c.post("/api/auth/login", json={"username": "shiftstaff", "password": "shiftstaff1"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        create = self.c.post("/api/shifts",
                             json={"name": "Day", "start_time": "09:00", "end_time": "17:00"},
                             headers=headers)
        self.assertEqual(create.status_code, 403)
        report = self.c.get("/api/reports/shifts?month=2026-11", headers=headers)
        self.assertEqual(report.status_code, 403)
        self.assertEqual(self.c.get("/api/shift-assignments", headers=headers).status_code, 200)


class TestCustomerPlans(Base):
    def make_appointment(self, therapist, service, customer, **extra):
        body = dict(customer_id=customer, therapist_id=therapist, service_id=service,
                    start_at="2026-11-20T10:00", **extra)
        return self.post("/api/appointments", **body).json()["id"]

    def add_plan(self, customer, **body):
        return self.c.post(f"/api/customers/{customer}/plans", json={"payment_method": "cash", **body}, headers=self.h)

    def complete(self, appointment, plan_type=None):
        return self.c.patch(f"/api/appointments/{appointment}/status",
                            json={"status": "completed", "plan_type": plan_type}, headers=self.h)

    def customer(self, customer):
        return self.c.get(f"/api/customers/{customer}", headers=self.h).json()

    def test_hours_plan_deducted_only_when_completed(self):
        t, s, c = self.seed()
        plan = self.add_plan(c, name="10 hour package", plan_type="hours", amount=10)
        self.assertEqual(plan.status_code, 201, plan.text)
        a = self.make_appointment(t, s, c, duration_min=90)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 10.0)
        done = self.complete(a, "hours")
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["plan_deduction"]["amount"], 1.5)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 8.5)
        self.assertEqual(self.customer(c)["appointments"][0]["plan_unit"], "hours")

    def test_rupee_plan_deducts_agreed_appointment_price(self):
        t, s, c = self.seed()
        self.add_plan(c, name="Rs 5000 wallet", plan_type="rupees", amount=5000)
        a = self.make_appointment(t, s, c, price=1250.50)
        done = self.complete(a, "rupees")
        self.assertEqual(done.json()["plan_deduction"]["amount"], 1250.5)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 3749.5)

    def test_no_partial_deduction_when_plan_balance_is_insufficient(self):
        t, s, c = self.seed()
        self.add_plan(c, name="Small wallet", plan_type="rupees", amount=1000)
        a = self.make_appointment(t, s, c, price=1250)
        done = self.complete(a, "rupees")
        self.assertEqual(done.status_code, 409, done.text)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 1000.0)

    def test_short_wallet_covers_part_and_cash_pays_the_rest_at_booking(self):
        t, s, c = self.seed()
        self.add_plan(c, name="Small wallet", plan_type="rupees", amount=1000)
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00",
                      price=1250, plan_type="rupees", plan_partial=True, complete_now=True,
                      collect_amount=250, collect_method="cash")
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertEqual(body["plan_deduction"]["amount"], 1000.0)
        self.assertEqual(body["plan_deduction"]["balance_due"], 250.0)
        self.assertEqual(body["payment"]["balance_due"], 0.0)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 0.0)

    def test_short_hours_plan_covers_its_share_and_cash_pays_the_rest(self):
        t, s, c = self.seed()
        self.add_plan(c, name="One hour", plan_type="hours", amount=1)
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00",
                      price=1000, duration_min=120, plan_type="hours", plan_partial=True, complete_now=True,
                      collect_amount=500, collect_method="upi")
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertEqual(body["plan_deduction"]["amount"], 1.0)
        self.assertEqual(body["plan_deduction"]["balance_due"], 500.0)
        self.assertEqual(body["payment"]["balance_due"], 0.0)

    def test_short_wallet_without_partial_flag_is_still_refused_at_booking(self):
        t, s, c = self.seed()
        self.add_plan(c, name="Small wallet", plan_type="rupees", amount=1000)
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00",
                      price=1250, plan_type="rupees")
        self.assertEqual(r.status_code, 409, r.text)

    def test_completion_is_idempotent_and_reopening_refunds_plan(self):
        t, s, c = self.seed()
        self.add_plan(c, name="Hours", plan_type="hours", amount=4)
        a = self.make_appointment(t, s, c, duration_min=60)
        self.complete(a, "hours")
        self.complete(a, "hours")
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 3.0)
        reopened = self.c.patch(f"/api/appointments/{a}/status", json={"status": "cancelled"}, headers=self.h)
        self.assertEqual(reopened.status_code, 200)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 4.0)
        self.c.patch(f"/api/appointments/{a}/status", json={"status": "completed", "plan_type": "hours"}, headers=self.h)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 3.0)

    def test_prepaid_plan_report_splits_sales_balances_and_redemptions(self):
        t, s, c = self.seed()
        self.assertEqual(self.add_plan(c, name="Hours package", plan_type="hours", amount=3).status_code, 201)
        self.assertEqual(self.add_plan(c, name="Rupee wallet", plan_type="rupees", amount=5000).status_code, 201)
        a = self.make_appointment(t, s, c, duration_min=60, price=1250)
        done = self.complete(a, "hours")
        self.assertEqual(done.status_code, 200, done.text)

        r = self.c.get(f"/api/reports/plans?month={spa_today()[:7]}", headers=self.h)  # plans are created now
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        summary = data["summary"]
        self.assertEqual(summary["plans_added"], 2)
        self.assertEqual(summary["sold_hours"], 3.0)
        self.assertEqual(summary["sold_rupees"], 5000.0)
        self.assertEqual(summary["available_hours"], 2.0)
        self.assertEqual(summary["available_rupees"], 5000.0)
        self.assertEqual(summary["deducted_hours"], 1.0)
        self.assertEqual(summary["deducted_rupees"], 0.0)
        self.assertEqual(len(data["redemptions"]), 1)
        self.assertEqual(data["redemptions"][0]["unit"], "hours")

    def test_staff_cannot_create_plans_or_view_plan_reports(self):
        t, s, c = self.seed()
        self.post("/api/users", username="frontdesk", password="frontdesk1", role="staff")
        tok = self.c.post("/api/auth/login", json={"username": "frontdesk", "password": "frontdesk1"}).json()["token"]
        headers = {"Authorization": f"Bearer {tok}"}
        created = self.c.post(f"/api/customers/{c}/plans",
                              json={"name": "Hours", "plan_type": "hours", "amount": 3}, headers=headers)
        self.assertEqual(created.status_code, 403)
        report = self.c.get("/api/reports/plans?month=2026-11", headers=headers)
        self.assertEqual(report.status_code, 403)

    def test_expired_plan_cannot_be_redeemed(self):
        t, s, c = self.seed()
        self.add_plan(c, name="Expired", plan_type="hours", amount=5, expires_on="2020-01-01")
        a = self.make_appointment(t, s, c)
        done = self.complete(a, "hours")
        self.assertEqual(done.status_code, 409, done.text)
        self.assertEqual(self.customer(c)["plans"][0]["balance"], 5.0)
        self.assertEqual(self.customer(c)["appointments"][0]["status"], "booked")

    def test_plan_is_tenant_scoped(self):
        sa = self.c.post("/api/auth/login", json={"username": "superadmin", "password": "TestSuper!2345"}).json()["token"]
        sa_headers = {"Authorization": f"Bearer {sa}"}
        _, _, c = self.seed()
        r = self.c.post("/api/spas", json={"name": "Lotus", "admin_username": "lotus", "admin_password": "lotus12345"},
                        headers=sa_headers)
        spa2 = r.json()["id"]
        tok = self.c.post("/api/auth/login", json={"username": "lotus", "password": "lotus12345"}).json()["token"]
        h2 = {"Authorization": f"Bearer {tok}"}
        self.assertEqual(self.c.post(f"/api/customers/{c}/plans",
                         json={"name": "Wrong spa", "plan_type": "hours", "amount": 2, "payment_method": "cash"}, headers=h2).status_code, 403)
        # assigning in another spa: the customer and the package are both invisible there
        self.assertEqual(self.c.post(f"/api/customers/{c}/plans/assign", json={"package_id": 1, "payment_method": "cash"},
                                     headers=h2).status_code, 404)


class TestPlanUpdates(Base):
    def test_edit_and_top_up_plan(self):
        _, _, c = self.seed()
        pid = self.post(f"/api/customers/{c}/plans", payment_method="cash", name="5 hrs", plan_type="hours", amount=5).json()["id"]
        r = self.c.put(f"/api/customers/{c}/plans/{pid}", json={"name": "Gold 5 hrs", "expires_on": "2030-01-01",
                                                                 "notes": "paid cash"}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.post(f"/api/customers/{c}/plans/{pid}/topup", payment_method="upi", amount=3, note="UPI")
        self.assertEqual((r.status_code, r.json()["balance"], r.json()["purchased_amount"]), (201, 8.0, 8.0))
        plan = self.c.get(f"/api/customers/{c}", headers=self.h).json()["plans"][0]
        self.assertEqual((plan["name"], float(plan["balance"]), str(plan["expires_on"])), ("Gold 5 hrs", 8.0, "2030-01-01"))
        month = __import__("datetime").date.today().strftime("%Y-%m")
        rep = self.c.get(f"/api/reports/plans?month={month}", headers=self.h).json()["summary"]
        self.assertEqual((rep["sold_hours"], rep["topped_up_hours"], rep["topups"]), (8.0, 3.0, 1))
        self.assertEqual(self.post(f"/api/customers/{c}/plans/999/topup", amount=1).status_code, 404)
        self.assertEqual(self.post(f"/api/customers/{c}/plans/{pid}/topup", payment_method="upi", amount=0).status_code, 422)


class TestPlanRevenue(Base):
    def test_plan_sale_is_revenue_and_plan_paid_service_is_not_counted_twice(self):
        import datetime as d
        t, s, c = self.seed()
        self.post(f"/api/customers/{c}/plans", payment_method="cash", name="Wallet", plan_type="rupees", amount=5000)
        pid = self.post(f"/api/customers/{c}/plans", payment_method="cash", name="5 hrs", plan_type="hours", amount=5, price_paid=6000).json()["id"]
        self.post(f"/api/customers/{c}/plans/{pid}/topup", payment_method="upi", amount=2, price_paid=2000)
        day = d.date.today()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at=f"{day}T10:00").json()["id"]
        self.c.patch(f"/api/appointments/{a}/status", json={"status": "completed", "plan_type": "rupees"}, headers=self.h)
        r = self.c.get(f"/api/reports/summary?month={day:%Y-%m}", headers=self.h).json()
        self.assertEqual((r["revenue"], r["plan_sales"], r["paid_by_plan"], r["collected"]), (2000.0, 13000.0, 2000.0, 13000.0))
        self.assertEqual(len(r["plan_lines"]), 3)
        self.assertEqual(r["profit"], 13000.0 - r["payroll"] - r["expenses"])
        self.assertTrue(self.c.get(f"/api/reports/summary/pdf?month={day:%Y-%m}", headers=self.h).content.startswith(b"%PDF"))
        x = self.c.get(f"/api/reports/summary/xlsx?month={day:%Y-%m}", headers=self.h)
        self.assertEqual(x.status_code, 200)
        import io

        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(x.content))
        self.assertEqual(wb.sheetnames[:3], ["Summary", "Services done", "By therapist"])
        self.assertIn("Plan sales", wb.sheetnames)
        self.assertEqual(wb["Plan sales"].max_row, 10)  # branded header block + column row + 3 plan lines


class TestExpenses(Base):
    def test_regular_and_one_off_expenses(self):
        rent = self.post("/api/expenses/recurring", name="Shop rent", category="Rent", amount=15000, day_of_month=5,
                         starts_on="2026-10-01").json()["id"]
        self.post("/api/expenses/recurring", name="Wifi", category="Utilities", amount=800, starts_on="2026-11-10")
        self.post("/api/expenses", on_date="2026-11-12", category="Supplies", amount=2500, note="Oils")
        nov = self.c.get("/api/expenses?month=2026-11", headers=self.h).json()
        self.assertEqual(nov["total"], 17500.0)  # wifi starts after its due day (1st) in November
        self.assertEqual([c["category"] for c in nov["by_category"]], ["Rent", "Supplies"])
        dec = self.c.get("/api/expenses?month=2026-12", headers=self.h).json()
        self.assertEqual(dec["total"], 15800.0)
        q = self.c.get("/api/expenses?from=2026-10-01&to=2026-12-31", headers=self.h).json()
        self.assertEqual(q["total"], 15000 * 3 + 2500 + 800)
        # stop the rent after November: December drops it, November keeps it
        self.c.put(f"/api/expenses/recurring/{rent}", json={"name": "Shop rent", "category": "Rent", "amount": 15000,
                   "day_of_month": 5, "starts_on": "2026-10-01", "ends_on": "2026-11-30"}, headers=self.h)
        self.assertEqual(self.c.get("/api/expenses?month=2026-12", headers=self.h).json()["total"], 800.0)
        rep = self.c.get("/api/reports/summary?month=2026-11", headers=self.h).json()
        self.assertEqual(rep["expenses"], 17500.0)
        self.assertEqual(rep["profit"], rep["collected"] - rep["payroll"] - 17500.0)
        _, h = self.login_staff()
        self.assertEqual(self.c.get("/api/expenses?month=2026-11", headers=h).status_code, 403)

    def login_staff(self):
        self.post("/api/users", username="front", password="frontdesk1", role="staff")
        tok = self.c.post("/api/auth/login", json={"username": "front", "password": "frontdesk1"}).json()["token"]
        return None, {"Authorization": f"Bearer {tok}"}
class TestPriorityOneOperations(Base):
    def booking(self, therapist_id, service_id, customer_id, start):
        return self.post("/api/appointments", therapist_id=therapist_id, service_id=service_id,
                         customer_id=customer_id, start_at=start)

    def test_customer_page_is_paginated_and_searchable(self):
        self.post("/api/customers", name="Aarav", phone="9991000001")
        self.post("/api/customers", name="Bhavna", phone="9991000002")
        self.post("/api/customers", name="Charan", phone="9991000003")
        page = self.c.get("/api/customers/page?page=2&page_size=2", headers=self.h)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual((page.json()["total"], page.json()["page"], len(page.json()["items"])), (3, 2, 1))
        search = self.c.get("/api/customers/page?q=bhav", headers=self.h).json()
        self.assertEqual([x["name"] for x in search["items"]], ["Bhavna"])

    def test_customer_optional_preferred_payment_method(self):
        created = self.post("/api/customers", name="Meera", phone="9991000004",
                            preferred_payment_method="upi")
        self.assertEqual(created.status_code, 201, created.text)
        cid = created.json()["id"]
        detail = self.c.get(f"/api/customers/{cid}", headers=self.h).json()
        self.assertEqual(detail["preferred_payment_method"], "upi")
        invalid = self.post("/api/customers", name="Wrong", phone="9991000005",
                            preferred_payment_method="crypto")
        self.assertEqual(invalid.status_code, 422)

    def test_appointment_calendar_date_range(self):
        t, s, c = self.seed()
        self.booking(t, s, c, "2026-11-10T10:00")
        self.booking(t, s, c, "2026-11-12T10:00")
        self.booking(t, s, c, "2026-11-14T10:00")
        r = self.c.get("/api/appointments?from=2026-11-11&to=2026-11-13", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([x["start_at"][:10] for x in r.json()], ["2026-11-12"])

    def test_dashboard_returns_daily_operational_metrics(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-20T10:00").json()["id"]
        self.done(a)
        r = self.c.get("/api/dashboard", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn("today", body)
        self.assertIn("collections", body)
        self.assertIn("therapists_on_shift", body)
        self.assertIn("upcoming", body)
        self.assertEqual(len(body["monthly"]), 6)
        self.assertTrue(all({"month","completed","revenue","new_customers"} <= set(x) for x in body["monthly"]))
        self.assertTrue({"total","completed","completed_value","collections_net","new_customers"} <= set(body["yesterday"]))
        self.assertEqual(len(body["daily"]), 14)
        self.assertTrue(all({"date","appointments","completed","service_value","collections","new_customers"} <= set(x) for x in body["daily"]))
        self.assertEqual(body["daily"][-1]["new_customers"], body["customers_today"])

    def test_staff_cannot_add_prepaid_plan_during_onboarding(self):
        self.post("/api/users", username="planstaff", password="planstaff1", role="staff")
        token = self.c.post("/api/auth/login", json={"username":"planstaff","password":"planstaff1"}).json()["token"]
        h = {"Authorization": f"Bearer {token}"}
        response = self.c.post("/api/onboarding", headers=h, json={
            "name":"Staff attempt","phone":"9991000010",
            "plan":{"name":"Hidden wallet","plan_type":"hours","amount":5,"payment_method":"cash"}
        })
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.c.get("/api/customers?q=9991000010",headers=self.h).json(), [])

    def test_partial_payments_and_refund_respect_outstanding_balance(self):
        t, s, c = self.seed()
        a = self.booking(t, s, c, "2026-11-20T10:00").json()["id"]
        first = self.c.post(f"/api/appointments/{a}/payments",
                            json={"amount": 600, "method": "upi", "reference": "UPI-123"},
                            headers=self.h)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(first.json()["balance_due"], 1400.0)
        partial_row = self.c.get("/api/appointments?date=2026-11-20",headers=self.h).json()[0]
        self.assertEqual(partial_row["payment_status"],"partial")
        second = self.c.post(f"/api/appointments/{a}/payments",
                             json={"amount": 1400, "method": "cash"}, headers=self.h)
        self.assertEqual(second.status_code, 201, second.text)
        paid_row = self.c.get("/api/appointments?date=2026-11-20",headers=self.h).json()[0]
        self.assertEqual(paid_row["payment_status"],"paid")
        over = self.c.post(f"/api/appointments/{a}/payments",
                           json={"amount": 1, "method": "cash"}, headers=self.h)
        self.assertEqual(over.status_code, 409)
        fractional_cent = self.c.post(f"/api/appointments/{a}/payments",
                                      json={"amount": 0.001, "method": "cash"}, headers=self.h)
        self.assertEqual(fractional_cent.status_code, 422)

        refund = self.c.post(f"/api/payments/{first.json()['id']}/refunds",
                             json={"amount": 100, "reason": "Customer overpayment"}, headers=self.h)
        self.assertEqual(refund.status_code, 201, refund.text)
        over_refund = self.c.post(f"/api/payments/{first.json()['id']}/refunds",
                                  json={"amount": 501}, headers=self.h)
        self.assertEqual(over_refund.status_code, 409)

        rows = self.c.get("/api/appointments?date=2026-11-20", headers=self.h).json()
        self.assertEqual(rows[0]["paid_amount"], 1900.0)
        self.assertEqual(rows[0]["balance_due"], 100.0)
        self.assertEqual(rows[0]["payment_status"],"partial")
        settlement = self.c.get("/api/payments/settlement?received_on="+spa_today(),headers=self.h).json()
        self.assertEqual((settlement["gross"],settlement["refunds"],settlement["net"]),(2000.0,100.0,1900.0))
        activity=self.c.get("/api/payments?received_on="+spa_today(),headers=self.h).json()
        self.assertEqual(sum(1 for x in activity if x["event_type"]=="payment"),2)
        self.assertEqual(sum(1 for x in activity if x["event_type"]=="refund"),1)
        self.assertTrue(all(x["payment_id"] for x in activity))
        history = self.c.get(f"/api/customers/{c}", headers=self.h).json()["payments"]
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["method"], "cash")

    def test_fully_paid_booking_can_be_completed_without_collecting_again(self):
        t, s, c = self.seed()
        a = self.booking(t, s, c, "2026-11-20T10:00").json()["id"]

        paid = self.c.post(f"/api/appointments/{a}/payments",
                           json={"amount": 2000, "method": "cash"}, headers=self.h)
        self.assertEqual(paid.status_code, 201, paid.text)
        self.assertEqual(paid.json()["balance_due"], 0.0)

        completed = self.done(a)
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertIsNone(completed.json()["payment"])

        row = next(x for x in self.c.get("/api/appointments?date=2026-11-20", headers=self.h).json()
                   if x["id"] == a)
        self.assertEqual((row["status"], row["payment_status"], row["paid_amount"], row["balance_due"]),
                         ("completed", "paid", 2000.0, 0.0))
        self.assertEqual(len(self.c.get(f"/api/customers/{c}", headers=self.h).json()["payments"]), 1)

    def test_prepaid_redemption_prevents_double_cash_collection(self):
        t, s, c = self.seed()
        self.c.post(f"/api/customers/{c}/plans",
                    json={"name": "Rupee wallet", "plan_type": "rupees", "amount": 3000, "payment_method": "cash"}, headers=self.h)
        a = self.booking(t, s, c, "2026-11-20T10:00").json()["id"]
        done = self.c.patch(f"/api/appointments/{a}/status",
                            json={"status": "completed", "plan_type": "rupees"}, headers=self.h)
        self.assertEqual(done.status_code, 200, done.text)
        status_row=self.c.get("/api/appointments?date=2026-11-20",headers=self.h).json()[0]
        self.assertEqual((status_row["payment_status"],status_row["plan_unit"]),("prepaid","rupees"))
        reopened=self.c.patch(f"/api/appointments/{a}/status",json={"status":"booked"},headers=self.h)
        self.assertEqual(reopened.status_code,200,reopened.text)
        status_row=self.c.get("/api/appointments?date=2026-11-20",headers=self.h).json()[0]
        self.assertEqual((status_row["payment_status"],status_row["balance_due"]),("pending",2000.0))
        redone=self.c.patch(f"/api/appointments/{a}/status",json={"status":"completed","plan_type":"rupees"},headers=self.h)
        self.assertEqual(redone.status_code,200,redone.text)
        status_row=self.c.get("/api/appointments?date=2026-11-20",headers=self.h).json()[0]
        self.assertEqual((status_row["payment_status"],status_row["plan_unit"]),("prepaid","rupees"))
        payment = self.c.post(f"/api/appointments/{a}/payments",
                              json={"amount": 1, "method": "cash"}, headers=self.h)
        self.assertEqual(payment.status_code, 409)

    def test_staff_can_collect_but_cannot_refund_or_view_settlement(self):
        t, s, c = self.seed()
        a = self.booking(t, s, c, "2026-11-20T10:00").json()["id"]
        self.post("/api/users", username="cashier", password="cashier123", role="staff")
        token = self.c.post("/api/auth/login", json={"username": "cashier", "password": "cashier123"}).json()["token"]
        h = {"Authorization": f"Bearer {token}"}
        payment = self.c.post(f"/api/appointments/{a}/payments",
                              json={"amount": 100, "method": "cash"}, headers=h)
        self.assertEqual(payment.status_code, 201, payment.text)
        self.assertEqual(self.c.post(f"/api/payments/{payment.json()['id']}/refunds",
                                     json={"amount": 10}, headers=h).status_code, 403)
        self.assertEqual(self.c.get("/api/payments/settlement", headers=h).status_code, 200)

    def test_payment_receipt_is_available_to_spa_member(self):
        t, s, c = self.seed()
        a = self.booking(t, s, c, "2026-11-20T10:00").json()["id"]
        payment = self.c.post(f"/api/appointments/{a}/payments",
                              json={"amount": 500, "method": "card"}, headers=self.h).json()
        receipt = self.c.get(f"/api/payments/{payment['id']}/receipt", headers=self.h)
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(receipt.headers["content-type"], "application/pdf")


    def test_paid_amount_cannot_exceed_new_appointment_price(self):
        t, s, c = self.seed()
        a = self.booking(t,s,c,"2026-11-20T10:00").json()["id"]
        payment = self.c.post(f"/api/appointments/{a}/payments",
                              json={"amount":500,"method":"cash"},headers=self.h)
        self.assertEqual(payment.status_code,201,payment.text)
        update = self.c.put(f"/api/appointments/{a}",headers=self.h,json={
            "customer_id":c,"therapist_id":t,"service_id":s,
            "start_at":"2026-11-20T10:00","price":400
        })
        self.assertEqual(update.status_code,409,update.text)

    def test_customer_payment_preference_defaults_to_none(self):
        response=self.post("/api/customers",name="No preference",phone="9991000011")
        self.assertEqual(response.status_code,201,response.text)
        detail=self.c.get(f"/api/customers/{response.json()['id']}",headers=self.h).json()
        self.assertIsNone(detail["preferred_payment_method"])


    def test_no_payment_is_pending_and_cancelled_cannot_be_paid(self):
        t,s,c=self.seed()
        a=self.booking(t,s,c,"2026-11-20T10:00").json()["id"]
        row=self.c.get("/api/appointments?date=2026-11-20",headers=self.h).json()[0]
        self.assertEqual((row["payment_status"],row["balance_due"]),("pending",2000.0))
        self.c.patch(f"/api/appointments/{a}/status",json={"status":"cancelled"},headers=self.h)
        response=self.c.post(f"/api/appointments/{a}/payments",json={"amount":100,"method":"cash"},headers=self.h)
        self.assertEqual(response.status_code,409)

    def test_member_can_access_daily_settlement_summary(self):
        t,s,c=self.seed()
        a=self.booking(t,s,c,"2026-11-20T10:00").json()["id"]
        self.c.post(f"/api/appointments/{a}/payments",json={"amount":300,"method":"upi"},headers=self.h)
        self.post("/api/users",username="summaryuser",password="summary123",role="staff")
        token=self.c.post("/api/auth/login",json={"username":"summaryuser","password":"summary123"}).json()["token"]
        response=self.c.get("/api/payments/settlement?received_on="+spa_today(),headers={"Authorization":f"Bearer {token}"})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["gross"],300.0)


    def test_onboarding_saves_payment_preference_and_plan_atomically(self):
        t,s,_=self.seed()
        k=self.post("/api/plan-packages", name="Five-hour package", plan_type="hours", amount=5, price=750).json()["id"]
        response=self.post("/api/onboarding", name="Priya", phone="9991000022",
            preferred_payment_method="upi",
            package={"package_id":k,"payment_method":"upi"},
            first_appointment={"customer_id":0,"therapist_id":t,"service_id":s,"start_at":"2026-11-24T15:00"})
        self.assertEqual(response.status_code,201,response.text)
        body=response.json()
        self.assertIsNotNone(body["appointment_id"])
        self.assertIsNotNone(body["plan_id"])
        detail=self.c.get(f"/api/customers/{body['customer_id']}",headers=self.h).json()
        self.assertEqual(detail["preferred_payment_method"],"upi")
        self.assertEqual(detail["plans"][0]["balance"],5.0)
        self.assertEqual(detail["plans"][0]["price_paid"],750.0)

    def test_onboarding_plan_rolls_back_if_first_appointment_conflicts(self):
        t,s,c=self.seed()
        self.booking(t,s,c,"2026-11-24T15:00")
        response=self.post("/api/onboarding",name="Rollback",phone="9991000023",
            preferred_payment_method="cash",
            plan={"name":"Rollback hours","plan_type":"hours","amount":5},
            first_appointment={"customer_id":0,"therapist_id":t,"service_id":s,"start_at":"2026-11-24T15:00"})
        self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(self.c.get("/api/customers?q=9991000023",headers=self.h).json(),[])


class TestPlanPaidStatus(Base):
    def test_pending_plan_counts_in_revenue_only_when_paid(self):
        import datetime as d
        _, _, c = self.seed()
        pid = self.post(f"/api/customers/{c}/plans", name="10 hrs", plan_type="hours", amount=10, price_paid=9000,
                        paid=False).json()["id"]
        m = d.date.today().strftime("%Y-%m")
        r = self.c.get(f"/api/reports/summary?month={m}", headers=self.h).json()
        self.assertEqual((r["plan_sales"], r["plan_dues"], r["plan_dues_count"]), (0.0, 9000.0, 1))
        self.assertIsNone(self.c.get(f"/api/customers/{c}", headers=self.h).json()["plans"][0]["paid_at"])
        self.assertEqual(self.c.put(f"/api/customers/{c}/plans/{pid}/paid", json={"paid": True, "payment_method": "upi"}, headers=self.h).status_code, 200)
        r = self.c.get(f"/api/reports/summary?month={m}", headers=self.h).json()
        self.assertEqual((r["plan_sales"], r["plan_dues"]), (9000.0, 0.0))
        self.post(f"/api/customers/{c}/plans/{pid}/topup", amount=2, price_paid=1800, paid=False)
        r = self.c.get(f"/api/reports/summary?month={m}", headers=self.h).json()
        self.assertEqual((r["plan_sales"], r["plan_dues"]), (9000.0, 1800.0))


class TestPlanPackages(Base):
    def test_admin_defines_packages_staff_assigns(self):
        _, _, c = self.seed()
        k = self.post("/api/plan-packages", name="10 Hours Gold", plan_type="hours", amount=10, price=9000,
                      validity_days=90).json()["id"]
        self.post("/api/users", username="front", password="frontdesk1", role="staff")
        tok = self.c.post("/api/auth/login", json={"username": "front", "password": "frontdesk1"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        self.assertEqual(self.c.post("/api/plan-packages", json={"name": "x", "plan_type": "hours", "amount": 1, "price": 1},
                                     headers=h).status_code, 403)
        self.assertEqual(self.c.post(f"/api/customers/{c}/plans", json={"name": "free", "plan_type": "hours", "amount": 99},
                                     headers=h).status_code, 403)
        r = self.c.post(f"/api/customers/{c}/plans/assign", json={"package_id": k, "paid": False}, headers=h)
        self.assertEqual(r.status_code, 201, r.text)
        plan = self.c.get(f"/api/customers/{c}", headers=h).json()["plans"][0]
        self.assertEqual((plan["name"], float(plan["balance"]), float(plan["price_paid"]), plan["package_id"], plan["paid_at"]),
                         ("10 Hours Gold", 10.0, 9000.0, k, None))
        self.assertIsNotNone(plan["expires_on"])
        self.assertEqual(self.c.put(f"/api/customers/{c}/plans/{plan['id']}/paid", json={"paid": True, "payment_method": "upi"}, headers=h).status_code, 200)
        r = self.c.post("/api/onboarding", json={"name": "N", "phone": "9990002222", "package": {"package_id": k, "payment_method": "cash"}}, headers=h)
        self.assertEqual(r.status_code, 201, r.text)
        r = self.c.post("/api/onboarding", json={"name": "M", "phone": "9990003333",
                                                 "plan": {"name": "x", "plan_type": "hours", "amount": 50}}, headers=h)
        self.assertEqual(r.status_code, 403)
        self.c.put(f"/api/plan-packages/{k}", json={"name": "10 Hours Gold", "plan_type": "hours", "amount": 10, "price": 9000,
                                                    "is_active": False}, headers=self.h)
        self.assertEqual(self.c.post(f"/api/customers/{c}/plans/assign", json={"package_id": k, "payment_method": "cash"}, headers=h).status_code, 404)


class TestDashboardShifts(Base):
    def test_todays_shift_therapists_listed(self):
        import datetime as d
        t, _, _ = self.seed()
        sh = self.post("/api/shifts", name="Morning", start_time="09:00", end_time="15:00").json()["id"]
        # the business's own 'today' (its timezone), not the machine's UTC date
        dow = d.date.fromisoformat(str(self.c.get("/api/dashboard", headers=self.h).json()["date"])[:10]).weekday()
        r = self.post("/api/shift-assignments", therapist_id=t, shift_id=sh, day_of_week=dow)
        self.assertEqual(r.status_code, 201, r.text)
        rows = self.c.get("/api/dashboard", headers=self.h).json()["today_shifts"]
        self.assertEqual([(x["therapist_id"], x["shift"], x["start_time"]) for x in rows], [(t, "Morning", "09:00")])


class TestAudit(Base):
    def test_changes_are_logged_without_secrets(self):
        self.post("/api/services", name="Thai", price=2000, duration_min=60)
        self.post("/api/users", username="front", password="frontdesk1", role="staff")
        r = self.c.get("/api/audit", headers=self.h).json()
        actions = [x["action"] for x in r["items"]]
        self.assertIn("Add service", actions)
        u = next(x for x in r["items"] if x["action"] == "Add user")
        self.assertEqual((u["username"], u["details"]["password"]), ("admin", "***"))
        tok = self.c.post("/api/auth/login", json={"username": "front", "password": "frontdesk1"}).json()["token"]
        self.assertEqual(self.c.get("/api/audit", headers={"Authorization": f"Bearer {tok}"}).status_code, 403)


class TestInsights(Base):
    def test_every_report_tab_runs(self):
        import datetime as d
        self.seed()
        m = d.date.today().strftime("%Y-%m")
        for k in ["therapists", "plans", "services", "customers", "payments", "expenses", "lapsed", "busy", "utilisation",
                  "cancellations", "expiring", "dues"]:
            r = self.c.get(f"/api/reports/insights/{k}?month={m}", headers=self.h)
            self.assertEqual(r.status_code, 200, (k, r.text[:300]))
            self.assertEqual(len(r.json()["columns"]), len(r.json()["rows"][0]) if r.json()["rows"] else len(r.json()["columns"]))
        self.assertEqual(self.c.get(f"/api/reports/insights/therapists/xlsx?month={m}", headers=self.h).status_code, 200)


class TestAbsences(Base):
    def test_mark_absences_and_attendance(self):
        import datetime as d
        t, _, _ = self.seed()
        today = d.date.today()
        r = self.post("/api/absences", therapist_id=t, on_date=str(today.replace(day=1)), kind="sick", half_day=True)
        self.assertEqual(r.status_code, 201, r.text)
        out = self.c.get(f"/api/absences?month={today:%Y-%m}", headers=self.h).json()
        self.assertEqual(len(out["absences"]), 1)
        row = next(x for x in out["attendance"] if x["therapist_id"] == t)
        self.assertEqual(row["away"], 0.5)
        self.assertEqual(self.c.delete(f"/api/absences/{out['absences'][0]['id']}", headers=self.h).status_code, 204)

    def test_payslip_shows_days_present_without_cutting_pay(self):
        import datetime as d
        t, _, _ = self.seed()
        m = f"{d.date.today():%Y-%m}"
        before = self.c.get(f"/api/payroll/{t}/{m}", headers=self.h).json()
        self.assertEqual(self.post("/api/absences", therapist_id=t, on_date=f"{m}-01", kind="leave").status_code, 201)
        p = self.c.get(f"/api/payroll/{t}/{m}", headers=self.h).json()
        att = p["attendance"]
        self.assertEqual((att["away_days"], att["present_days"]), (1.0, att["shift_days"] - 1))
        self.assertEqual(p["net_pay"], before["net_pay"])  # leave is shown, never deducted
        self.assertTrue(self.c.get(f"/api/payroll/{t}/{m}/pdf", headers=self.h).content.startswith(b"%PDF"))
        row = self.c.get(f"/api/reports/incentives?month={m}", headers=self.h).json()["therapists"][0]
        self.assertEqual((row["present_days"], row["away_days"]), (att["present_days"], 1.0))


class TestSearch(Base):
    def test_appointments_newest_first_and_payment_search(self):
        t, s, c = self.seed()
        old = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-01-05T10:00").json()["id"]
        new = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-05T10:00").json()["id"]
        hits = self.c.get("/api/appointments?q=ravi&newest_first=true&limit=1", headers=self.h).json()
        self.assertEqual([a["id"] for a in hits], [new])
        self.assertEqual(self.c.get("/api/appointments?q=ravi&limit=1", headers=self.h).json()[0]["id"], old)
        r = self.post(f"/api/appointments/{old}/payments", amount=500, method="upi", reference="UTR-778899")
        self.assertEqual(r.status_code, 201, r.text)
        for q in ("ravi", "778899", "9990001111"):
            found = self.c.get(f"/api/payments/search?q={q}", headers=self.h).json()
            self.assertEqual([(x["amount"], x["customer"]) for x in found], [(500.0, "Ravi")], q)
        self.assertEqual(self.c.get("/api/payments/search?q=nobody", headers=self.h).json(), [])


class TestPhaseWorkflows(Base):
    def test_booking_package_and_first_visit_collection_are_atomic(self):
        t, s, c = self.seed()
        package = self.post("/api/plan-packages", name="Starter", plan_type="hours", amount=2, price=1800).json()["id"]
        body = dict(customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00",
                    sell_package_id=package, sell_package_paid=True, sell_package_method="upi",
                    use_sold_package=True, complete_now=True)
        r = self.post("/api/appointments", **body)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["plan_deduction"]["amount"], 1.0)
        self.assertIsNone(r.json()["payment"])
        detail = self.c.get(f"/api/customers/{c}", headers=self.h).json()
        self.assertEqual(detail["plans"][0]["balance"], 1.0)
        self.assertEqual(detail["appointments"][0]["status"], "completed")
        self.assertEqual(detail["payments"], [])

    def test_completed_booking_collection_is_atomic(self):
        t, s, c = self.seed()
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s,
                      start_at="2026-11-20T10:00", complete_now=True,
                      collect_amount=500, collect_method="upi")
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["payment"]["balance_due"], 1500.0)
        detail = self.c.get(f"/api/customers/{c}", headers=self.h).json()
        self.assertEqual(detail["appointments"][0]["status"], "completed")
        self.assertEqual(detail["payments"][0]["method"], "upi")
        self.assertEqual(float(detail["payments"][0]["amount"]), 500.0)

    def test_booking_package_rolls_back_when_appointment_slot_is_taken(self):
        t, s, c = self.seed()
        package = self.post("/api/plan-packages", name="Starter", plan_type="hours", amount=2, price=1800).json()["id"]
        self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00")
        r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00",
                      sell_package_id=package, sell_package_paid=True, sell_package_method="upi")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.c.get(f"/api/customers/{c}", headers=self.h).json()["plans"], [])

    def test_unpaid_membership_cannot_be_redeemed(self):
        t, s, c = self.seed()
        package = self.post("/api/plan-packages", name="Pending", plan_type="hours", amount=2, price=1800).json()["id"]
        assigned = self.post(f"/api/customers/{c}/plans/assign", package_id=package, paid=False).json()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00").json()["id"]
        r = self.c.patch(f"/api/appointments/{a}/status", json={"status": "completed", "plan_type": "hours", "plan_id": assigned["id"]}, headers=self.h)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.c.get(f"/api/customers/{c}", headers=self.h).json()["plans"][0]["balance"], 2.0)

    def test_customer_past_visits_batch_and_rollback_on_overlap(self):
        t, s, c = self.seed()
        batch = [
            {"on_date":"2026-11-10","time":"10:00","therapist_id":t,"service_id":s,"price":1500},
            {"on_date":"2026-11-10","time":"11:00","therapist_id":t,"service_id":s,"duration_min":90,"notes":"Imported visit"}
        ]
        ok = self.c.post(f"/api/customers/{c}/past-visits", json=batch, headers=self.h)
        self.assertEqual(ok.status_code, 201, ok.text)
        self.assertEqual(ok.json()["created"], 2)
        detail = self.c.get(f"/api/customers/{c}", headers=self.h).json()
        self.assertEqual(len(detail["appointments"]), 2)
        self.assertTrue(all(x["status"] == "completed" for x in detail["appointments"]))
        first_visit = next(x for x in detail["appointments"] if x["start_at"].endswith("10:00"))
        self.assertEqual(float(first_visit["price"]), 1500.0)
        conflict = self.c.post(f"/api/customers/{c}/past-visits", json=[
            {"on_date":"2026-11-11","time":"10:00","therapist_id":t,"service_id":s},
            {"on_date":"2026-11-11","time":"10:30","therapist_id":t,"service_id":s}
        ], headers=self.h)
        self.assertEqual(conflict.status_code, 409)
        detail2 = self.c.get(f"/api/customers/{c}", headers=self.h).json()
        self.assertEqual(len(detail2["appointments"]), 2)  # no partial batch

    def test_staff_cannot_insert_general_past_visits(self):
        t, s, c = self.seed()
        self.post("/api/users", username="paststaff", password="paststaff123", role="staff")
        tok = self.c.post("/api/auth/login", json={"username":"paststaff","password":"paststaff123"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        r = self.c.post(f"/api/customers/{c}/past-visits",
                        json=[{"on_date":"2026-11-10","time":"10:00","therapist_id":t,"service_id":s}], headers=h)
        self.assertEqual(r.status_code, 403)


class TestCurrency(Base):
    def test_admin_sets_currency_and_errors_and_receipts_follow_it(self):
        self.assertEqual(self.c.get("/api/spa/currency", headers=self.h).json()["currency"], "INR")
        self.assertEqual(self.c.get("/api/auth/me", headers=self.h).json()["currency"], "INR")
        r = self.c.put("/api/spa/currency", json={"currency": "XYZ"}, headers=self.h)
        self.assertEqual(r.status_code, 422)
        r = self.c.put("/api/spa/currency", json={"currency": "USD"}, headers=self.h)
        self.assertEqual(r.json()["currency"], "USD", r.text)
        self.assertEqual(self.c.get("/api/auth/me", headers=self.h).json()["currency"], "USD")
        therapist, service, customer = self.seed()
        created = self.post("/api/appointments", customer_id=customer, therapist_id=therapist, service_id=service,
                            start_at="2026-11-21T10:00", complete_now=True, collect_amount=100, collect_method="cash")
        self.assertEqual(created.status_code, 201, created.text)
        over = self.c.post(f"/api/appointments/{created.json()['id']}/payments",
                           json={"amount": 999999, "method": "cash"}, headers=self.h)
        self.assertEqual(over.status_code, 409)
        self.assertIn("$", over.json()["detail"])
        receipt = self.c.get(f"/api/payments/{created.json()['payment']['id']}/receipt", headers=self.h)
        self.assertEqual(receipt.status_code, 200, receipt.text)
        self.c.put("/api/spa/currency", json={"currency": "INR"}, headers=self.h)


class TestSpaSettings(Base):
    def test_admin_sets_regional_settings(self):
        cur = self.c.get("/api/spa/settings", headers=self.h).json()
        self.assertEqual((cur["currency"], cur["timezone"], cur["phone_code"], cur["tax_label"], cur["date_format"]),
                         ("INR", "Asia/Kolkata", "91", "Tax", "d MMM yyyy"))
        body = {"currency": "AED", "timezone": "Asia/Dubai", "phone_code": "971", "tax_label": "VAT",
                "default_tax_rate": 5, "date_format": "dd/MM/yyyy"}
        self.assertEqual(self.c.put("/api/spa/settings", json={**body, "timezone": "Mars/Base"}, headers=self.h).status_code, 422)
        self.assertEqual(self.c.put("/api/spa/settings", json={**body, "phone_code": "+971"}, headers=self.h).status_code, 422)
        r = self.c.put("/api/spa/settings", json=body, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        me = self.c.get("/api/auth/me", headers=self.h).json()
        self.assertEqual((me["currency"], me["timezone"], me["phone_code"], me["tax_label"]), ("AED", "Asia/Dubai", "971", "VAT"))
        self.assertEqual(float(me["default_tax_rate"]), 5.0)
        self.assertEqual(self.c.get("/api/spas", headers=self.h).json()[0]["currency"], "AED")
        self.c.put("/api/spa/settings", json={"currency": "INR", "timezone": "Asia/Kolkata", "phone_code": "91",
                   "tax_label": "Tax", "default_tax_rate": 18, "date_format": "d MMM yyyy"}, headers=self.h)


class TestAppointmentTax(Base):
    def test_tax_is_optional_and_included_in_direct_payment_balance(self):
        therapist, service, customer = self.seed()
        created = self.post(
            "/api/appointments",
            customer_id=customer, therapist_id=therapist, service_id=service,
            start_at="2026-11-20T10:00", apply_tax=True, tax_rate=18,
            complete_now=True, collect_amount=500, collect_method="upi",
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["payment"]["balance_due"], 1860.0)
        row = next(x for x in self.c.get(
            "/api/appointments?date=2026-11-20", headers=self.h
        ).json() if x["id"] == created.json()["id"])
        self.assertTrue(row["tax_applied"])
        self.assertEqual(float(row["tax_rate"]), 18.0)
        self.assertEqual(float(row["tax_amount"]), 360.0)
        self.assertEqual(float(row["balance_due"]), 1860.0)
        receipt = self.c.get(
            f"/api/payments/{created.json()['payment']['id']}/receipt", headers=self.h
        )
        self.assertEqual(receipt.status_code, 200, receipt.text)
        self.assertTrue(receipt.content.startswith(b"%PDF"))

    def test_tax_defaults_off_and_can_be_enabled_on_edit(self):
        therapist, service, customer = self.seed()
        created = self.post(
            "/api/appointments", customer_id=customer, therapist_id=therapist,
            service_id=service, start_at="2026-11-20T10:00",
        )
        self.assertEqual(created.status_code, 201, created.text)
        aid = created.json()["id"]
        row = next(x for x in self.c.get(
            "/api/appointments?date=2026-11-20", headers=self.h
        ).json() if x["id"] == aid)
        self.assertFalse(row["tax_applied"])
        self.assertEqual(float(row["tax_amount"]), 0.0)
        edited = self.c.put(f"/api/appointments/{aid}", headers=self.h, json={
            "customer_id": customer, "therapist_id": therapist, "service_id": service,
            "start_at": "2026-11-20T10:00", "apply_tax": True, "tax_rate": 5,
        })
        self.assertEqual(edited.status_code, 200, edited.text)
        row = next(x for x in self.c.get(
            "/api/appointments?date=2026-11-20", headers=self.h
        ).json() if x["id"] == aid)
        self.assertTrue(row["tax_applied"])
        self.assertEqual(float(row["tax_amount"]), 100.0)

    def test_tax_rate_requires_explicit_opt_in(self):
        therapist, service, customer = self.seed()
        response = self.post(
            "/api/appointments", customer_id=customer, therapist_id=therapist,
            service_id=service, start_at="2026-11-20T10:00", tax_rate=18,
        )
        self.assertEqual(response.status_code, 422)


class TestOpsInsights(Base):
    def test_spread_splits_minutes_across_hours(self):
        from app.routes.ops_insights import spread
        self.assertEqual(spread(9 * 60 + 30, 11 * 60 + 15), {9: 30, 10: 60, 11: 15})
        self.assertEqual(spread(600, 600), {})

    def test_utilisation_counts_booked_against_rostered(self):
        t, s, c = self.seed()
        sh = self.post("/api/shifts", name="Day", start_time="10:00", end_time="12:00").json()["id"]
        self.post("/api/shift-assignments", therapist_id=t, shift_id=sh, day_of_week=0)  # Mondays
        self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-16T10:30")  # a Monday, 60 min
        r = self.c.get("/api/reports/utilisation?date_from=2026-11-16&date_to=2026-11-22", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        b = r.json()
        cells = {(x["dow"], x["hour"]): x for x in b["cells"]}
        self.assertEqual((b["first_hour"], b["last_hour"]), (10, 11))
        self.assertEqual((cells[(0, 10)]["rostered_min"], cells[(0, 10)]["booked_min"]), (60, 30))
        self.assertEqual((cells[(0, 11)]["rostered_min"], cells[(0, 11)]["booked_min"]), (60, 30))
        self.assertEqual(b["totals"], {"rostered_min": 120, "booked_min": 60, "utilisation": 0.5})
        self.assertEqual(b["therapists"][0]["utilisation"], 0.5)

    def test_utilisation_rejects_bad_ranges_and_staff(self):
        self.assertEqual(self.c.get("/api/reports/utilisation?date_from=2026-11-20&date_to=2026-11-01", headers=self.h).status_code, 422)
        self.assertEqual(self.c.get("/api/reports/utilisation?date_from=2026-01-01&date_to=2026-12-31", headers=self.h).status_code, 422)
        self.post("/api/users", username="front", password="frontdesk1", role="staff")
        tok = self.c.post("/api/auth/login", json={"username": "front", "password": "frontdesk1"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        self.assertEqual(self.c.get("/api/reports/utilisation", headers=h).status_code, 403)
        self.assertEqual(self.c.get("/api/dues", headers=h).status_code, 403)

    def test_dues_combine_appointments_and_memberships(self):
        t, s, c = self.seed()
        # an old visit entered from records may still owe money (a visit completed today is settled at checkout)
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00",
                      complete_now=True).json()["id"]
        self.assertEqual(self.c.get("/api/dues", headers=self.h).json()["totals"]["total_due"], 2000)
        self.post(f"/api/appointments/{a}/payments", amount=500, method="cash")
        self.post(f"/api/customers/{c}/plans", plan_type="rupees", amount=3000, price_paid=3000, paid=False, name="Wallet")
        r = self.c.get("/api/dues", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        b = r.json()
        self.assertEqual(len(b["customers"]), 1)
        row = b["customers"][0]
        self.assertEqual((row["customer"], row["appointment_due"], row["membership_due"], row["total_due"]), ("Ravi", 1500, 3000, 4500))
        self.assertEqual({i["type"] for i in row["items"]}, {"appointment", "membership"})
        self.assertEqual(b["totals"]["total_due"], 4500)
        self.assertEqual(self.c.get("/api/dues?q=zzz", headers=self.h).json()["customers"], [])
        self.assertEqual(len(self.c.get("/api/dues?q=9990", headers=self.h).json()["customers"]), 1)

    def test_utilisation_defaults_to_last_28_days(self):
        b = self.c.get("/api/reports/utilisation", headers=self.h).json()
        self.assertEqual((dt_date(b["date_to"]) - dt_date(b["date_from"])).days, 27)


def dt_date(v):
    return datetime.strptime(v[:10], "%Y-%m-%d")


class TestAppointmentById(Base):
    def test_filter_by_id_ignores_date_and_is_spa_scoped(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00").json()["id"]
        self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-21T10:00")
        r = self.c.get(f"/api/appointments?id={a}", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([x["id"] for x in r.json()], [a])
        self.assertEqual(r.json()[0]["customer"], "Ravi")
        self.assertEqual(self.c.get("/api/appointments?id=99999999", headers=self.h).json(), [])

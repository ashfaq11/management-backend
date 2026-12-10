"""Sign-in hardening: password hashing, brute-force throttling, idle sessions, headers, migrations."""
import hashlib
import io
import logging
import os
import pathlib
import re
import unittest
import uuid
from unittest.mock import patch

import psycopg

from app import migrate as migrate_mod
from app import netutil, security, throttle
from tests.test_spa import DSN, Base

try:
    import pypdf
except ImportError:  # tests-only dependency
    pypdf = None

ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestPasswordHashing(unittest.TestCase):
    def test_scrypt_round_trip_and_wrong_password(self):
        h = security.hash_password("correct horse")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertTrue(security.verify_password("correct horse", h))
        self.assertFalse(security.verify_password("wrong", h))
        self.assertFalse(security.needs_rehash(h))

    def test_legacy_pbkdf2_hashes_still_verify_and_are_flagged_for_upgrade(self):
        salt = b"0123456789abcdef"
        legacy = f"pbkdf2$200000${salt.hex()}${hashlib.pbkdf2_hmac('sha256', b'old-pass', salt, 200_000).hex()}"
        self.assertTrue(security.verify_password("old-pass", legacy))
        self.assertFalse(security.verify_password("nope", legacy))
        self.assertTrue(security.needs_rehash(legacy))

    def test_garbage_hashes_never_verify(self):
        for bad in ("", "x", "scrypt$1$2", "pbkdf2$a$b$c", "md5$1$2$3"):
            self.assertFalse(security.verify_password("x", bad))


class TestClientIp(unittest.TestCase):
    def test_only_the_entry_added_by_our_proxy_is_trusted(self):
        h = [(b"x-forwarded-for", b"6.6.6.6, 203.0.113.9")]  # the client forged the left side
        with patch.dict(os.environ, {"SPA_TRUSTED_PROXIES": "1"}):
            self.assertEqual(netutil.client_ip(h, "10.0.0.1"), "203.0.113.9")
        with patch.dict(os.environ, {"SPA_TRUSTED_PROXIES": "0"}):  # exposed directly: header is ignored
            self.assertEqual(netutil.client_ip(h, "198.51.100.7"), "198.51.100.7")
        with patch.dict(os.environ, {"SPA_TRUSTED_PROXIES": "1"}):
            self.assertEqual(netutil.client_ip([], "198.51.100.7"), "198.51.100.7")


class TestMigrationFiles(unittest.TestCase):
    LEGACY_DUPLICATES = {34}  # two 034_* files were applied in production before this check existed; never renamed

    def test_numeric_order_and_unique_prefixes(self):
        files = migrate_mod.migration_files()
        nums = [int(re.match(r"(\d+)_", f.name).group(1)) for f in files]
        self.assertEqual(nums, sorted(nums), "migrations must apply in numeric order")
        dupes = {n for n in nums if nums.count(n) > 1}
        self.assertEqual(dupes - self.LEGACY_DUPLICATES, set(), "new migrations need a unique number")
        names = [f.name for f in files]
        self.assertGreater(names.index(next(n for n in names if n.startswith("1000_"))),
                           names.index("999_ask_ai.sql"), "1000_* must sort after the legacy 999_ask_ai")


@unittest.skipUnless(DSN, "set TEST_PG_DSN to run the tests against a Postgres database")
class TestSignInHardening(Base):
    def login(self, user="admin", pw="TestAdmin!2345", ip="203.0.113.1"):
        return self.c.post("/api/auth/login", json={"username": user, "password": pw}, headers={"X-Forwarded-For": ip})

    def test_five_wrong_passwords_lock_that_user_from_that_address_even_for_the_right_password(self):
        for _ in range(5):
            self.assertEqual(self.login(pw="wrong").status_code, 401)
        locked = self.login()  # correct password, but locked
        self.assertEqual(locked.status_code, 429)
        self.assertGreater(int(locked.headers["Retry-After"]), 0)

    def test_a_stranger_elsewhere_cannot_lock_the_real_user_out(self):
        for _ in range(8):
            self.login(pw="wrong", ip="198.51.100.66")
        self.assertEqual(self.login(ip="203.0.113.1").status_code, 200)

    def test_success_resets_the_counter(self):
        for _ in range(4):
            self.login(pw="wrong")
        self.assertEqual(self.login().status_code, 200)
        for _ in range(4):
            self.assertEqual(self.login(pw="wrong").status_code, 401)  # would be locked if the 4 had been kept

    def test_unknown_users_are_throttled_too_and_look_the_same(self):
        for _ in range(5):
            r = self.login(user="ghost", pw="x")
            self.assertEqual((r.status_code, r.json()["detail"]), (401, "Invalid username or password"))
        self.assertEqual(self.login(user="ghost", pw="x").status_code, 429)

    def test_lock_expires(self):
        for _ in range(5):
            self.login(pw="wrong")
        self.app.state.db.run("UPDATE login_throttle SET locked_until = now() - interval '1 second'")
        self.assertEqual(self.login().status_code, 200)

    def test_failures_survive_the_request_rollback(self):
        self.login(pw="wrong")
        row = self.app.state.db.one("SELECT failures FROM login_throttle WHERE throttle_key LIKE 'ui:admin|%%'")
        self.assertEqual(row["failures"], 1)

    def test_old_pbkdf2_hash_is_upgraded_on_sign_in(self):
        db = self.app.state.db
        salt = b"abcdefghijklmnop"
        legacy = f"pbkdf2$200000${salt.hex()}${hashlib.pbkdf2_hmac('sha256', b'TestAdmin!2345', salt, 200_000).hex()}"
        db.run("UPDATE users SET password_hash=%s WHERE username='admin'", (legacy,))
        self.assertEqual(self.login().status_code, 200)
        self.assertTrue(db.one("SELECT password_hash FROM users WHERE username='admin'")["password_hash"].startswith("scrypt$"))
        self.assertEqual(self.login().status_code, 200)  # and still works afterwards

    def test_changing_password_with_a_wrong_current_password_is_throttled(self):
        body = {"current_password": "nope", "new_password": "Another!Pass123"}
        codes = [self.c.post("/api/auth/password", json=body, headers=self.h).status_code for _ in range(6)]
        self.assertEqual(codes[:5], [400] * 5)
        self.assertEqual(codes[5], 429)

    def test_idle_session_is_rejected_and_activity_keeps_it_alive(self):
        db = self.app.state.db
        self.assertEqual(self.c.get("/api/auth/me", headers=self.h).status_code, 200)
        db.run("UPDATE sessions SET last_seen_at = now() - interval '3 hours'")
        self.assertEqual(self.c.get("/api/auth/me", headers=self.h).status_code, 401)
        tok = self.login().json()["token"]
        db.run("UPDATE sessions SET last_seen_at = now() - interval '90 minutes'")  # within the 2h default
        self.assertEqual(self.c.get("/api/auth/me", headers={"Authorization": f"Bearer {tok}"}).status_code, 200)
        self.assertLess(db.one("SELECT EXTRACT(EPOCH FROM now()-max(last_seen_at)) AS s FROM sessions")["s"], 60)

    def test_cleanup_removes_expired_and_idle_sessions_and_old_throttle_rows(self):
        db = self.app.state.db
        self.login()
        db.run("UPDATE sessions SET expires_at = now() - interval '1 minute' WHERE token_hash IN "
               "(SELECT token_hash FROM sessions ORDER BY created_at LIMIT 1)")
        self.login(pw="wrong", ip="198.51.100.9")
        db.run("UPDATE login_throttle SET window_started_at = now() - interval '2 days'")
        db.cleanup()
        self.assertEqual(db.one("SELECT count(*) AS n FROM login_throttle")["n"], 0)
        self.assertEqual(db.one("SELECT count(*) AS n FROM sessions WHERE expires_at < now()")["n"], 0)

    def test_login_no_longer_sweeps_the_sessions_table(self):
        db = self.app.state.db
        db.run("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES('stale',(SELECT min(id) FROM users),now()-interval '1 hour')")
        self.login()
        self.assertEqual(db.one("SELECT count(*) AS n FROM sessions WHERE token_hash='stale'")["n"], 1)

    def test_responses_carry_security_headers(self):
        r = self.c.get("/api/health", headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertEqual(r.headers["x-frame-options"], "DENY")
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertIn("max-age=", r.headers["strict-transport-security"])
        self.assertNotIn("strict-transport-security", self.c.get("/api/health").headers)  # plain http: no HSTS

    def test_public_signup_is_rate_limited_per_address(self):
        codes = []
        for i in range(12):
            r = self.c.post("/api/auth/register", headers={"X-Forwarded-For": "203.0.113.50"},
                            json={"spa_name": f"Spa {i}", "username": f"owner{i}", "password": "Str0ng!Passw0rd",
                                  "contact_phone": "9845011122", "address": "12 Lake Road", "rooms": 3, "therapist_count": 4,
                                  "owner_name": "Owner", "owner_phone": "9845011122"})
            codes.append(r.status_code)
        self.assertIn(429, codes)
        self.assertEqual(codes[-1], 429)


@unittest.skipUnless(DSN, "set TEST_PG_DSN to run the tests against a Postgres database")
class TestMigrationChecksums(unittest.TestCase):
    def setUp(self):
        self.schema = "t_" + uuid.uuid4().hex[:12]

    def tearDown(self):
        with psycopg.connect(DSN, autocommit=True) as c:
            c.execute(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE")

    def test_checksums_are_recorded_backfilled_and_edits_are_flagged(self):
        migrate_mod.migrate(DSN, self.schema)
        with psycopg.connect(DSN, autocommit=True) as c:
            c.execute(f"SET search_path TO {self.schema}")
            self.assertEqual(c.execute("SELECT count(*) FROM schema_migrations WHERE checksum IS NULL").fetchone()[0], 0)
            c.execute("UPDATE schema_migrations SET checksum=NULL WHERE version LIKE '001%'")  # an install from before checksums
            c.execute("UPDATE schema_migrations SET checksum='deadbeef' WHERE version LIKE '002%'")  # an edited migration
        with self.assertLogs("spa.migrate", level=logging.WARNING) as logs:
            self.assertEqual(migrate_mod.migrate(DSN, self.schema), [])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("002_", logs.output[0])
        with psycopg.connect(DSN) as c:
            c.execute(f"SET search_path TO {self.schema}")
            self.assertIsNotNone(c.execute("SELECT checksum FROM schema_migrations WHERE version LIKE '001%'").fetchone()[0])
        with patch.dict(os.environ, {"SPA_STRICT_MIGRATIONS": "1"}), self.assertRaises(RuntimeError):
            migrate_mod.migrate(DSN, self.schema)


@unittest.skipUnless(DSN, "set TEST_PG_DSN to run the tests against a Postgres database")
class TestAppointmentPaging(Base):
    def test_limit_offset_search_and_total_count(self):
        t, s, _ = self.seed()
        meera = self.post("/api/customers", name="Meera Nair", phone="9990002222").json()["id"]
        ravi = self.post("/api/customers", name="Ravi Kumar", phone="9990003333").json()["id"]
        for i in range(5):
            cust = meera if i % 2 else ravi
            r = self.post("/api/appointments", customer_id=cust, therapist_id=t, service_id=s, start_at=f"2026-11-10T{9 + i * 2:02d}:00")
            self.assertEqual(r.status_code, 201, r.text)
        base = "/api/appointments?from=2026-11-10&to=2026-11-10"
        full = self.c.get(base, headers=self.h)
        self.assertEqual((len(full.json()), full.headers["X-Total-Count"]), (5, "5"))
        page = self.c.get(base + "&limit=2&offset=2", headers=self.h)
        self.assertEqual([a["id"] for a in page.json()], [a["id"] for a in full.json()][2:4])
        self.assertEqual(page.headers["X-Total-Count"], "5")  # total is for the whole match, not the page
        found = self.c.get(base + "&q=meera", headers=self.h)
        self.assertEqual({a["customer"] for a in found.json()}, {"Meera Nair"})
        self.assertEqual(found.headers["X-Total-Count"], "2")
        self.assertEqual(len(self.c.get(base + "&q=99900033", headers=self.h).json()), 3)  # phone digits
        self.assertEqual(self.c.get(base + "&limit=0", headers=self.h).status_code, 422)
        self.assertEqual(self.c.get(base + "&limit=1501", headers=self.h).status_code, 422)


@unittest.skipUnless(DSN, "set TEST_PG_DSN to run the tests against a Postgres database")
class TestAppointmentDiscountIsShown(Base):
    def setUp(self):
        super().setUp()
        self.t, self.s, self.cust = self.seed()  # Massage, list price 2000
        r = self.post("/api/appointments", customer_id=self.cust, therapist_id=self.t, service_id=self.s,
                      start_at="2026-11-10T10:00", discount_type="percent", discount_value=25)
        self.assertEqual(r.status_code, 201, r.text)
        self.aid = r.json()["id"]

    def test_list_and_pos_picker_carry_the_discount(self):
        row = self.c.get("/api/appointments?date=2026-11-10", headers=self.h).json()[0]
        self.assertEqual((row["price"], row["discount"], row["discount_type"], row["discount_value"]), (1500, 500, "percent", 25))
        pos = self.c.get(f"/api/pos/appointments?customer_id={self.cust}", headers=self.h).json()[0]
        self.assertEqual((pos["price"], pos["discount"], pos["discount_type"], pos["discount_value"]), (1500, 500, "percent", 25))

    @unittest.skipUnless(pypdf, "pypdf is needed to read the receipt (pip install -r requirements-dev.txt)")
    def test_payment_receipt_shows_the_discount(self):
        paid = self.post(f"/api/appointments/{self.aid}/payments", amount=1500, method="cash")
        self.assertEqual(paid.status_code, 201, paid.text)
        r = self.c.get(f"/api/appointments/{self.aid}/receipt", headers=self.h)
        self.assertEqual(r.status_code, 200)
        text = " ".join(page.extract_text() for page in pypdf.PdfReader(io.BytesIO(r.content)).pages)
        for expected in ("Service list price", "2,000.00", "Discount (25%)", "500.00", "Paid towards service", "1,500.00"):
            self.assertIn(expected, text)

    def test_report_lists_discount_and_totals_it(self):
        self.c.patch(f"/api/appointments/{self.aid}/status", json={"status": "completed"}, headers=self.h)
        rep = self.c.get("/api/reports/summary?month=2026-11", headers=self.h).json()
        self.assertEqual(rep["discount_total"], 500)
        self.assertEqual(rep["lines"][0]["discount"], 500)


@unittest.skipUnless(DSN, "set TEST_PG_DSN to run the tests against a Postgres database")
class TestCustomerMembershipsPage(Base):
    def plan(self, cust, **body):
        r = self.c.post(f"/api/customers/{cust}/plans", json={"payment_method": "cash", **body}, headers=self.h)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def test_lists_every_membership_not_just_this_months_sales(self):
        t, s, cust = self.seed()
        old = self.plan(cust, name="Winter hours", plan_type="hours", amount=10, price_paid=9000)
        self.plan(cust, name="Wallet", plan_type="rupees", amount=5000)
        self.app.state.db.run("UPDATE customer_plans SET created_at = now() - interval '5 months' WHERE id=%s", (old,))
        month = self.app.state.db.one("SELECT to_char(now(), 'YYYY-MM') AS m")["m"]

        sales = self.c.get(f"/api/reports/insights/plans?month={month}", headers=self.h).json()
        self.assertEqual([r[1].split(" #")[0] for r in sales["rows"]], ["Wallet"])  # the sales report is by purchase date: unchanged
        members = self.c.get("/api/reports/insights/memberships", headers=self.h).json()
        self.assertEqual(sorted(r[1].split(" #")[0] for r in members["rows"]), ["Wallet", "Winter hours"])
        self.assertEqual(members["columns"][:11], sales["columns"])  # the page's column order is unchanged
        self.assertEqual(members["columns"][11:], ["Last used", "Sessions used", "Top-ups", "Notes"])

    def test_row_has_usage_topups_and_past_visits(self):
        t, s, cust = self.seed()
        pid = self.plan(cust, name="Hours", plan_type="hours", amount=5, price_paid=4000)
        up = self.post(f"/api/customers/{cust}/plans/{pid}/topup", amount=2, price_paid=1500)
        self.assertEqual(up.status_code, 201, up.text)
        self.app.state.db.run("INSERT INTO plan_past_usage(plan_id,spa_id,used_on,amount,note) SELECT %s,spa_id,'2026-01-15',1,'Massage' "
                              "FROM customer_plans WHERE id=%s", (pid, pid))
        row = self.c.get("/api/reports/insights/memberships", headers=self.h).json()["rows"][0]
        cols = dict(zip(self.c.get("/api/reports/insights/memberships", headers=self.h).json()["columns"], row))
        self.assertEqual((cols["Customer"], cols["Plan"].split(" #")[0], cols["Bought"], cols["Balance"], cols["Price"]), ("Ravi", "Hours", 7, 7, 4000))
        self.assertEqual((cols["Sessions used"], cols["Top-ups"], cols["Last used"]), (1, 1, "2026-01-15"))
        self.assertEqual(self.c.get("/api/reports/insights/memberships/xlsx", headers=self.h).status_code, 200)
        self.assertEqual(self.c.get("/api/reports/insights/memberships/pdf", headers=self.h).status_code, 200)


class TestThrottleKeys(unittest.TestCase):
    def test_keys_are_case_insensitive_per_user(self):
        self.assertEqual(throttle.keys_for("Admin ", "1.2.3.4"), throttle.keys_for("admin", "1.2.3.4"))
        self.assertNotEqual(throttle.keys_for("admin", "1.2.3.4")["ui"], throttle.keys_for("admin", "5.6.7.8")["ui"])


if __name__ == "__main__":
    unittest.main()

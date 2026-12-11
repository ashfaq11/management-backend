"""A booking that loses a race for a slot gets "slot taken", never a server error."""
from unittest.mock import patch

from psycopg import errors as pgerr

from app.db import Tx
from tests.test_spa import Base


class TestBookingRace(Base):
    def deadlock_on(self, sql_start, method):
        real = getattr(Tx, method)

        def fake(tx, sql, args=()):
            if sql.lstrip().startswith(sql_start):
                raise pgerr.DeadlockDetected("deadlock detected")
            return real(tx, sql, args)
        return patch.object(Tx, method, fake)

    def test_new_booking_that_deadlocks_is_slot_taken(self):
        t, s, c = self.seed()
        with self.deadlock_on("INSERT INTO appointments", "insert"):
            r = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.c.get("/api/appointments?date=2026-11-20", headers=self.h).json(), [])

    def test_reopening_that_deadlocks_is_slot_taken(self):
        t, s, c = self.seed()
        a = self.post("/api/appointments", customer_id=c, therapist_id=t, service_id=s, start_at="2026-11-20T10:00").json()["id"]
        self.c.patch(f"/api/appointments/{a}/status", json={"status": "cancelled"}, headers=self.h)
        with self.deadlock_on("UPDATE appointments SET status", "run"):
            r = self.c.patch(f"/api/appointments/{a}/status", json={"status": "booked"}, headers=self.h)
        self.assertEqual(r.status_code, 409, r.text)

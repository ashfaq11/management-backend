"""Utilisation heatmap and outstanding dues (admin only)."""
import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Query

MAX_DAYS = 92
DEFAULT_OPEN, DEFAULT_CLOSE = 9, 21  # therapists with no roster are treated as working 09:00-21:00 (as the dashboard does)


def _minutes(t: dt.time) -> int:
    return t.hour * 60 + t.minute


def as_dt(v) -> dt.datetime:
    """The database layer returns timestamps as ISO text for some columns; accept both."""
    return v if isinstance(v, dt.datetime) else dt.datetime.fromisoformat(str(v).replace(" ", "T"))


def as_date(v) -> dt.date:
    return as_dt(v).date() if not (isinstance(v, dt.date) and not isinstance(v, dt.datetime)) else v


def spread(start_min: int, end_min: int) -> dict[int, int]:
    """Split [start_min, end_min) of one day into minutes per clock hour."""
    out: dict[int, int] = {}
    cur = max(0, start_min)
    end = min(24 * 60, end_min)
    while cur < end:
        hour = cur // 60
        nxt = min(end, (hour + 1) * 60)
        out[hour] = out.get(hour, 0) + (nxt - cur)
        cur = nxt
    return out


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin

    @router.get("/api/reports/utilisation")
    def utilisation(date_from: dt.date | None = None, date_to: dt.date | None = None, u=Depends(admin)):
        """Booked minutes against rostered minutes, by weekday (0=Mon) and clock hour, plus per-therapist totals."""
        today = as_date(db.one("SELECT CURRENT_DATE AS d")["d"])
        hi = date_to or today
        lo = date_from or (hi - dt.timedelta(days=27))
        if lo > hi:
            raise HTTPException(422, "date_from must not be after date_to")
        if (hi - lo).days + 1 > MAX_DAYS:
            raise HTTPException(422, f"Choose at most {MAX_DAYS} days")
        spa = u["spa"]
        therapists = db.all("SELECT id, name FROM therapists WHERE spa_id=%s AND is_active ORDER BY lower(name)", (spa,))
        roster: dict[tuple[int, int], list[tuple[int, int]]] = {}
        rostered_ids: set[int] = set()
        for a in db.all("""SELECT a.therapist_id, a.day_of_week, sh.start_time, sh.end_time
                           FROM therapist_shift_assignments a
                           JOIN shifts sh ON sh.id=a.shift_id AND sh.spa_id=a.spa_id AND sh.is_active
                           WHERE a.spa_id=%s""", (spa,)):
            rostered_ids.add(a["therapist_id"])
            roster.setdefault((a["therapist_id"], a["day_of_week"]), []).append((_minutes(a["start_time"]), _minutes(a["end_time"])))
        cells = {(d, h): {"dow": d, "hour": h, "rostered_min": 0, "booked_min": 0} for d in range(7) for h in range(24)}
        per = {t["id"]: {"therapist_id": t["id"], "therapist": t["name"], "rostered_min": 0, "booked_min": 0} for t in therapists}
        day = lo
        while day <= hi:
            dow = day.weekday()
            for t in therapists:
                spans = roster.get((t["id"], dow), []) if t["id"] in rostered_ids else [(DEFAULT_OPEN * 60, DEFAULT_CLOSE * 60)]
                for s, e in spans:
                    for hour, mins in spread(s, e).items():
                        cells[(dow, hour)]["rostered_min"] += mins
                        per[t["id"]]["rostered_min"] += mins
            day += dt.timedelta(days=1)
        for r in db.all("""SELECT therapist_id, start_at, duration_min FROM appointments
                           WHERE spa_id=%s AND status IN ('booked','completed')
                             AND start_at::date BETWEEN %s AND %s""", (spa, lo, hi)):
            start = as_dt(r["start_at"])
            s = start.hour * 60 + start.minute
            for hour, mins in spread(s, s + int(r["duration_min"])).items():
                cells[(start.weekday(), hour)]["booked_min"] += mins
            if r["therapist_id"] in per:
                per[r["therapist_id"]]["booked_min"] += min(int(r["duration_min"]), 24 * 60 - s)
        used = [c for c in cells.values() if c["rostered_min"] or c["booked_min"]]
        first = min((c["hour"] for c in used), default=DEFAULT_OPEN)
        last = max((c["hour"] for c in used), default=DEFAULT_CLOSE - 1)
        out_cells = [c for c in cells.values() if first <= c["hour"] <= last]
        for c in out_cells:
            c["utilisation"] = round(c["booked_min"] / c["rostered_min"], 3) if c["rostered_min"] else None
        rostered = sum(p["rostered_min"] for p in per.values())
        booked = sum(p["booked_min"] for p in per.values())
        for p in per.values():
            p["utilisation"] = round(p["booked_min"] / p["rostered_min"], 3) if p["rostered_min"] else None
        return {"date_from": lo, "date_to": hi, "first_hour": first, "last_hour": last, "cells": out_cells,
                "therapists": list(per.values()),
                "totals": {"rostered_min": rostered, "booked_min": booked,
                           "utilisation": round(booked / rostered, 3) if rostered else None}}

    @router.get("/api/dues")
    def dues(q: str = Query("", max_length=80), u=Depends(admin)):
        """Customers who owe money: completed appointments not fully paid plus unpaid membership sales and top-ups."""
        spa = u["spa"]
        like = f"%{q.strip().lower()}%"
        appts = db.all("""WITH due_rows AS (
            SELECT a.id, a.customer_id, a.start_at, s.name AS service,
                   GREATEST(a.price + COALESCE(a.tax_amount,0) - a.waived_amount - COALESCE(red.covered,0) - COALESCE(pay.net_paid,0),0) AS due
            FROM appointments a JOIN services s ON s.id=a.service_id
            LEFT JOIN LATERAL (
              SELECT CASE WHEN r.covered IS NULL THEN a.price ELSE r.covered END AS covered
              FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.spa_id=a.spa_id
                AND r.reversed_at IS NULL ORDER BY r.id DESC LIMIT 1) red ON TRUE
            LEFT JOIN LATERAL (
              SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                    WHERE rf.payment_id=p.id AND rf.spa_id=p.spa_id),0)) AS net_paid
              FROM payments p WHERE p.appointment_id=a.id AND p.spa_id=a.spa_id) pay ON TRUE
            WHERE a.spa_id=%s AND a.status='completed')
          SELECT id, customer_id, start_at, service, due FROM due_rows WHERE due > 0.01""", (spa,))
        plans = db.all("""SELECT id, customer_id, name, price_paid AS due, created_at AS at, 'plan' AS kind
                          FROM customer_plans WHERE spa_id=%s AND paid_at IS NULL AND COALESCE(price_paid,0)>0""", (spa,))
        topups = db.all("""SELECT x.id, p.customer_id, p.name, x.price_paid AS due, x.created_at AS at, 'topup' AS kind
                           FROM plan_topups x JOIN customer_plans p ON p.id=x.plan_id AND p.spa_id=x.spa_id
                           WHERE x.spa_id=%s AND x.paid_at IS NULL AND COALESCE(x.price_paid,0)>0""", (spa,))
        by: dict[int, dict] = {}
        today = as_date(db.one("SELECT CURRENT_DATE AS d")["d"])

        def entry(cid):
            return by.setdefault(cid, {"customer_id": cid, "appointment_due": 0.0, "appointment_count": 0,
                                       "membership_due": 0.0, "membership_count": 0, "oldest": None, "items": []})

        def touch(e, when):
            d = as_date(when)
            if e["oldest"] is None or d < e["oldest"]:
                e["oldest"] = d

        for r in appts:
            e = entry(r["customer_id"])
            e["appointment_due"] += float(r["due"]); e["appointment_count"] += 1; touch(e, r["start_at"])
            e["items"].append({"type": "appointment", "ref": r["id"], "label": r["service"], "amount": float(r["due"]), "on": r["start_at"]})
        for r in plans + topups:
            e = entry(r["customer_id"])
            e["membership_due"] += float(r["due"]); e["membership_count"] += 1; touch(e, r["at"])
            e["items"].append({"type": "membership" if r["kind"] == "plan" else "topup", "ref": r["id"],
                               "label": r["name"], "amount": float(r["due"]), "on": r["at"]})
        names = {c["id"]: c for c in db.all("SELECT id, name, phone FROM customers WHERE spa_id=%s AND id = ANY(%s)",
                                            (spa, list(by) or [0]))}
        rows = []
        for cid, e in by.items():
            c = names.get(cid)
            if not c or (q.strip() and like.strip("%") not in f"{c['name']} {c['phone'] or ''}".lower()):
                continue
            e["customer"], e["phone"] = c["name"], c["phone"]
            e["total_due"] = round(e["appointment_due"] + e["membership_due"], 2)
            e["appointment_due"], e["membership_due"] = round(e["appointment_due"], 2), round(e["membership_due"], 2)
            e["days_overdue"] = (today - e["oldest"]).days if e["oldest"] else 0
            e["items"].sort(key=lambda i: str(i["on"]))
            rows.append(e)
        rows.sort(key=lambda r: (-r["total_due"], r["customer"].lower()))
        rows = rows[:500]
        return {"customers": rows,
                "totals": {"customers": len(rows), "total_due": round(sum(r["total_due"] for r in rows), 2),
                           "appointment_due": round(sum(r["appointment_due"] for r in rows), 2),
                           "membership_due": round(sum(r["membership_due"] for r in rows), 2)}}

    return router

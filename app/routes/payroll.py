"""payroll routes."""
import datetime as dt
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .. import payroll
from ..schemas import AbsenceIn, BonusIn, DeductionIn


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    check_month = ctx.check_month
    period = ctx.period

    def attendance(spa: int, month: str, therapist_id: Optional[int] = None) -> list[dict]:
        """Each therapist's shift days in the month (up to today), days away and days present.
        Shown for information only: absences never reduce pay."""
        lo, hi = period(month, None, None)
        rows = db.all("""WITH days AS (
                              SELECT d::date AS day FROM generate_series(%s::date, LEAST(%s::date - 1, CURRENT_DATE), '1 day') d
                            ), staff AS (
                              SELECT t.id, t.spa_id, t.name, t.is_active, t.joined_on FROM therapists t
                              WHERE t.spa_id=%s AND (%s::int IS NULL OR t.id=%s) AND (t.is_active OR EXISTS (
                                SELECT 1 FROM appointments ap WHERE ap.spa_id=t.spa_id AND ap.therapist_id=t.id
                                  AND ap.start_at >= %s AND ap.start_at < %s))
                            ), sched AS (
                              SELECT DISTINCT x.therapist_id, days.day FROM days
                              JOIN therapist_shift_assignments x ON x.day_of_week=EXTRACT(ISODOW FROM days.day)::int-1
                              JOIN staff st ON st.id=x.therapist_id AND st.spa_id=x.spa_id
                              JOIN shifts sh ON sh.id=x.shift_id AND sh.spa_id=x.spa_id AND sh.is_active
                              WHERE x.spa_id=%s AND (st.joined_on IS NULL OR days.day >= st.joined_on)
                              UNION
                              SELECT st.id, days.day FROM days CROSS JOIN staff st
                              WHERE (st.joined_on IS NULL OR days.day >= st.joined_on)
                                AND NOT EXISTS (SELECT 1 FROM therapist_shift_assignments x
                                                WHERE x.spa_id=st.spa_id AND x.therapist_id=st.id)
                            ), attendance AS (
                              SELECT sc.therapist_id, COUNT(*) AS scheduled,
                                     COALESCE(SUM(CASE WHEN ab.id IS NULL THEN 0 WHEN ab.half_day THEN 0.5 ELSE 1 END),0) AS away
                              FROM sched sc LEFT JOIN therapist_absences ab
                                ON ab.spa_id=%s AND ab.therapist_id=sc.therapist_id
                               AND ab.on_date=sc.day AND ab.on_date <= CURRENT_DATE GROUP BY sc.therapist_id
                            )
                            SELECT st.id AS therapist_id, st.name AS therapist, st.is_active,
                                   COALESCE(a.scheduled,0) AS scheduled, COALESCE(a.away,0) AS away
                            FROM staff st LEFT JOIN attendance a ON a.therapist_id=st.id
                            ORDER BY lower(st.name)""",
                         (lo, hi, spa, therapist_id, therapist_id, lo, hi, spa, spa))
        for r in rows:
            r["scheduled"] = int(r["scheduled"])
            r["away"] = min(float(r["away"]), float(r["scheduled"]))
            r["present"] = max(float(r["scheduled"]) - r["away"], 0)
        return rows

    @router.get("/api/reports/incentives")
    def incentives(month: str = Query(...), u=Depends(admin)):
        check_month(month)
        rows = [payroll.compute_payslip(db, t, month) for t in
                db.all("SELECT * FROM therapists WHERE spa_id=%s AND is_active ORDER BY lower(name)", (u["spa"],))]
        days = {a["therapist_id"]: a for a in attendance(u["spa"], month)}
        for r in rows:
            r.pop("lines"); r.pop("bonuses")
            a = days.get(r["therapist_id"]) or {}
            r["present_days"] = a.get("present", 0); r["shift_days"] = a.get("scheduled", 0); r["away_days"] = a.get("away", 0)
        return {"month": month, "therapists": rows,
                "total_incentive": round(sum(r["incentive"] + r["hourly_incentive"] + r["extra_incentive"] for r in rows), 2),
                "total_payroll": round(sum(r["net_pay"] for r in rows), 2)}

    def payslip_for(tid: int, month: str, spa: int):
        check_month(month)
        t = db.one("SELECT * FROM therapists WHERE id=%s AND spa_id=%s", (tid, spa))
        if not t:
            raise HTTPException(404, "Therapist not found")
        p = payroll.compute_payslip(db, t, month)
        p["therapist_profile"] = {k: t.get(k) for k in ("phone", "bank_name", "bank_account_name", "bank_account_number",
                                                          "bank_ifsc", "upi_id")}
        a = (attendance(spa, month, tid) or [{}])[0]
        p["attendance"] = {"shift_days": a.get("scheduled", 0), "away_days": a.get("away", 0), "present_days": a.get("present", 0)}
        return p

    @router.get("/api/bonuses")
    def bonuses(month: str | None = Query(None), therapist_id: int | None = Query(None),
                date_from: dt.date | None = Query(None, alias="from"), date_to: dt.date | None = Query(None, alias="to"),
                u=Depends(admin)):
        lo, hi = period(month, date_from, date_to)
        sql = """SELECT b.id, b.therapist_id, t.name AS therapist, b.on_date, b.amount, b.note, b.appointment_id,
                        u.username AS added_by, b.created_at
                 FROM therapist_bonuses b JOIN therapists t ON t.id=b.therapist_id
                 LEFT JOIN users u ON u.id=b.created_by
                 WHERE b.spa_id=%s AND b.on_date >= %s AND b.on_date < %s"""
        args: list = [u["spa"], lo, hi]
        if therapist_id is not None:
            sql += " AND b.therapist_id=%s"; args.append(therapist_id)
        return db.all(sql + " ORDER BY b.on_date DESC, b.id DESC", args)

    @router.post("/api/bonuses", status_code=201)
    def add_bonus(b: BonusIn, u=Depends(admin)):
        if not db.one("SELECT 1 FROM therapists WHERE id=%s AND spa_id=%s", (b.therapist_id, u["spa"])):
            raise HTTPException(404, "Therapist not found")
        if b.appointment_id is not None and not db.one(
                "SELECT 1 FROM appointments WHERE id=%s AND therapist_id=%s", (b.appointment_id, b.therapist_id)):
            raise HTTPException(404, "Appointment not found for this therapist")
        bid = db.insert("""INSERT INTO therapist_bonuses(therapist_id,on_date,amount,note,appointment_id,created_by,spa_id)
                           VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                        (b.therapist_id, b.on_date, b.amount, (b.note or "").strip() or None, b.appointment_id, u["id"],
                         u["spa"]))
        return {"id": bid}

    @router.delete("/api/bonuses/{bid}", status_code=204)
    def delete_bonus(bid: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_bonuses WHERE id=%s AND spa_id=%s", (bid, u["spa"])):
            raise HTTPException(404, "Not found")
        return Response(status_code=204)

    @router.get("/api/payroll/{tid}/{month}")
    def payslip(tid: int, month: str, u=Depends(admin)):
        return payslip_for(tid, month, u["spa"])

    @router.get("/api/payroll/{tid}/{month}/pdf")
    def payslip_pdf(tid: int, month: str, u=Depends(admin)):
        p = payslip_for(tid, month, u["spa"])
        name = re.sub(r"[^A-Za-z0-9_-]", "_", p["therapist"])
        return Response(payroll.payslip_pdf(p, u["spa_name"], u.get("username", "")), media_type="application/pdf",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{payroll.file_name(u["spa_name"], "Payslip", name, month)}.pdf"'})

    @router.get("/api/deductions")
    def deductions(month: str = Query(...), therapist_id: Optional[int] = None, u=Depends(admin)):
        check_month(month)
        lo, hi = period(month, None, None)
        sql = """SELECT d.*, t.name AS therapist FROM therapist_deductions d JOIN therapists t ON t.id=d.therapist_id
                 WHERE d.spa_id=%s AND d.on_date >= %s AND d.on_date < %s"""
        args: list = [u["spa"], lo, hi]
        if therapist_id:
            sql += " AND d.therapist_id=%s"; args.append(therapist_id)
        return db.all(sql + " ORDER BY d.on_date DESC, d.id DESC", tuple(args))

    @router.post("/api/deductions", status_code=201)
    def add_deduction(b: DeductionIn, u=Depends(admin)):
        if not db.one("SELECT 1 FROM therapists WHERE id=%s AND spa_id=%s", (b.therapist_id, u["spa"])):
            raise HTTPException(404, "Therapist not found")
        return {"id": db.insert("""INSERT INTO therapist_deductions(spa_id,therapist_id,kind,amount,reason,on_date,created_by)
                                   VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                                (u["spa"], b.therapist_id, b.kind, b.amount, b.reason.strip(), b.on_date, u["id"]))}

    @router.delete("/api/deductions/{did}", status_code=204)
    def delete_deduction(did: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_deductions WHERE id=%s AND spa_id=%s", (did, u["spa"])):
            raise HTTPException(404, "Deduction not found")

    @router.get("/api/absences")
    def absences(month: str = Query(...), u=Depends(admin)):
        """The month's absences, and each therapist's attendance: shift days scheduled (up to today), days away, present."""
        check_month(month)
        lo, hi = period(month, None, None)
        rows = db.all("""SELECT x.*, t.name AS therapist FROM therapist_absences x JOIN therapists t ON t.id=x.therapist_id
                         WHERE x.spa_id=%s AND x.on_date >= %s AND x.on_date < %s ORDER BY x.on_date, t.name""", (u["spa"], lo, hi))
        att = attendance(u["spa"], month)
        return {"month": month, "absences": rows, "attendance": att}

    @router.post("/api/absences", status_code=201)
    def add_absence(b: AbsenceIn, u=Depends(admin)):
        therapist = db.one("SELECT joined_on FROM therapists WHERE id=%s AND spa_id=%s", (b.therapist_id, u["spa"]))
        if not therapist:
            raise HTTPException(404, "Therapist not found")
        if therapist["joined_on"]:
            therapist["joined_on"] = dt.date.fromisoformat(str(therapist["joined_on"])[:10])
        if therapist["joined_on"] and b.on_date < therapist["joined_on"]:
            raise HTTPException(422, "Absence cannot be recorded before the therapist's joining date")
        end = b.to_date or b.on_date
        if therapist["joined_on"] and end < therapist["joined_on"]:
            raise HTTPException(422, "Absence cannot be recorded before the therapist's joining date")
        if end < b.on_date or (end - b.on_date).days > 62:
            raise HTTPException(422, "Pick a range of up to 2 months")
        n = 0
        with db.tx() as t:
            d = b.on_date
            while d <= end:
                n += t.run("""INSERT INTO therapist_absences(spa_id,therapist_id,on_date,kind,half_day,note,created_by)
                              VALUES(%s,%s,%s,%s,%s,%s,%s)
                              ON CONFLICT (therapist_id,on_date) DO UPDATE SET kind=EXCLUDED.kind, half_day=EXCLUDED.half_day,
                                note=EXCLUDED.note""",
                           (u["spa"], b.therapist_id, d, b.kind, b.half_day, (b.note or "").strip() or None, u["id"]))
                d += dt.timedelta(days=1)
        return {"days": n}

    @router.delete("/api/absences/{aid}", status_code=204)
    def delete_absence(aid: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_absences WHERE id=%s AND spa_id=%s", (aid, u["spa"])):
            raise HTTPException(404, "Absence not found")

    ctx.absences = absences
    return router

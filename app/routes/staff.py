"""staff routes."""

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg import errors as pgerr

from ..schemas import (
    THERAPIST_DETAILS,
    ServiceIn,
    ShiftAssignmentIn,
    ShiftIn,
    TherapistIn,
    details,
)


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    member = ctx.member

    @router.get("/api/therapists")
    def therapists(u=Depends(member)):
        return db.all("SELECT * FROM therapists WHERE spa_id=%s ORDER BY lower(name)", (u["spa"],))

    @router.post("/api/therapists", status_code=201)
    def add_therapist(b: TherapistIn, u=Depends(admin)):
        cols = ",".join(THERAPIST_DETAILS)
        marks = ",".join(["%s"] * len(THERAPIST_DETAILS))
        return {"id": db.insert(f"""INSERT INTO therapists(name,phone,fixed_salary,incentive_percent,is_active,joined_on,spa_id,
                                                         {cols}) VALUES(%s,%s,%s,%s,%s,%s,%s,{marks})""",
                                (b.name.strip(), b.phone, b.fixed_salary, b.incentive_percent, b.is_active, b.joined_on,
                                 u["spa"], *details(b)))}

    @router.put("/api/therapists/{tid}")
    def edit_therapist(tid: int, b: TherapistIn, u=Depends(admin)):
        sets = ",".join(f"{n}=%s" for n in THERAPIST_DETAILS)
        if not db.run(f"""UPDATE therapists SET name=%s,phone=%s,fixed_salary=%s,incentive_percent=%s,is_active=%s,
                          joined_on=%s,{sets} WHERE id=%s AND spa_id=%s""",
                      (b.name.strip(), b.phone, b.fixed_salary, b.incentive_percent, b.is_active, b.joined_on,
                       *details(b), tid, u["spa"])):
            raise HTTPException(404, "Therapist not found")
        return {"id": tid}

    @router.get("/api/shifts")
    def shifts(u=Depends(member)):
        return db.all("SELECT * FROM shifts WHERE spa_id=%s ORDER BY start_time, lower(name)", (u["spa"],))

    @router.post("/api/shifts", status_code=201)
    def add_shift(b: ShiftIn, u=Depends(admin)):
        if not b.name.strip():
            raise HTTPException(422, "Shift name cannot be blank")
        if b.start_time.tzinfo is not None or b.end_time.tzinfo is not None:
            raise HTTPException(422, "Shift times must be local times without a timezone")
        if b.end_time <= b.start_time:
            raise HTTPException(422, "Shift end time must be later than start time")
        try:
            return {"id": db.insert(
                "INSERT INTO shifts(spa_id,name,start_time,end_time,is_active) VALUES(%s,%s,%s,%s,%s)",
                (u["spa"], b.name.strip(), b.start_time, b.end_time, b.is_active))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A shift with this name already exists")

    @router.put("/api/shifts/{sid}")
    def edit_shift(sid: int, b: ShiftIn, u=Depends(admin)):
        if not b.name.strip():
            raise HTTPException(422, "Shift name cannot be blank")
        if b.start_time.tzinfo is not None or b.end_time.tzinfo is not None:
            raise HTTPException(422, "Shift times must be local times without a timezone")
        if b.end_time <= b.start_time:
            raise HTTPException(422, "Shift end time must be later than start time")
        try:
            n = db.run(
                "UPDATE shifts SET name=%s,start_time=%s,end_time=%s,is_active=%s WHERE id=%s AND spa_id=%s",
                (b.name.strip(), b.start_time, b.end_time, b.is_active, sid, u["spa"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A shift with this name already exists")
        if not n:
            raise HTTPException(404, "Shift not found")
        return {"id": sid}

    @router.get("/api/shift-assignments")
    def shift_assignments(therapist_id: int | None = Query(None), u=Depends(member)):
        sql = """SELECT a.id, a.therapist_id, t.name AS therapist, a.shift_id, s.name AS shift_name,
                        s.start_time, s.end_time, s.is_active AS shift_is_active, a.day_of_week
                 FROM therapist_shift_assignments a
                 JOIN therapists t ON t.id=a.therapist_id AND t.spa_id=a.spa_id
                 JOIN shifts s ON s.id=a.shift_id AND s.spa_id=a.spa_id
                 WHERE a.spa_id=%s"""
        args: list = [u["spa"]]
        if therapist_id is not None:
            sql += " AND a.therapist_id=%s"; args.append(therapist_id)
        return db.all(sql + " ORDER BY t.name, a.day_of_week", args)

    @router.post("/api/shift-assignments", status_code=201)
    def assign_shift(b: ShiftAssignmentIn, u=Depends(admin)):
        with db.tx() as t:
            if not t.one("SELECT 1 FROM therapists WHERE id=%s AND spa_id=%s",
                         (b.therapist_id, u["spa"])):
                raise HTTPException(404, "Therapist not found")
            if not t.one("SELECT 1 FROM shifts WHERE id=%s AND spa_id=%s AND is_active",
                         (b.shift_id, u["spa"])):
                raise HTTPException(404, "Active shift not found")
            aid = t.insert(
                """INSERT INTO therapist_shift_assignments(spa_id,therapist_id,shift_id,day_of_week)
                   VALUES(%s,%s,%s,%s)
                   ON CONFLICT (spa_id,therapist_id,day_of_week)
                   DO UPDATE SET shift_id=EXCLUDED.shift_id""",
                (u["spa"], b.therapist_id, b.shift_id, b.day_of_week))
        return {"id": aid}

    @router.delete("/api/shift-assignments/{aid}", status_code=204)
    def remove_shift_assignment(aid: int, u=Depends(admin)):
        if not db.run("DELETE FROM therapist_shift_assignments WHERE id=%s AND spa_id=%s",
                      (aid, u["spa"])):
            raise HTTPException(404, "Shift assignment not found")
        return Response(status_code=204)

    @router.get("/api/services")
    def services(u=Depends(member)):
        return db.all("SELECT * FROM services WHERE spa_id=%s ORDER BY lower(name)", (u["spa"],))

    @router.post("/api/services", status_code=201)
    def add_service(b: ServiceIn, u=Depends(admin)):
        try:
            return {"id": db.insert("INSERT INTO services(name,price,duration_min,is_active,spa_id) VALUES(%s,%s,%s,%s,%s)",
                                    (b.name.strip(), b.price, b.duration_min, b.is_active, u["spa"]))}
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A service with this name and duration already exists")

    @router.put("/api/services/{sid}")
    def edit_service(sid: int, b: ServiceIn, u=Depends(admin)):
        try:
            n = db.run("UPDATE services SET name=%s,price=%s,duration_min=%s,is_active=%s WHERE id=%s AND spa_id=%s",
                       (b.name.strip(), b.price, b.duration_min, b.is_active, sid, u["spa"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A service with this name and duration already exists")
        if not n:
            raise HTTPException(404, "Service not found")
        return {"id": sid}

    ctx.services = services
    ctx.therapists = therapists
    return router

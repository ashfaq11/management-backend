"""support routes."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..schemas import SupportMessageIn, SupportTicketIn, SupportTicketUpdate


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    current_user = ctx.current_user
    superadmin = ctx.superadmin

    def ticket_access(ticket_id: int, u):
        ticket = db.one("SELECT * FROM support_tickets WHERE id=%s", (ticket_id,))
        if not ticket:
            raise HTTPException(404, "Support ticket not found")
        if u["role"] != "superadmin" and ticket["management_id"] != u["management_id"]:
            raise HTTPException(404, "Support ticket not found")
        return ticket

    def ticket_payload(ticket, include_contact=False):
        management = db.one("SELECT name,contact_phone,contact_email,owner_name,owner_phone FROM managements WHERE id=%s", (ticket["management_id"],))
        creator = db.one("SELECT username FROM users WHERE id=%s", (ticket["created_by"],))
        payload = {**ticket, "management_name": management["name"] if management else None,
                   "requester": creator["username"] if creator else "Former user"}
        if include_contact and management:
            payload.update({"contact_phone": management["contact_phone"], "contact_email": management["contact_email"],
                            "owner_name": management["owner_name"], "owner_phone": management["owner_phone"]})
        payload["messages"] = db.all(
            """SELECT m.id,m.sender_id,m.sender_role,m.message,m.created_at,u.username AS sender
               FROM support_ticket_messages m LEFT JOIN users u ON u.id=m.sender_id
               WHERE m.ticket_id=%s ORDER BY m.created_at,m.id""", (ticket["id"],))
        return payload

    @router.get("/api/support/tickets")
    def support_tickets(status: Optional[str] = Query(None), u=Depends(current_user)):
        if u["role"] == "superadmin":
            where, args = (" WHERE t.status=%s", (status,)) if status else ("", ())
            return db.all(
                """SELECT t.*,p.name AS management_name,usr.username AS requester,p.contact_phone,p.contact_email,p.owner_name,p.owner_phone
                   FROM support_tickets t JOIN managements p ON p.id=t.management_id
                   LEFT JOIN users usr ON usr.id=t.created_by""" + where +
                " ORDER BY CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END,t.updated_at DESC",
                args)
        if not u["management_id"]:
            raise HTTPException(400, "A business account is required to view support tickets")
        where, args = (" AND status=%s", (status,)) if status else ("", ())
        return db.all(
            """SELECT id,management_id,created_by,subject,category,priority,status,assigned_to,resolution,created_at,updated_at,resolved_at
               FROM support_tickets WHERE management_id=%s""" + where + " ORDER BY updated_at DESC",
            (u["management_id"], *args))

    @router.post("/api/support/tickets", status_code=201)
    def create_support_ticket(b: SupportTicketIn, u=Depends(current_user)):
        if not u["management_id"] or u["role"] == "superadmin":
            raise HTTPException(400, "Select a business account before raising a ticket")
        with db.tx() as t:
            tid = t.insert(
                """INSERT INTO support_tickets(management_id,created_by,subject,category,priority)
                   VALUES(%s,%s,%s,%s,%s)""",
                (u["management_id"],u["id"],b.subject.strip(),b.category,b.priority))
            t.run(
                """INSERT INTO support_ticket_messages(ticket_id,sender_id,sender_role,message)
                   VALUES(%s,%s,%s,%s)""", (tid,u["id"],u["role"],b.message.strip()))
        return ticket_payload(db.one("SELECT * FROM support_tickets WHERE id=%s", (tid,)))

    @router.get("/api/support/tickets/{ticket_id}")
    def get_support_ticket(ticket_id: int, u=Depends(current_user)):
        return ticket_payload(ticket_access(ticket_id, u), include_contact=u["role"] == "superadmin")

    @router.post("/api/support/tickets/{ticket_id}/messages", status_code=201)
    def add_support_message(ticket_id: int, b: SupportMessageIn, u=Depends(current_user)):
        ticket_access(ticket_id, u)
        with db.tx() as t:
            t.run(
                """INSERT INTO support_ticket_messages(ticket_id,sender_id,sender_role,message)
                   VALUES(%s,%s,%s,%s)""", (ticket_id,u["id"],u["role"],b.message.strip()))
            if u["role"] == "superadmin":
                t.run("""UPDATE support_tickets SET status=CASE WHEN status IN ('resolved','closed') THEN status
                                  ELSE 'waiting_on_user' END,updated_at=now() WHERE id=%s""", (ticket_id,))
            else:
                t.run("""UPDATE support_tickets SET status=CASE WHEN status IN ('resolved','closed') THEN 'open'
                                  ELSE status END,updated_at=now(),resolved_at=NULL,resolution=NULL WHERE id=%s""",
                      (ticket_id,))
        return get_support_ticket(ticket_id, u)

    @router.patch("/api/support/tickets/{ticket_id}")
    def update_support_ticket(ticket_id: int, b: SupportTicketUpdate, u=Depends(superadmin)):
        ticket_access(ticket_id, u)
        if b.status == "resolved" and not (b.resolution or "").strip():
            raise HTTPException(422, "Add a resolution summary before resolving this ticket")
        if b.assigned_to is not None:
            assignee = db.one("SELECT id FROM users WHERE id=%s AND role='superadmin' AND is_active", (b.assigned_to,))
            if not assignee:
                raise HTTPException(422, "Assignee must be an active superadmin")
        db.run(
            """UPDATE support_tickets SET status=%s,priority=COALESCE(%s,priority),resolution=%s,
                       assigned_to=COALESCE(%s,assigned_to),resolved_at=CASE WHEN %s='resolved' THEN COALESCE(resolved_at,now())
                                                       WHEN %s IN ('open','in_progress','waiting_on_user') THEN NULL
                                                       ELSE resolved_at END,
                       updated_at=now() WHERE id=%s""",
            (b.status,b.priority,(b.resolution or "").strip() or None,b.assigned_to,b.status,b.status,ticket_id))
        return ticket_payload(db.one("SELECT * FROM support_tickets WHERE id=%s", (ticket_id,)), include_contact=True)

    return router

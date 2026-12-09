"""pos routes."""
import datetime as dt
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Response

from .. import payroll
from ..idempotency import begin as begin_idempotency
from ..idempotency import finish as finish_idempotency
from ..schemas import PosCheckoutIn


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    member = ctx.member
    payment_due = ctx.payment_due

    @router.get("/api/pos/appointments")
    def pos_appointments(customer_id: int, u=Depends(member)):
        if not db.one("SELECT 1 FROM customers WHERE id=%s AND management_id=%s", (customer_id, u["management"])):
            raise HTTPException(404, "Customer not found")
        return db.all("""SELECT a.id,a.customer_id,a.start_at,a.status,a.price,a.duration_min,
                                a.discount,a.discount_type,a.discount_value,
                                a.tax_applied,a.tax_rate,a.tax_amount,
                                s.name AS service,t.name AS therapist,
                                GREATEST(a.price+COALESCE(a.tax_amount,0)-COALESCE(pay.paid_amount,0)-COALESCE(red.covered,0),0) AS balance_due
                         FROM appointments a JOIN services s ON s.id=a.service_id
                         JOIN therapists t ON t.id=a.therapist_id
                         LEFT JOIN LATERAL (
                           SELECT SUM(p.amount-COALESCE((SELECT SUM(rf.amount) FROM payment_refunds rf
                             WHERE rf.payment_id=p.id AND rf.management_id=p.management_id),0)) AS paid_amount
                           FROM payments p WHERE p.appointment_id=a.id AND p.management_id=a.management_id
                         ) pay ON TRUE
                         LEFT JOIN LATERAL (
                           SELECT CASE WHEN r.covered IS NULL THEN a.price ELSE r.covered END AS covered
                           FROM plan_redemptions r WHERE r.appointment_id=a.id AND r.management_id=a.management_id
                             AND r.reversed_at IS NULL ORDER BY r.created_at DESC,r.id DESC LIMIT 1
                         ) red ON TRUE
                         WHERE a.customer_id=%s AND a.management_id=%s AND a.status IN ('booked','completed')
                           AND NOT EXISTS (SELECT 1 FROM pos_sales ps WHERE ps.appointment_id=a.id AND ps.management_id=a.management_id)
                         ORDER BY a.start_at DESC LIMIT 100""", (customer_id, u["management"]))

    def pos_invoice_response(sale_id: int, u):
        sale = db.one("""SELECT ps.*, c.name AS customer, c.phone, sp.name AS management_name, sp.logo_data_url,
                                sp.address AS management_address, sp.gstin, sp.contact_phone, sp.contact_email
                         FROM pos_sales ps LEFT JOIN customers c ON c.id=ps.customer_id AND c.management_id=ps.management_id
                         JOIN managements sp ON sp.id=ps.management_id
                         WHERE ps.id=%s AND ps.management_id=%s""", (sale_id, u["management"]))
        if not sale:
            raise HTTPException(404, "Invoice not found")
        items = db.all("""SELECT item_type,description,quantity,unit_price,discount_amount,tax_amount,line_total
                          FROM pos_sale_items WHERE sale_id=%s AND management_id=%s ORDER BY id""", (sale_id, u["management"]))
        tenders = db.all("""SELECT method,reference,amount FROM payments
                            WHERE pos_sale_id=%s AND management_id=%s ORDER BY received_at,id""", (sale_id, u["management"]))
        name = payroll.file_name(u["management_name"], "Invoice", sale["invoice_number"])
        return Response(payroll.pos_invoice_pdf(sale, items, tenders, u["management_name"]), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})

    @router.get("/api/pos/sales/{sale_id}/invoice")
    def pos_sale_invoice(sale_id: int, u=Depends(member)):
        return pos_invoice_response(sale_id, u)

    @router.get("/api/pos/sales")
    def pos_sales(received_on: dt.date | None = None, from_date: dt.date | None = None,
                  to_date: dt.date | None = None, q: str = "", u=Depends(member)):
        # Preserve the legacy single-day default while allowing bounded invoice-history searches.
        if from_date is None and to_date is None:
            day = received_on or db.one("SELECT CURRENT_DATE AS d")["d"]
            from_date = to_date = day
        elif from_date is None:
            from_date = to_date
        elif to_date is None:
            to_date = from_date
        if from_date > to_date:
            raise HTTPException(422, "from_date must be on or before to_date")
        term = q.strip()[:120]
        pattern = f"%{term}%"
        return db.all("""SELECT ps.id,ps.invoice_number,ps.created_at,ps.subtotal,ps.discount,ps.tax_amount,
                                 ps.tip_amount,ps.total,c.name AS customer,COUNT(i.id) AS item_count
                          FROM pos_sales ps LEFT JOIN customers c ON c.id=ps.customer_id AND c.management_id=ps.management_id
                          LEFT JOIN pos_sale_items i ON i.sale_id=ps.id AND i.management_id=ps.management_id
                          WHERE ps.management_id=%s AND ps.created_at::date >= %s AND ps.created_at::date <= %s
                            AND (%s = '' OR ps.invoice_number ILIKE %s OR COALESCE(c.name,'') ILIKE %s)
                          GROUP BY ps.id,c.name ORDER BY ps.created_at DESC LIMIT 500""",
                       (u["management"], from_date, to_date, term, pattern, pattern))

    @router.post("/api/pos/checkout", status_code=201)
    def pos_checkout(b: PosCheckoutIn, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), u=Depends(member)):
        money = payroll.money
        with db.tx() as t:
            cached, idem_id = begin_idempotency(t, u, "POST /api/pos/checkout", idempotency_key, b)
            if cached is not None:
                return cached
            appointment = None
            appointment_due = Decimal("0.00")
            customer_id = b.customer_id
            if b.appointment_id:
                appointment = t.one("""SELECT a.*,s.name AS service,t.name AS therapist
                                        FROM appointments a JOIN services s ON s.id=a.service_id
                                        JOIN therapists t ON t.id=a.therapist_id
                                        WHERE a.id=%s AND a.management_id=%s FOR UPDATE OF a""",
                                     (b.appointment_id, u["management"]))
                if not appointment:
                    raise HTTPException(404, "Appointment not found")
                if appointment["status"] in ("cancelled", "no_show"):
                    raise HTTPException(409, "Cancelled or no-show appointments cannot be checked out")
                if customer_id is not None and customer_id != appointment["customer_id"]:
                    raise HTTPException(409, "The selected appointment belongs to a different customer")
                customer_id = appointment["customer_id"]
                if t.one("SELECT 1 FROM pos_sales WHERE appointment_id=%s AND management_id=%s", (b.appointment_id, u["management"])):
                    raise HTTPException(409, "This appointment already has a POS invoice")
                appointment_due = money(payment_due(t, appointment, u["management"]))
                if appointment.get("tax_amount") and money(appointment.get("tax_amount")) > 0:
                    raise HTTPException(422, "This appointment already has a tax snapshot. Use its appointment payment receipt instead of creating a second POS tax invoice.")

            if b.packages and customer_id is None:
                raise HTTPException(422, "Choose a customer before selling a membership")
            if customer_id is None:
                walkin_phone = f"WALKIN-{u['management']}"
                walkin = t.one("SELECT id FROM customers WHERE management_id=%s AND phone=%s FOR UPDATE",
                               (u["management"], walkin_phone))
                customer_id = walkin["id"] if walkin else t.insert(
                    "INSERT INTO customers(management_id,name,phone,notes) VALUES(%s,'Walk-in customer',%s,'POS walk-in profile')",
                    (u["management"], walkin_phone))
            elif not t.one("SELECT id FROM customers WHERE id=%s AND management_id=%s FOR UPDATE", (customer_id, u["management"])):
                raise HTTPException(404, "Customer not found")

            cart = []
            if appointment:
                cart.append({"item_type":"appointment","description":appointment["service"],
                             "appointment_id":appointment["id"],"product_id":None,"package_id":None,
                             "quantity":Decimal("1"),"unit_price":appointment_due,"gross":appointment_due,
                             "stock":None,"package":None})
            for line in b.products:
                product = t.one("SELECT * FROM products WHERE id=%s AND management_id=%s AND is_active FOR UPDATE",
                                (line.product_id, u["management"]))
                if not product:
                    raise HTTPException(404, f"Product {line.product_id} is unavailable")
                qty = line.quantity.quantize(Decimal("0.001"))
                stock = Decimal(str(product["stock_qty"]))
                if qty > stock:
                    raise HTTPException(409, f"Only {stock} units of {product['name']} are in stock")
                unit = money(product["price"])
                cart.append({"item_type":"product","description":product["name"],"appointment_id":None,
                             "product_id":product["id"],"package_id":None,"quantity":qty,"unit_price":unit,
                             "cost_price":money(product["cost_price"]),"gross":money(unit*qty),"stock":product,"package":None})
            for line in b.packages:
                package = t.one("SELECT * FROM plan_packages WHERE id=%s AND management_id=%s AND is_active FOR UPDATE",
                                (line.package_id, u["management"]))
                if not package:
                    raise HTTPException(404, f"Membership package {line.package_id} is unavailable")
                unit = money(package["price"])
                for _ in range(line.quantity):
                    cart.append({"item_type":"membership","description":package["name"],"appointment_id":None,
                                 "product_id":None,"package_id":package["id"],"quantity":Decimal("1"),
                                 "unit_price":unit,"gross":unit,"stock":None,"package":package})
            if not cart:
                raise HTTPException(422, "Add an appointment, retail product or membership to the invoice")

            subtotal = money(sum((x["gross"] for x in cart), Decimal("0")))
            if b.discount_type == "percent":
                discount = money(subtotal * b.discount_value / Decimal("100"))
            elif b.discount_type == "amount":
                discount = money(b.discount_value)
            else:
                discount = Decimal("0.00")
            if discount > subtotal:
                raise HTTPException(422, "Discount cannot exceed the invoice subtotal")

            discount_left = discount
            for index, line in enumerate(cart):
                if index == len(cart)-1:
                    line_discount = discount_left
                elif subtotal > 0:
                    line_discount = min(money(discount * line["gross"] / subtotal), line["gross"])
                else:
                    line_discount = Decimal("0.00")
                line["discount"] = line_discount
                line["net"] = money(line["gross"] - line_discount)
                discount_left = money(discount_left - line_discount)

            taxable = money(subtotal - discount)
            tax = money(taxable * b.tax_rate / Decimal("100"))
            tip = money(b.tip_amount)
            total = money(taxable + tax + tip)
            tender_total = money(sum((x.amount for x in b.payments), Decimal("0")))
            if total > 0 and abs(tender_total - total) > Decimal("0.01"):
                raise HTTPException(422, f"Payment split must equal the invoice total of Rs {total:.2f}")
            if total == 0 and tender_total != 0:
                raise HTTPException(422, "A zero-value invoice cannot accept a payment")

            appointment_discount = sum((x["discount"] for x in cart if x["item_type"] == "appointment"), Decimal("0"))
            appointment_balance = money(max(Decimal("0"), appointment_due - appointment_discount))
            if appointment_discount > appointment_due:
                raise HTTPException(409, "Appointment discount exceeds the amount still due")

            sid = t.insert("""INSERT INTO pos_sales(management_id,customer_id,appointment_id,subtotal,discount,tax_rate,tax_amount,
                                                        tip_amount,total,notes,created_by)
                              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                           (u["management"],customer_id,b.appointment_id,subtotal,discount,b.tax_rate,tax,tip,total,
                            (b.notes or "").strip() or None,u["id"]))
            invoice_no = f"INV-{sid:06d}"
            t.run("UPDATE pos_sales SET invoice_number=%s WHERE id=%s", (invoice_no,sid))

            if appointment:
                if appointment_discount:
                    old_discount = money(appointment.get("discount") or 0)
                    t.run("""UPDATE appointments SET price=price-%s, discount=discount+%s,
                                      discount_type='amount', discount_value=%s,
                                      status='completed', updated_at=now() WHERE id=%s AND management_id=%s""",
                          (appointment_discount,appointment_discount,old_discount+appointment_discount,
                           appointment["id"],u["management"]))
                else:
                    t.run("UPDATE appointments SET status='completed',updated_at=now() WHERE id=%s AND management_id=%s",
                          (appointment["id"],u["management"]))

            plan_method = b.payments[0].method if b.payments and len({x.method for x in b.payments}) == 1 else None
            item_tax_left = tax
            plan_ids = []
            service_remaining = appointment_balance
            for index, line in enumerate(cart):
                if index == len(cart)-1:
                    line_tax = item_tax_left
                elif taxable > 0:
                    line_tax = min(money(tax * line["net"] / taxable), item_tax_left)
                else:
                    line_tax = Decimal("0.00")
                item_tax_left = money(item_tax_left - line_tax)

                plan_id = None
                if line["item_type"] == "membership":
                    pk = line["package"]
                    expires = dt.date.today() + dt.timedelta(days=int(pk["validity_days"])) if pk["validity_days"] else None
                    plan_id = t.insert("""INSERT INTO customer_plans(customer_id,management_id,name,plan_type,purchased_amount,balance,
                                                                        expires_on,notes,price_paid,paid_at,package_id,payment_method)
                                          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,now(),%s,%s)""",
                                       (customer_id,u["management"],pk["name"],pk["plan_type"],pk["amount"],pk["amount"],expires,
                                        "Sold on POS invoice " + invoice_no,line["net"],pk["id"],plan_method))
                    plan_ids.append(plan_id)

                t.insert("""INSERT INTO pos_sale_items(sale_id,management_id,item_type,description,appointment_id,product_id,
                                                        package_id,customer_plan_id,quantity,unit_price,cost_price,discount_amount,tax_amount,line_total)
                            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                         (sid,u["management"],line["item_type"],line["description"],line["appointment_id"],line["product_id"],
                          line["package_id"],plan_id,line["quantity"],line["unit_price"],line.get("cost_price", Decimal("0")),
                          line["discount"],line_tax,money(line["net"]+line_tax)))
                if line["item_type"] == "product":
                    product = line["stock"]
                    t.run("UPDATE products SET stock_qty=stock_qty-%s,updated_at=now() WHERE id=%s AND management_id=%s",
                          (line["quantity"],product["id"],u["management"]))
                    t.insert("""INSERT INTO product_stock_movements(management_id,product_id,movement_type,quantity_delta,
                                                                       reference,note,created_by)
                                VALUES(%s,%s,'sale',%s,%s,%s,%s)""",
                             (u["management"],product["id"],-line["quantity"],invoice_no,"POS sale " + invoice_no,u["id"]))

            payment_ids = []
            for tender in b.payments:
                amount_left = tender.amount
                allocated = min(amount_left, service_remaining)
                if allocated > 0:
                    pid = t.insert("""INSERT INTO payments(management_id,appointment_id,pos_sale_id,customer_id,amount,method,
                                                             reference,note,received_by)
                                      VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                   (u["management"],b.appointment_id,sid,customer_id,allocated,tender.method,
                                    (tender.reference or "").strip() or None,(tender.note or "").strip() or None,u["id"]))
                    payment_ids.append(pid)
                    service_remaining = money(service_remaining - allocated)
                    amount_left = money(amount_left - allocated)
                if amount_left > 0:
                    pid = t.insert("""INSERT INTO payments(management_id,appointment_id,pos_sale_id,customer_id,amount,method,
                                                             reference,note,received_by)
                                      VALUES(%s,NULL,%s,%s,%s,%s,%s,%s,%s)""",
                                   (u["management"],sid,customer_id,amount_left,tender.method,
                                    (tender.reference or "").strip() or None,(tender.note or "").strip() or None,u["id"]))
                    payment_ids.append(pid)
            if service_remaining > Decimal("0.01"):
                raise HTTPException(409, "The invoice did not settle the appointment balance")
            result = {"id":sid,"invoice_number":invoice_no,"subtotal":float(subtotal),"discount":float(discount),
                      "tax_amount":float(tax),"tip_amount":float(tip),"total":float(total),
                      "payment_ids":payment_ids,"membership_ids":plan_ids,"appointment_id":b.appointment_id}
            finish_idempotency(t, idem_id, result)
        return result

    ctx.pos_invoice_response = pos_invoice_response
    return router

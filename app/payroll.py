"""Payroll rules, in one place: net = fixed salary + incentive.

Incentive = sum of price of the therapist's COMPLETED appointments in the month
x the therapist's incentive_percent. Prices are snapshotted on the appointment.
"""
import calendar
import datetime as dt
import io
import re
from decimal import ROUND_HALF_UP, Decimal

Q = Decimal("0.01")


def money(v) -> Decimal:
    return Decimal(str(v)).quantize(Q, ROUND_HALF_UP)


def month_bounds(month: str):
    """[first day, first day of next month) as dates: the half-open range used in every monthly query."""
    y, m = map(int, month.split("-"))
    return dt.date(y, m, 1), (dt.date(y + 1, 1, 1) if m == 12 else dt.date(y, m + 1, 1))


def compute_payslip(db, therapist: dict, month: str) -> dict:
    lo, hi = month_bounds(month)
    rows = db.all(
        """SELECT a.id, a.start_at, a.price, c.name AS customer, s.name AS service
           FROM appointments a JOIN customers c ON c.id=a.customer_id
           JOIN services s ON s.id=a.service_id
           WHERE a.therapist_id=%s AND a.status='completed' AND a.start_at >= %s AND a.start_at < %s
           ORDER BY a.start_at""", (therapist["id"], lo, hi))
    revenue = sum((money(r["price"]) for r in rows), Decimal("0"))
    pct = Decimal(str(therapist["incentive_percent"]))
    incentive = money(revenue * pct / 100)
    fixed = money(therapist["fixed_salary"])
    joined_on = therapist.get("joined_on")
    if joined_on:
        if isinstance(joined_on, str):
            joined_on = dt.date.fromisoformat(joined_on[:10])
        eligible_from = max(lo, joined_on)
        eligible_days = max((hi - eligible_from).days, 0)
        fixed = money(fixed * Decimal(eligible_days) / Decimal((hi - lo).days))
    bonuses = db.all(
        """SELECT id, on_date, amount, note FROM therapist_bonuses
           WHERE therapist_id=%s AND on_date >= %s AND on_date < %s ORDER BY on_date, id""",
        (therapist["id"], lo, hi))
    extra = sum((money(b["amount"]) for b in bonuses), Decimal("0"))
    deductions = db.all(
        """SELECT id, on_date, kind, amount, reason FROM therapist_deductions
           WHERE therapist_id=%s AND on_date >= %s AND on_date < %s ORDER BY on_date, id""",
        (therapist["id"], lo, hi))
    cut = sum((money(x["amount"]) for x in deductions), Decimal("0"))
    return {
        "therapist_id": therapist["id"], "therapist": therapist["name"], "month": month,
        "fixed_salary": float(fixed), "services_count": len(rows),
        "service_revenue": float(revenue), "incentive_percent": float(pct),
        "incentive": float(incentive), "extra_incentive": float(extra),
        "deductions_total": float(cut),
        "deductions": [{**x, "amount": float(money(x["amount"]))} for x in deductions],
        "net_pay": float(fixed + incentive + extra - cut), "lines": rows,
        "bonuses": [{**b, "amount": float(money(b["amount"]))} for b in bonuses],
    }


def generated_at() -> dt.datetime:
    """Now, in India time: what every export prints as its generated date."""
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo("Asia/Kolkata"))





def _branded_receipt_pdf(*, business: str, title: str, number: str, issued: str,
                         customer: str, phone: str = "", address: str = "", gstin: str = "",
                         logo_data_url: str = "", details: list | None = None,
                         items: list | None = None, totals: list | None = None,
                         payments: list | None = None, note: str = "") -> bytes:
    """One consistent, branded A5 document system for every customer-facing receipt/invoice."""
    import base64
    import re
    from io import BytesIO
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A5
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    fonts()
    ink, muted = colors.HexColor("#17212b"), colors.HexColor("#667085")
    line, soft, accent = colors.HexColor("#e4e8ec"), colors.HexColor("#f4f7f7"), colors.HexColor("#0e6e6a")
    def st(name, **kw):
        base = dict(fontName="Inter", fontSize=8, leading=11, textColor=ink)
        base.update(kw)
        return ParagraphStyle(name, **base)
    small = st("unified_small", fontSize=7, leading=9, textColor=muted)
    body = st("unified_body")
    right = st("unified_right", alignment=TA_RIGHT)
    label = st("unified_label", fontName="Inter-SemiBold", fontSize=6.5, leading=8, textColor=muted)
    heading = st("unified_heading", fontName="Inter-Bold", fontSize=16, leading=19, alignment=TA_RIGHT)
    amount_style = st("unified_amount", fontName="Inter-Bold", fontSize=15, leading=18,
                      alignment=TA_RIGHT, textColor=accent)
    money = lambda v: "₹{:,.2f}".format(float(v or 0))
    safe = lambda v: escape(str(v or ""))
    story = []
    logo = ""
    match = re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})", logo_data_url or "")
    if match:
        try:
            raw = base64.b64decode(match.group(1), validate=True)
            reader = ImageReader(BytesIO(raw))
            iw, ih = reader.getSize()
            scale = min(52 / max(iw, 1), 42 / max(ih, 1))
            logo = Image(BytesIO(raw), width=iw * scale, height=ih * scale)
        except Exception:
            logo = ""
    brand = [Paragraph(safe(business), st("unified_brand", fontName="Inter-Bold", fontSize=12, leading=15))]
    if address:
        brand.append(Paragraph(safe(address).replace("\\n", "<br/>"), small))
    if gstin:
        brand.append(Paragraph("GSTIN: " + safe(gstin), small))
    right_block = [Paragraph(safe(title).upper(), heading),
                   Paragraph(safe(number) + "<br/>" + safe(issued), st("unified_meta", alignment=TA_RIGHT, fontSize=7, leading=9, textColor=muted))]
    header = Table([[logo, brand, right_block]], colWidths=[48, 185, 126])
    header.setStyle(TableStyle([
        ("VALIGN",(0,0),(-1,-1),"MIDDLE"), ("LEFTPADDING",(0,0),(-1,-1),0),
        ("RIGHTPADDING",(0,0),(-1,-1),4), ("BOTTOMPADDING",(0,0),(-1,-1),10),
        ("LINEBELOW",(0,0),(-1,-1),1,accent)
    ]))
    story += [header, Spacer(1, 12)]
    info = [[Paragraph("BILLED TO", label), Paragraph("DOCUMENT DETAILS", label)],
            [Paragraph("<b>"+safe(customer)+"</b><br/>"+safe(phone), body),
             Paragraph("Number: "+safe(number)+"<br/>Date: "+safe(issued), body)]]
    if details:
        for k, v in details:
            info.append([Paragraph(safe(k), small), Paragraph(safe(v), right)])
    info_table = Table(info, colWidths=[179,179])
    info_table.setStyle(TableStyle([
        ("BACKGROUND",(0,0),(-1,-1),soft),("VALIGN",(0,0),(-1,-1),"TOP"),
        ("LEFTPADDING",(0,0),(-1,-1),8),("RIGHTPADDING",(0,0),(-1,-1),8),
        ("TOPPADDING",(0,0),(-1,-1),6),("BOTTOMPADDING",(0,0),(-1,-1),6)
    ]))
    story += [info_table, Spacer(1, 12)]
    if items:
        story.append(Paragraph("ITEMS & SERVICES", st("unified_items_heading",fontName="Inter-Bold",fontSize=8,leading=10)))
        # Discount and tax columns appear only when some line actually has a discount or tax.
        def _blank(v): return str(v).replace("₹","").replace(",","").replace("−","").strip() in ("", "—", "-", "0", "0.00")
        heads, widths = ["DESCRIPTION","QTY","RATE","DISCOUNT","TAX","AMOUNT"], [128,28,54,48,46,55]
        keep = [c for c in range(6) if c not in (3, 4) or not all(_blank(it[c]) for it in items)]
        spare = sum(widths[c] for c in range(6) if c not in keep)
        widths = [widths[c] + (spare if c == 0 else 0) for c in keep]
        data = [[Paragraph(heads[c], st("unified_th",fontName="Inter-SemiBold",fontSize=6.5,textColor=colors.white)) for c in keep]]
        for item in items:
            data.append([Paragraph(safe(item[c]), small if c == 0 else right) for c in keep])
        tbl=Table(data,colWidths=widths,repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#17212b")),
            ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("LEFTPADDING",(0,0),(-1,-1),5),
            ("RIGHTPADDING",(0,0),(-1,-1),5),("TOPPADDING",(0,0),(-1,-1),7),
            ("BOTTOMPADDING",(0,0),(-1,-1),7),("LINEBELOW",(0,1),(-1,-1),.45,line),
            ("ALIGN",(1,0),(-1,-1),"RIGHT")
        ]))
        story += [Spacer(1,5),tbl,Spacer(1,10)]
    if totals:
        rows=[]
        for idx,(k,v,emphasis) in enumerate(totals):
            rows.append([Paragraph(safe(k), st("unified_total_k_"+str(idx),fontName="Inter-Bold" if emphasis else "Inter",
                                                   fontSize=8 if emphasis else 7.5,alignment=TA_RIGHT)),
                         Paragraph(safe(v), st("unified_total_v_"+str(idx),fontName="Inter-Bold" if emphasis else "Inter",
                                                   fontSize=10 if emphasis else 7.5,alignment=TA_RIGHT,
                                                   textColor=accent if emphasis else ink))])
        summary=Table(rows,colWidths=[235,133])
        summary.setStyle(TableStyle([
            ("BACKGROUND",(0,-1),(-1,-1),soft),("LINEABOVE",(0,-1),(-1,-1),.8,accent),
            ("LEFTPADDING",(0,0),(-1,-1),8),("RIGHTPADDING",(0,0),(-1,-1),8),
            ("TOPPADDING",(0,0),(-1,-1),6),("BOTTOMPADDING",(0,0),(-1,-1),6)
        ]))
        story += [summary,Spacer(1,10)]
    if payments:
        story.append(Paragraph("PAYMENT BREAKDOWN", st("unified_pay_heading",fontName="Inter-Bold",fontSize=8)))
        payrows=[[Paragraph("METHOD",label),Paragraph("REFERENCE",label),Paragraph("AMOUNT",label)]]
        for method,reference,amount in payments:
            payrows.append([Paragraph(safe(method),small),Paragraph(safe(reference or "—"),small),Paragraph(money(amount),right)])
        pt=Table(payrows,colWidths=[124,140,94],repeatRows=1)
        pt.setStyle(TableStyle([("LINEBELOW",(0,0),(-1,-1),.4,line),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                                ("LEFTPADDING",(0,0),(-1,-1),5),("RIGHTPADDING",(0,0),(-1,-1),5),
                                ("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5)]))
        story += [pt,Spacer(1,12)]
    story += [Paragraph(safe(note or "Thank you for choosing us. We appreciate your visit."), st("unified_note",fontSize=7,leading=9,textColor=muted,alignment=TA_RIGHT))]
    out=BytesIO()
    doc=SimpleDocTemplate(out,pagesize=A5,leftMargin=30,rightMargin=30,topMargin=26,bottomMargin=26,
                          title=f"{business} - {title} {number}",author=business,creator="StudioDesk")
    doc.build(story)
    return out.getvalue()


def receipt_pdf(p: dict, refunds: list, business: str) -> bytes:
    """Branded, itemised receipt for an appointment payment, including refunds."""
    received = dt.datetime.fromisoformat(str(p["received_at"]).replace(" ", "T")[:19])
    appt = dt.datetime.fromisoformat(str(p["start_at"]).replace(" ", "T")[:19])
    gross = float(p["amount"])
    service_base = float(p.get("service_price") or gross)
    invoice_total = service_base + float(p.get("tax_amount") or 0)
    tax_paid = (gross * float(p.get("tax_amount") or 0) / invoice_total) if invoice_total else 0.0
    base_paid = gross - tax_paid
    refunded = sum(float(r["amount"]) for r in refunds)
    net = gross - refunded
    items = [[str(p.get("service") or "Service"), "1", f"₹{base_paid:,.2f}", "—",
              f"₹{tax_paid:,.2f}" if p.get("tax_applied") else "—", f"₹{gross:,.2f}"]]
    for refund in refunds:
        items.append(["Refund" + (": " + str(refund.get("reason") or "") if refund.get("reason") else ""),
                      "1", "—", "—", "—", "− ₹{:,.2f}".format(float(refund["amount"]))])
    totals = [("Payment received", "₹{:,.2f}".format(gross), False)]
    if p.get("tax_applied") and tax_paid:
        totals.append((f"Included tax ({float(p.get('tax_rate') or 0):g}%)", "₹{:,.2f}".format(tax_paid), False))
    if refunded:
        totals.append(("Refunds", "− ₹{:,.2f}".format(refunded), False))
    totals.append(("NET AMOUNT RECEIVED", "₹{:,.2f}".format(net), True))
    return _branded_receipt_pdf(
        business=business,title="Payment receipt",number=f"SP-{p['id']:06d}",
        issued=received.strftime("%d %b %Y, %I:%M %p"),customer=p.get("customer") or "Customer",
        phone=p.get("phone") or "",address=p.get("spa_address") or "",gstin=p.get("gstin") or "",
        logo_data_url=p.get("logo_data_url") or "",
        details=[("Appointment",appt.strftime("%d %b %Y, %I:%M %p")),
                 ("Service",p.get("service") or "Service"),("Therapist",p.get("therapist") or "—"),
                 ("Duration",_dur(p.get("duration_min"))),("Payment method",METHODS.get(p.get("method"),p.get("method","—"))),
                 ("Payment reference",p.get("reference") or "—"),("Contact",p.get("spa_contact_phone") or "—"),
                 ("Email",p.get("spa_contact_email") or "—")],
        items=items,totals=totals,note="Computer-generated payment receipt. Please retain it for your records."
    )


def pos_invoice_pdf(sale: dict, items: list[dict], tenders: list[dict], business: str) -> bytes:
    """Branded POS tax invoice using the shared customer receipt design."""
    rows=[]
    for item in items:
        rows.append([str(item.get("description") or "Item"),str(item.get("quantity") or 1),
                     "₹{:,.2f}".format(float(item.get("unit_price") or 0)),
                     "₹{:,.2f}".format(float(item.get("discount_amount") or 0)),
                     "₹{:,.2f}".format(float(item.get("tax_amount") or 0)),
                     "₹{:,.2f}".format(float(item.get("line_total") or 0))])
    totals=[("Subtotal","₹{:,.2f}".format(float(sale.get("subtotal") or 0)),False)]
    if float(sale.get("discount") or 0) > 0:
        totals.append(("Discount","− ₹{:,.2f}".format(float(sale["discount"])),False))
    if float(sale.get("tax_amount") or 0) > 0:
        totals.append((f"Tax ({float(sale.get('tax_rate') or 0):g}%)","₹{:,.2f}".format(float(sale["tax_amount"])),False))
    if float(sale.get("tip_amount") or 0) > 0:
        totals.append(("Tip / gratuity","₹{:,.2f}".format(float(sale["tip_amount"])),False))
    totals.append(("TOTAL PAID","₹{:,.2f}".format(float(sale.get("total") or 0)),True))
    return _branded_receipt_pdf(
        business=business,title="Tax invoice" if float(sale.get("tax_amount") or 0) > 0 else "Invoice",number=sale.get("invoice_number") or f"INV-{sale['id']:06d}",
        issued=str(sale.get("created_at") or "")[:16].replace("T"," "),
        customer=sale.get("customer") or "Walk-in customer",phone=sale.get("phone") or "",
        address=sale.get("spa_address") or "",gstin=sale.get("gstin") or "",
        logo_data_url=sale.get("logo_data_url") or "",
        details=[("Contact",sale.get("contact_phone") or "—"),("Email",sale.get("contact_email") or "—")],
        items=rows,totals=totals,
        payments=[(str(x.get("method","")).replace("_"," ").title(),x.get("reference") or "",x.get("amount") or 0) for x in tenders],
        note="Thank you for visiting. This invoice is generated electronically by StudioDesk."
    )


def plan_receipt_pdf(p: dict, business: str) -> bytes:
    """Branded receipt for a paid membership purchase or top-up."""
    topup = p.get("receipt_kind") == "topup"
    amount_label = "Top-up amount" if topup else "Purchased amount"
    unit = "hours" if p.get("plan_type") == "hours" else "₹ wallet"
    quantity = "{:,.2f} {}".format(float(p.get("purchased_amount") or p.get("amount") or 0),
                                   "hrs" if p.get("plan_type") == "hours" else "₹")
    details=[("Membership",p.get("name") or "Membership plan"),("Plan type",unit.title()),
             (amount_label,quantity)]
    if not topup:
        details.append(("Balance remaining","{:,.2f} {}".format(float(p.get("balance") or 0),
                                                                "hrs" if p.get("plan_type") == "hours" else "₹")))
    details += [("Valid until",str(p.get("expires_on") or "No expiry")[:10]),
                ("Payment method",str(p.get("payment_method") or "—").replace("_"," ").title())]
    if p.get("note"): details.append(("Note",p["note"]))
    paid=float(p.get("price_paid") or 0)
    return _branded_receipt_pdf(
        business=business,title="Membership top-up receipt" if topup else "Membership receipt",
        number=p.get("receipt_number") or ("TOP-{:06d}".format(int(p.get("id") or 0)) if topup else "MEM-{:06d}".format(int(p.get("id") or 0))),
        issued=str(p.get("paid_at") or p.get("created_at") or "")[:16].replace("T"," "),
        customer=p.get("customer") or "Customer",phone=p.get("phone") or "",
        address=p.get("spa_address") or "",gstin=p.get("gstin") or "",
        logo_data_url=p.get("logo_data_url") or "",
        details=[("Contact",p.get("contact_phone") or "—"),("Email",p.get("contact_email") or "—"),*details],
        totals=[("TOTAL AMOUNT RECEIVED","₹{:,.2f}".format(paid),True)],
        payments=[(str(p.get("payment_method") or "—").replace("_"," ").title(),"",paid)],
        note="This receipt confirms payment for the membership transaction shown above."
    )


def file_name(business: str, doc: str, *parts: str) -> str:
    """Standard export name: Spa-Name_Document_Period[_Filter...]_YYYYMMDD-HHMM (no extension)."""
    import re

    def slug(v: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "-", str(v)).strip("-") or "x"
    return "_".join([slug(business), slug(doc), *(slug(x) for x in parts if x), generated_at().strftime("%Y%m%d-%H%M")])


def period_label(month: str | None, date_from: str | None = None, date_to: str | None = None) -> str:
    if month:
        y, m = month.split("-")
        return f"{calendar.month_name[int(m)]} {y}"
    fmt = lambda d: dt.date.fromisoformat(str(d)).strftime("%d %b %Y")  # noqa: E731
    return f"{fmt(date_from)} to {fmt(date_to)}"


_FONTS = False


def fonts():
    """Inter (OFL, bundled in app/fonts): crisp at small sizes and it has the ₹ sign, unlike Helvetica."""
    global _FONTS
    if _FONTS:
        return
    import os

    from reportlab.lib.fonts import addMapping
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    d = os.path.join(os.path.dirname(__file__), "fonts")
    for name, f in (("Inter", "Regular"), ("Inter-Medium", "Medium"), ("Inter-SemiBold", "SemiBold"), ("Inter-Bold", "Bold")):
        pdfmetrics.registerFont(TTFont(name, os.path.join(d, f"Inter-{f}.ttf")))
    pdfmetrics.registerFontFamily("Inter", normal="Inter", bold="Inter-Bold", italic="Inter", boldItalic="Inter-Bold")
    addMapping("Inter", 0, 0, "Inter"); addMapping("Inter", 1, 0, "Inter-Bold")
    _FONTS = True


class _Pdf:
    """The house style for every PDF: a sage header band with the spa name, title, period and generated
    time; KPI tiles; striped tables; and a footer with page numbers."""
    ACC, GOLD, INK, MUT, LINE, SOFT = "#0e6e6a", "#b7791f", "#0f1c2e", "#5b6b7f", "#e3e8ee", "#f4f6f8"

    def __init__(self, business: str, title: str, period: str, subtitle: str = "", generated_by: str = ""):
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_RIGHT
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet

        fonts()
        self.c = colors
        self.business, self.title, self.period, self.subtitle, self.generated_by = business, title, period, subtitle, generated_by
        self.when = generated_at().strftime("%d %b %Y, %I:%M %p IST")
        base = ParagraphStyle("b", parent=getSampleStyleSheet()["Normal"], fontName="Inter")
        self.st = {
            "h": ParagraphStyle("h", parent=base, fontName="Inter-Bold", fontSize=11.5, textColor=colors.HexColor(self.ACC),
                                spaceBefore=14, spaceAfter=6),
            "p": ParagraphStyle("p", parent=base, fontSize=9, textColor=colors.HexColor(self.INK), leading=12),
            "m": ParagraphStyle("m", parent=base, fontSize=8, textColor=colors.HexColor(self.MUT), leading=10),
            "kl": ParagraphStyle("kl", parent=base, fontSize=7, textColor=colors.HexColor(self.MUT), leading=9),
            "kv": ParagraphStyle("kv", parent=base, fontName="Inter-Bold", fontSize=13, leading=16,
                                 textColor=colors.HexColor(self.INK)),
            "r": ParagraphStyle("r", parent=base, alignment=TA_RIGHT, fontSize=8),
        }
        self.flow: list = []

    def _page(self, canvas, doc):
        w, h = doc.pagesize
        c = self.c
        canvas.saveState()
        # clean white header: accent stripe, spa name, document title; period and time on the right
        canvas.setFillColor(c.HexColor(self.ACC))
        canvas.rect(0, h - 6, w, 6, stroke=0, fill=1)
        canvas.setFillColor(c.HexColor(self.INK))
        canvas.setFont("Inter-Bold", 17)
        canvas.drawString(36, h - 38, self.business)
        canvas.setFillColor(c.HexColor(self.ACC))
        canvas.setFont("Inter-SemiBold", 8.5)
        canvas.drawString(36, h - 54, (self.title + (f"  \u00b7  {self.subtitle}" if self.subtitle else "")).upper())
        canvas.setFillColor(c.HexColor(self.INK))
        canvas.setFont("Inter-SemiBold", 10.5)
        canvas.drawRightString(w - 36, h - 38, self.period)
        canvas.setFillColor(c.HexColor(self.MUT))
        canvas.setFont("Inter", 7.5)
        canvas.drawRightString(w - 36, h - 54, f"Generated {self.when}")
        canvas.setFont("Inter", 7)
        canvas.drawString(36, h - 82, f"Prepared by: {self.generated_by or 'Authorized user'}")
        canvas.setStrokeColor(c.HexColor(self.LINE))
        canvas.setLineWidth(.8)
        canvas.line(36, h - 68, w - 36, h - 68)
        canvas.line(36, 40, w - 36, 40)
        canvas.setFont("Inter", 7)
        canvas.drawString(36, 28, f"{self.business}  \u00b7  {self.title}  \u00b7  {self.period}")
        canvas.restoreState()

    def heading(self, text):
        from reportlab.platypus import Paragraph
        self.flow.append(Paragraph(text, self.st["h"]))

    def text(self, text, muted=False):
        from reportlab.platypus import Paragraph
        self.flow.append(Paragraph(text, self.st["m" if muted else "p"]))

    def kpis(self, items):
        """items: [(label, value)] shown as tiles, four to a row."""
        from reportlab.platypus import Paragraph, Spacer, Table, TableStyle
        c = self.c
        cells = [[Paragraph(label.upper(), self.st["kl"]), Paragraph(value.replace("\u20b9-", "\u2212\u20b9"), self.st["kv"])]
                 for label, value in items]
        for k in range(0, len(cells), 4):
            row = cells[k:k + 4]
            row += [""] * (4 - len(row))
            t = Table([row], colWidths=[128] * 4, rowHeights=[44])
            t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 8),
                                   *[("BACKGROUND", (i, 0), (i, 0), c.HexColor(self.SOFT)) for i in range(len(cells[k:k + 4]))],
                                   *[("LINEABOVE", (i, 0), (i, 0), 2, c.HexColor(self.ACC)) for i in range(len(cells[k:k + 4]))]]))
            self.flow += [t, Spacer(1, 6)]

    def table(self, rows, widths, numeric=1, total=False, bold_rows=()):
        from reportlab.platypus import Table, TableStyle
        c = self.c
        rows = [[x.upper() if isinstance(x, str) else x for x in rows[0]], *rows[1:]]
        t = Table(rows, colWidths=widths, repeatRows=1)
        style = [("BACKGROUND", (0, 0), (-1, 0), c.HexColor(self.SOFT)), ("TEXTCOLOR", (0, 0), (-1, 0), c.HexColor(self.MUT)),
                 ("FONTNAME", (0, 0), (-1, 0), "Inter-SemiBold"), ("FONTSIZE", (0, 0), (-1, 0), 7.2),
                 ("FONTNAME", (0, 1), (-1, -1), "Inter"), ("FONTSIZE", (0, 1), (-1, -1), 8.2),
                 ("TEXTCOLOR", (0, 1), (-1, -1), c.HexColor(self.INK)),
                 ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                 ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                 ("LINEBELOW", (0, 0), (-1, 0), 1, c.HexColor(self.ACC)),
                 ("LINEBELOW", (0, 1), (-1, -1), .3, c.HexColor(self.LINE)),
                 ("ALIGN", (-numeric, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
        for i in range(1, len(rows)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), c.HexColor("#fafbfc")))
        for i in bold_rows:
            style += [("SPAN", (0, i), (-1, i)), ("BACKGROUND", (0, i), (-1, i), c.HexColor("#eef6f5")),
                      ("TOPPADDING", (0, i), (-1, i), 8)]
        if total:
            style += [("FONTNAME", (0, -1), (-1, -1), "Inter-Bold"), ("BACKGROUND", (0, -1), (-1, -1), c.HexColor(self.SOFT)),
                      ("LINEABOVE", (0, -1), (-1, -1), 1, c.HexColor(self.ACC))]
        t.setStyle(TableStyle(style))
        self.flow.append(t)

    def build(self, pagesize=None) -> bytes:
        from reportlab.lib.pagesizes import A4
        from reportlab.platypus import SimpleDocTemplate
        buf = io.BytesIO()
        doc = SimpleDocTemplate(buf, pagesize=pagesize or A4, leftMargin=36, rightMargin=36, topMargin=98, bottomMargin=54,
                                title=f"{self.business} - {self.title} - {self.period}", author=self.business,
                                subject=self.title, creator="StudioDesk")
        doc.build(self.flow, onFirstPage=self._page, onLaterPages=self._page, canvasmaker=_numbered_canvas(self.MUT))
        return buf.getvalue()

    def spacer(self, h=10):
        from reportlab.platypus import Spacer
        self.flow.append(Spacer(1, h))

    def info(self, pairs, cols=2):
        """Label/value pairs laid out in columns on a soft panel (e.g. 'Billed to', 'Pay to')."""
        from reportlab.platypus import Paragraph, Table, TableStyle
        cells = [[Paragraph(k.upper(), self.st["kl"]), Paragraph(v or "-", self.st["p"])] for k, v in pairs]
        rows = []
        for i in range(0, len(cells), cols):
            r = cells[i:i + cols]
            rows.append(r + [""] * (cols - len(r)))
        width = 523 / cols
        t = Table(rows, colWidths=[width] * cols)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), self.c.HexColor(self.SOFT)), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 10), ("TOPPADDING", (0, 0), (-1, -1), 6),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
        self.flow.append(t)


def _numbered_canvas(muted: str):
    """A canvas that writes 'Page X of Y' at the bottom right once the page count is known."""
    from reportlab.lib import colors
    from reportlab.pdfgen.canvas import Canvas

    class Numbered(Canvas):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                w = self._pagesize[0]
                self.setFont("Inter", 7.5)
                self.setFillColor(colors.HexColor(muted))
                self.drawRightString(w - 36, 28, f"Page {self._pageNumber} of {total}")
                super().showPage()
            super().save()
    return Numbered


def amt(v) -> str:
    return f"{float(v):,.2f}"


def payslip_pdf(p: dict, business: str, generated_by: str = "") -> bytes:
    d = _Pdf(business, "Payslip", period_label(p["month"]), p["therapist"], generated_by=generated_by)
    d.kpis([("Net pay", f"₹{amt(p['net_pay'])}"), ("Fixed salary", f"₹{amt(p['fixed_salary'])}"),
            ("Incentive", f"₹{amt(p['incentive'] + p.get('extra_incentive', 0))}"),
            ("Services done", str(p["services_count"]))])
    d.heading("Earnings")
    rows = [["Description", "Amount (₹)"], ["Fixed salary", amt(p["fixed_salary"])],
            [f"Incentive: {p['incentive_percent']:g}% of ₹{amt(p['service_revenue'])} from {p['services_count']} services",
             amt(p["incentive"])],
            *[[f"Extra incentive, {b['on_date']}" + (f" - {b['note']}" if b.get("note") else ""), amt(b["amount"])]
              for b in p.get("bonuses", [])],
            *[[f"Deduction ({x['kind']}), {x['on_date']} - {x['reason']}", "- " + amt(x["amount"])]
              for x in p.get("deductions", [])],
            ["Net pay", amt(p["net_pay"])]]
    d.table(rows, [400, 123], total=True)
    d.heading("Completed services")
    body = [[str(r["start_at"]).replace("T", " ")[:16], r["customer"], r["service"], amt(r["price"])] for r in p["lines"]]
    d.table([["Date", "Customer", "Service", "Price (₹)"], *(body or [["-", "-", "-", "-"]])], [110, 160, 170, 83])
    t = p.get("therapist_profile") or {}
    acct = t.get("bank_account_number") or ""
    pay_to = [("Account holder", t.get("bank_account_name") or p["therapist"]), ("Bank", t.get("bank_name")),
              ("Account", ("XXXX " + acct[-4:]) if len(acct) > 4 else acct), ("IFSC", (t.get("bank_ifsc") or "").upper()),
              ("UPI", t.get("upi_id")), ("Phone", t.get("phone"))]
    if any(v for _, v in pay_to[1:5]):
        d.heading("Pay to")
        d.info(pay_to, cols=3)
    d.spacer(36)
    d.text("This is a computer-generated payslip and does not need a signature.", muted=True)
    return d.build()


def report_pdf(r: dict, business: str, generated_by: str = "") -> bytes:
    """The revenue report: KPIs, money collected and profit, by service, by therapist, every service, plan sales."""
    filters = [r[k] for k in ("therapist", "customer", "service") if r.get(k)]
    if r.get("method"):
        filters.append({"plan": "Paid from plan", "unpaid": "Unpaid"}.get(r["method"], METHODS.get(r["method"], r["method"])))
    d = _Pdf(business, "Revenue report", period_label(r.get("month"), r.get("from"), r.get("to")),
             " / ".join(filters) or "All therapists", generated_by=generated_by)
    tiles = [("Service revenue", f"₹{amt(r['revenue'])}"), ("Product Revenue", f"₹{amt(r.get('retail_sales', 0))}"),
             ("Services done", str(r["services_count"])),
             ("Service time", f"{r.get('minutes', 0) // 60} h" + (f" {r.get('minutes', 0) % 60} min" if r.get('minutes', 0) % 60 else ""))]
    if r.get("therapist_id") is None:
        tiles.append(("New customers", str(r["new_customers"])))
    if "plan_sales" in r:
        tiles += [("Plan sales", f"₹{amt(r['plan_sales'])}"), ("Paid from plans", f"₹{amt(r['paid_by_plan'])}"),
                  ("Money collected", f"₹{amt(r['collected'])}")]
    if r.get("expenses") is not None and "expense_lines" in r:
        tiles.append(("Expenses", f"₹{amt(r['expenses'])}"))
    if r.get("profit") is not None:
        tiles += [("Payroll", f"₹{amt(r['payroll'])}"), ("Net profit", f"₹{amt(r['profit'])}")]
    d.kpis(tiles)
    if r.get("by_method"):
        parts = [f"{METHODS.get(m['method'], m['method'])} ₹{amt(m['services'] + m['plans'])}" for m in r["by_method"]]
        total = sum(m["services"] + m["plans"] for m in r["by_method"])
        d.text("Received by source: " + "  &middot;  ".join(parts) + f"  &middot;  <b>Total ₹{amt(total)}</b>", muted=True)
    if "plan_sales" in r:
        d.text("Money collected = service revenue - services paid from prepaid plans + plan sales. "
               "Net profit = money collected - payroll - expenses.", muted=True)

    if r.get("by_method"):
        d.heading("By payment method")
        rows = [["Method", "Services (₹)", "Plans (₹)", "Expenses (₹)", "Net (₹)"]]
        rows += [[METHODS.get(m["method"], m["method"]), amt(m["services"]), amt(m["plans"]), amt(m["expenses"]), amt(m["net"])]
                 for m in r["by_method"]]
        d.table(rows, [143, 95, 95, 95, 95], numeric=4)

    d.heading("By service")
    rows = [["Service", "Done", "Minutes", "Revenue (₹)"]]
    rows += [[x["service"], x["count"], x.get("minutes", ""), amt(x["revenue"])] for x in r["by_service"]]
    rows.append(["Total", r["services_count"], r.get("minutes", ""), amt(r["revenue"])])
    d.table(rows, [283, 70, 80, 90], numeric=3, total=True)

    if "product_lines" in r:
        d.heading("Product sales")
        rows = [["Product", "Quantity", "Product Revenue (₹)", "Cost (₹)", "Gross margin (₹)"]]
        rows += [[x["product"], x["quantity"], amt(x["revenue"]), amt(x["cost"]), amt(x["gross_margin"])]
                 for x in r["product_lines"]] or [["-", "-", "-", "-", "-"]]
        rows.append(["Total", sum(float(x["quantity"]) for x in r["product_lines"]),
                     amt(r.get("retail_sales", 0)), amt(r.get("retail_cost", 0)),
                     amt(r.get("retail_gross_margin", 0))])
        d.table(rows, [185, 65, 100, 85, 100], numeric=4, total=True)

    d.heading("By therapist")
    rows, bold = [["Therapist / service", "Done", "Minutes", "Amount (₹)"]], []
    for t in r["by_therapist"]:
        bold.append(len(rows))
        rows.append([t["therapist"], t["count"], t.get("minutes", ""), amt(t["revenue"])])
        rows += [["    " + x["service"], x["count"], x.get("minutes", ""), amt(x["revenue"])] for x in t["services"]]
    if len(rows) == 1:
        rows.append(["-", "-", "-", "-"])
    d.table(rows, [283, 70, 80, 90], numeric=3, bold_rows=bold)

    d.heading(f"Services done ({len(r['lines'])})")
    rows = [["Date", "Customer", "Service", "Therapist", "Min", "Paid via", "Price (₹)"]]
    rows += [[str(x["start_at"]).replace("T", " ")[:16], x["customer"], x["service"], x["therapist"],
              x.get("duration_min", ""), {"plan": "Plan", "unpaid": "Unpaid"}.get(x.get("paid_via"), ", ".join(METHODS.get(m, m) for m in (x.get("paid_via") or "").split(",") if m)), amt(x["price"])] for x in r["lines"]] or [["-"] * 7]
    rows.append(["Total", "", "", "", r.get("minutes", ""), "", amt(r["revenue"])])
    d.table(rows, [80, 100, 100, 80, 30, 58, 75], numeric=2, total=True)

    if r.get("expense_lines"):
        d.heading("Expenses")
        rows = [["Date", "Category", "Item", "Type", "Paid via", "Amount (₹)"]]
        rows += [[str(x["on_date"]), x["category"], x.get("name") or "", x["kind"].title(),
                  METHODS.get(x.get("payment_method"), "-"), amt(x["amount"])] for x in r["expense_lines"]]
        rows.append(["Total", "", "", "", "", amt(r["expenses"])])
        d.table(rows, [75, 90, 170, 55, 60, 73], total=True)

    if r.get("plan_lines"):
        d.heading("Prepaid plan sales")
        rows = [["Date", "Customer", "Plan", "Kind", "Amount", "Via", "Paid (₹)"]]
        rows += [[str(x["at"])[:16], x["customer"], x["plan"], "Top-up" if x["kind"] == "topup" else "New",
                  f"{float(x['amount']):g} {'hrs' if x['plan_type'] == 'hours' else 'Rs'}",
                  METHODS.get(x.get("payment_method"), x.get("payment_method") or "-"), amt(x["price_paid"])]
                 for x in r["plan_lines"]]
        rows.append(["Total", "", "", "", "", "", amt(r["plan_sales"])])
        d.table(rows, [80, 105, 110, 45, 50, 58, 75], numeric=2, total=True)
    return d.build()


METHODS = {"cash": "Cash", "upi": "UPI", "card": "Card", "bank_transfer": "Bank transfer", "other": "Other"}


def _dur(m) -> str:
    """90 -> '1 h 30 min · ' (empty when unknown)."""
    if not m:
        return ""
    h, r = divmod(int(m), 60)
    return " ".join(x for x in (f"{h} h" if h else "", f"{r} min" if r else "") if x) + " &middot; "


def receipt_pdf(p: dict, refunds: list, business: str) -> bytes:
    """Minimal editorial-style spa receipt inspired by a clean digital invoice layout."""
    import base64
    import re
    from xml.sax.saxutils import escape as e

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A5
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    fonts()
    INK = colors.HexColor("#171717")
    MUT = colors.HexColor("#777777")
    LINE = colors.HexColor("#dedede")
    BLACK = colors.HexColor("#080808")
    PALE = colors.HexColor("#f1f1f1")
    number = f"SP-{p['id']:06d}"
    received = dt.datetime.fromisoformat(str(p["received_at"]).replace(" ", "T")[:19])
    appt = dt.datetime.fromisoformat(str(p["start_at"]).replace(" ", "T")[:19])
    gross = float(p["amount"])
    service_base = float(p.get("service_price") or gross)
    invoice_total = service_base + float(p.get("tax_amount") or 0)
    tax_paid = (gross * float(p.get("tax_amount") or 0) / invoice_total) if invoice_total else 0.0
    base_paid = gross - tax_paid
    refunded = sum(float(r["amount"]) for r in refunds)
    net = gross - refunded
    visit_discount = float(p.get("discount") or 0)  # given at booking; the visit's price is already net of it
    discount_note = ""
    if visit_discount:
        pct = f" ({float(p['discount_value']):g}%)" if p.get("discount_type") == "percent" and p.get("discount_value") else ""
        discount_note = (f"<br/><font color='#777777' size='6.5'>List price ₹{service_base + visit_discount:,.2f} − "
                         f"discount ₹{visit_discount:,.2f}{pct}</font>")
    W = 354

    def style(name, **kw):
        return ParagraphStyle(name, **{"fontName": "Inter", "fontSize": 8, "leading": 10,
                                       "textColor": INK, **kw})

    title = style("receipt_title", fontName="Inter-Bold", fontSize=18, leading=22, alignment=TA_RIGHT)
    small = style("small", fontSize=6.5, leading=8, textColor=MUT)
    body = style("body", fontSize=7.5, leading=10)
    right = style("right", alignment=TA_RIGHT, fontSize=7.5, leading=10)
    label = style("label", fontName="Inter-Bold", fontSize=6.5, leading=8)
    tiny_right = style("tiny_right", fontSize=6.5, leading=8, alignment=TA_RIGHT, textColor=MUT)

    def money(value):
        return f"{value:,.2f}"

    # Keep the logo on the left and spa identity immediately to its right.
    logo_cell = []
    data_url = p.get("logo_data_url")
    if data_url:
        match = re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})", data_url)
        if match:
            try:
                raw = base64.b64decode(match.group(1), validate=True)
                from io import BytesIO

                from reportlab.lib.utils import ImageReader
                reader = ImageReader(BytesIO(raw))
                iw, ih = reader.getSize()
                scale = min(64 / max(iw, 1), 48 / max(ih, 1))
                logo_cell.append(Image(BytesIO(raw), width=iw * scale, height=ih * scale))
            except Exception:
                pass
    spa_details = []
    spa_details.append(Paragraph(e(business), style("brand", fontName="Inter-Bold", fontSize=9, leading=11)))
    if p.get("spa_address"):
        spa_details.append(Paragraph(e(p["spa_address"]).replace("\\n", "<br/>"), small))
    if not logo_cell:
        # No uploaded logo: keep the spa identity readable without an empty logo column.
        logo_cell = [Paragraph("", small)]
    spa_details[0] = Paragraph(e(business), style("brand", fontName="Inter-Bold", fontSize=13, leading=16))

    right_block = [Paragraph("RECEIPT", title), Paragraph(f"{number}<br/>{received:%d %b %Y}", tiny_right)]
    if logo_cell and not isinstance(logo_cell[0], Paragraph):
        head = Table([[logo_cell, spa_details, right_block]], colWidths=[W * .22, W * .38, W * .40])
    else:
        head = Table([[spa_details, right_block]], colWidths=[W * .6, W * .4])
    head.setStyle(TableStyle([("VALIGN", (0,0), (-1,-1), "TOP"), ("LEFTPADDING",(0,0),(-1,-1),0),
                              ("RIGHTPADDING",(0,0),(-1,-1),0), ("BOTTOMPADDING",(0,0),(-1,-1),5)]))
    story = [head, Spacer(1, 15)]

    # Customer and issue details, in the simple two-column block from the reference.
    customer = Paragraph(f"<b>{e(p.get('customer') or '')}</b><br/>{e(p.get('phone') or '')}", body)
    meta = Table([[Paragraph("BILL TO", small), Paragraph("ISSUE DATE", tiny_right)],
                  [customer, Paragraph(f"{received:%d %b %Y}", right)],
                  [Paragraph("APPOINTMENT", small), Paragraph("PAYMENT METHOD", tiny_right)],
                  [Paragraph(f"{appt:%d %b %Y}, {appt:%I:%M %p}".replace(" 0", " ").replace("AM", "am").replace("PM", "pm") + "<br/>" + f"{_dur(p.get('duration_min'))}{e(p.get('therapist') or '')}", body),
                   Paragraph(e(METHODS.get(p.get("method"), p.get("method", ""))), right)]],
                 colWidths=[W * .58, W * .42])
    meta.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),0),
                              ("RIGHTPADDING",(0,0),(-1,-1),0),("TOPPADDING",(0,0),(-1,-1),2),
                              ("BOTTOMPADDING",(0,0),(-1,-1),2)]))
    story += [meta, Spacer(1, 16)]

    rows = [[Paragraph("#", style("th", fontName="Inter-Bold", fontSize=6.5, textColor=colors.white)),
             Paragraph("ITEM &amp; DESCRIPTION", style("th2", fontName="Inter-Bold", fontSize=6.5, textColor=colors.white)),
             Paragraph("QTY", style("th3", fontName="Inter-Bold", fontSize=6.5, alignment=TA_RIGHT, textColor=colors.white)),
             Paragraph("RATE", style("th4", fontName="Inter-Bold", fontSize=6.5, alignment=TA_RIGHT, textColor=colors.white)),
             Paragraph("TAX", style("th5", fontName="Inter-Bold", fontSize=6.5, alignment=TA_RIGHT, textColor=colors.white)),
             Paragraph("AMOUNT", style("th6", fontName="Inter-Bold", fontSize=6.5, alignment=TA_RIGHT, textColor=colors.white))],
            [Paragraph("1", body), Paragraph(f"<b>{e(p.get('service') or 'Service')}</b><br/><font color='#777777' size='6.5'>Payment received · {appt:%d %b %Y}</font>{discount_note}", body),
             Paragraph("1", right), Paragraph(money(base_paid), right), Paragraph(money(tax_paid) if p.get("tax_applied") else "—", right), Paragraph(money(gross), right)]]
    for idx, refund in enumerate(refunds, 2):
        desc = "Refund" + (f" · {e(refund.get('reason') or '')}" if refund.get("reason") else "")
        rows.append([Paragraph(str(idx), body), Paragraph(desc, body), Paragraph("1", right), Paragraph("—", right), Paragraph("—", right),
                     Paragraph("− " + money(float(refund["amount"])), right)])
    widths = [20, 157, 35, 47, 35, 60]
    if not (p.get("tax_applied") and tax_paid):  # no tax on this visit: leave the TAX column out
        rows = [r[:4] + r[5:] for r in rows]
        widths = [20, 192, 35, 47, 60]
    table = Table(rows, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND",(0,0),(-1,0),BLACK),("TEXTCOLOR",(0,0),(-1,0),colors.white),
        ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("LEFTPADDING",(0,0),(-1,-1),5),
        ("RIGHTPADDING",(0,0),(-1,-1),5),("TOPPADDING",(0,0),(-1,-1),7),
        ("BOTTOMPADDING",(0,0),(-1,-1),7),("LINEBELOW",(0,1),(-1,-1),.45,LINE),
        ("ALIGN",(2,0),(-1,-1),"RIGHT")
    ]))
    story += [table, Spacer(1, 8)]

    totals = []
    if visit_discount:
        totals += [["Service list price", money(service_base + visit_discount)],
                   [f"Discount{pct}", "− " + money(visit_discount)]]
    totals.append(["Paid towards service" if visit_discount else "Subtotal", money(base_paid)])
    if p.get("tax_applied") and tax_paid:
        totals.append([f"Tax ({float(p.get('tax_rate') or 0):g}%)", money(tax_paid)])
    if refunded:
        totals.append(["Refunds", "− " + money(refunded)])
    totals.append(["TOTAL PAID", money(net)])
    summary = Table([[Paragraph(k, style("sum_"+str(i), fontName="Inter-Bold" if i == len(totals)-1 else "Inter",
                                        fontSize=8 if i == len(totals)-1 else 7.2,
                                        alignment=TA_RIGHT)),
                      Paragraph(v, style("sumv_"+str(i), fontName="Inter-Bold" if i == len(totals)-1 else "Inter",
                                        fontSize=8 if i == len(totals)-1 else 7.2,
                                        alignment=TA_RIGHT))]
                     for i,(k,v) in enumerate(totals)],
                    colWidths=[W-145,145])
    summary.setStyle(TableStyle([("ALIGN",(0,0),(-1,-1),"RIGHT"),("LEFTPADDING",(0,0),(-1,-1),5),
                                 ("RIGHTPADDING",(0,0),(-1,-1),5),("TOPPADDING",(0,0),(-1,-1),5),
                                 ("BOTTOMPADDING",(0,0),(-1,-1),5),
                                 ("BACKGROUND",(0,-1),(-1,-1),PALE),
                                 ("LINEABOVE",(0,-1),(-1,-1),.5,LINE)]))
    story += [summary, Spacer(1, 25)]
    note = Table([[Paragraph("<b>Notes</b><br/>Thank you for choosing us. We hope to see you again.", body)],
                  [Paragraph("<b>Terms &amp; Conditions</b><br/>This is a computer-generated receipt for the payment shown above. Please retain it for your records.", small)]],
                 colWidths=[W])
    note.setStyle(TableStyle([("LEFTPADDING",(0,0),(-1,-1),0),("RIGHTPADDING",(0,0),(-1,-1),0),
                              ("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),7)]))
    story += [note, Spacer(1, 8), Paragraph(f"{e(business)} · Thank you", style("footer", fontSize=6.5, textColor=MUT))]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A5, leftMargin=32, rightMargin=32, topMargin=30, bottomMargin=28,
                            title=f"{business} - Receipt {number}", author=business, creator="StudioDesk")
    doc.build(story)
    return buf.getvalue()


def settlement_pdf(r: dict, lines: list, business: str, generated_by: str = "") -> bytes:
    """The day's cash-up: totals by payment method, refunds, net, and every payment."""
    day = dt.date.fromisoformat(str(r["date"])[:10])
    d = _Pdf(business, "Daily settlement", day.strftime("%d %b %Y"), generated_by=generated_by)
    d.kpis([("Collected", f"₹{amt(r['gross'])}"), ("Refunds", f"₹{amt(r['refunds'])}"), ("Net", f"₹{amt(r['net'])}"),
            ("Payments", str(sum(m["count"] for m in r["methods"])))])
    d.heading("By payment method")
    rows = [["Method", "Payments", "Collected (₹)", "Refunds (₹)", "Net (₹)"]]
    rows += [[METHODS.get(m["method"], m["method"]), m["count"], amt(m["gross"]), amt(m["refunds"]), amt(m["gross"] - m["refunds"])]
             for m in r["methods"]] or [["-", "-", "-", "-", "-"]]
    rows.append(["Total", sum(m["count"] for m in r["methods"]), amt(r["gross"]), amt(r["refunds"]), amt(r["net"])])
    d.table(rows, [143, 80, 100, 100, 100], numeric=4, total=True)
    d.heading("Payments")
    pr = [["Time", "Receipt", "Customer", "Service", "Method", "Amount (₹)"]]
    pr += [[str(x["received_at"]).replace("T", " ")[11:16], f"SP-{x['id']:06d}", x["customer"], x["service"],
            METHODS.get(x["method"], x["method"]), amt(x["amount"])] for x in lines] or [["-"] * 6]
    d.table(pr, [45, 70, 130, 130, 68, 80])
    d.spacer(30)
    d.text("Counted by: ____________________        Checked by: ____________________", muted=True)
    return d.build()


def report_xlsx(r: dict, business: str, generated_by: str = "") -> bytes:
    """The revenue report as an Excel workbook: Summary, Services done, By therapist, Plan sales."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head = Font(bold=True, color="FFFFFF")
    fill = PatternFill("solid", fgColor="0E6E6A")
    period_text = period_label(r.get("month"), r.get("from"), r.get("to"))
    generated_text = f"Generated: {generated_at():%d %b %Y, %I:%M:%S %p} IST  |  Prepared by: {generated_by or 'Authorized user'}"
    money = "#,##0.00"

    def sheet(ws, title, header, rows, money_cols=(), total=None):
        ws.title = title
        ws.sheet_view.showGridLines = False
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(header))
        ws.cell(1, 1, business).font = Font(name="Aptos Display", size=18, bold=True, color="FFFFFF")
        ws.cell(1, 1).fill = PatternFill("solid", fgColor="123047")
        ws.row_dimensions[1].height = 32
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(header))
        ws.cell(2, 1, title).font = Font(name="Aptos", size=13, bold=True, color="0E6E6A")
        ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=len(header))
        ws.cell(3, 1, f"Period: {period_text}").font = Font(size=10, color="344054")
        ws.merge_cells(start_row=4, start_column=1, end_row=4, end_column=len(header))
        ws.cell(4, 1, generated_text).font = Font(size=9, italic=True, color="667085")
        ws.append([])
        ws.append(header)
        for c in ws[6]:
            c.font, c.fill, c.alignment = head, fill, Alignment(vertical="center", wrap_text=True)
        for row in rows:
            ws.append(row)
        if total:
            ws.append(total)
            for c in ws[ws.max_row]:
                c.font = Font(bold=True)
        for col in money_cols:
            for (cell,) in ws.iter_rows(min_row=7, min_col=col, max_col=col):
                cell.number_format = money
        for i, _ in enumerate(header, 1):
            width = max(len(str(c.value or "")) for (c,) in ws.iter_rows(min_col=i, max_col=i))
            ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 40)
        ws.freeze_panes = "A7"
        ws.auto_filter.ref = f"A6:{get_column_letter(len(header))}{ws.max_row}"
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0; ws.page_setup.orientation = "landscape"
        ws.print_title_rows = "1:6"
        ws.oddFooter.right.text = "Page &P of &N"

    ws = wb.active
    period = period_label(r.get("month"), r.get("from"), r.get("to"))
    rows = [["Spa", business], ["Report", "Revenue report"], ["Period", period],
            ["Generated", generated_at().strftime("%d %b %Y, %I:%M %p IST")]]
    for key, label in (("therapist", "Therapist"), ("customer", "Customer"), ("service", "Service")):
        if r.get(key):
            rows.append([label, r[key]])
    rows += [["Revenue (completed services)", float(r["revenue"])], ["Services done", r["services_count"]],
             ["Service minutes", r.get("minutes", 0)], ["New customers", r["new_customers"]]]
    if "plan_sales" in r:
        rows += [["Product Revenue", r.get("retail_sales", 0)], ["Product cost", r.get("retail_cost", 0)],
                 ["Product gross margin", r.get("retail_gross_margin", 0)],
                 ["Plan sales", r["plan_sales"]], ["Services paid from plans", r["paid_by_plan"]],
                 ["Money collected", r["collected"]]]
    if "expense_lines" in r:
        rows.append(["Expenses", r["expenses"]])
    if r.get("profit") is not None:
        rows += [["Payroll", r["payroll"]], ["Net profit (after payroll and expenses)", r["profit"]]]
    sheet(ws, "Summary", ["Item", "Value"], rows)
    for (c,) in ws.iter_rows(min_row=2, min_col=2, max_col=2):
        if isinstance(c.value, float):
            c.number_format = money

    lines = [[str(x["start_at"])[:10], str(x["start_at"]).replace(" ", "T")[11:16], x["customer"], x["service"],
              x["therapist"], x.get("duration_min"), {"plan": "Plan", "unpaid": "Unpaid"}.get(x.get("paid_via"), ", ".join(METHODS.get(m, m) for m in (x.get("paid_via") or "").split(",") if m)), float(x["price"])] for x in r["lines"]]
    sheet(wb.create_sheet(), "Services done", ["Date", "Time", "Customer", "Service", "Therapist", "Minutes", "Paid via", "Price"],
          lines, money_cols=(8,), total=["Total", "", "", "", "", r.get("minutes", 0), "", float(r["revenue"])])

    th = []
    for t in r["by_therapist"]:
        th.append([t["therapist"], "", t["count"], t.get("minutes", 0), float(t["revenue"])])
        th += [["", x["service"], x["count"], x.get("minutes", 0), float(x["revenue"])] for x in t["services"]]
    sheet(wb.create_sheet(), "By therapist", ["Therapist", "Service", "Done", "Minutes", "Amount"], th, money_cols=(5,))

    if "product_lines" in r:
        products = [[x["product"], float(x["quantity"]), float(x["revenue"]), float(x["cost"]), float(x["gross_margin"])]
                    for x in r["product_lines"]]
        sheet(wb.create_sheet(), "Product sales",
              ["Product", "Quantity sold", "Product Revenue", "Cost", "Gross margin"], products,
              money_cols=(3, 4, 5),
              total=["Total", sum(float(x["quantity"]) for x in r["product_lines"]),
                     float(r.get("retail_sales", 0)), float(r.get("retail_cost", 0)),
                     float(r.get("retail_gross_margin", 0))])

    if r.get("plan_lines") is not None:
        pl = [[str(x["at"])[:16], x["customer"], x["plan"], "Top-up" if x["kind"] == "topup" else "New",
               float(x["amount"]), "hours" if x["plan_type"] == "hours" else "rupees",
               METHODS.get(x.get("payment_method"), "-"), float(x["price_paid"])] for x in r["plan_lines"]]
        sheet(wb.create_sheet(), "Plan sales", ["Date", "Customer", "Plan", "Kind", "Amount", "Unit", "Paid via", "Paid"], pl,
              money_cols=(8,), total=["Total", "", "", "", "", "", "", float(r["plan_sales"])])

    if r.get("expense_lines"):
        ex = [[str(x["on_date"]), x["category"], x.get("name") or "", x["kind"].title(),
               METHODS.get(x.get("payment_method"), "-"), float(x["amount"])] for x in r["expense_lines"]]
        sheet(wb.create_sheet(), "Expenses", ["Date", "Category", "Item", "Type", "Paid via", "Amount"], ex, money_cols=(6,),
              total=["Total", "", "", "", "", float(r["expenses"])])
    if r.get("by_method"):
        bm = [[METHODS.get(m["method"], m["method"]), m["services"], m["plans"], m["expenses"], m["net"]] for m in r["by_method"]]
        sheet(wb.create_sheet(), "By payment method", ["Method", "Services", "Plans", "Expenses", "Net"], bm,
              money_cols=(2, 3, 4, 5))

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def nice(v) -> str:
    """Cell text for reports: 1,234.50 · 27 Nov 2026 · 27 Nov 2026, 3:41 pm · '-' for empty."""
    import re as _re
    if v is None or v == "":
        return "-"
    if isinstance(v, float) or isinstance(v, Decimal):
        return f"{float(v):,.2f}"
    if isinstance(v, (dt.datetime, dt.date)):
        v = v.isoformat()
    t = str(v)
    m = _re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?", t)
    if m and len(t) <= 32:
        y, mo, d, h, mi = m.groups()
        day = f"{int(d)} {dt.date(2000, int(mo), 1):%b} {y}"
        return day if h is None else f"{day}, {int(h) % 12 or 12}:{mi} {'am' if int(h) < 12 else 'pm'}"
    return t.replace("&", "&amp;").replace("<", "&lt;")


def report_workbook(business: str, title: str, period: str, columns: list, rows: list, generated_by: str = "", total=None) -> bytes:
    """Shared branded, print-ready Excel template for tabular reports."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[^A-Za-z0-9 ]", "", title)[:31] or "Report"
    ws.sheet_view.showGridLines = False
    count = max(1, len(columns))
    for row, value, style in [
        (1, business, Font(name="Aptos Display", size=19, bold=True, color="FFFFFF")),
        (2, title, Font(name="Aptos", size=14, bold=True, color="0E6E6A")),
        (3, f"Period: {period or 'All available data'}", Font(name="Aptos", size=10, color="344054")),
        (4, f"Generated: {generated_at():%d %b %Y, %I:%M:%S %p} IST  |  Prepared by: {generated_by or 'Authorized user'}", Font(name="Aptos", size=9, italic=True, color="667085"))
    ]:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=count)
        cell = ws.cell(row, 1, value); cell.font = style
        if row == 1:
            cell.fill = PatternFill("solid", fgColor="123047"); ws.row_dimensions[1].height = 34
    header = 6
    for idx, value in enumerate(columns, 1):
        c = ws.cell(header, idx, str(value)); c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0E6E6A"); c.alignment = Alignment(wrap_text=True)
    for values in rows:
        ws.append([v if isinstance(v, (int, float, Decimal, dt.date, dt.datetime)) or v is None else str(v) for v in values])
    if total:
        ws.append(total)
        for c in ws[ws.max_row]:
            c.font = Font(bold=True, color="123047"); c.fill = PatternFill("solid", fgColor="E8F2F1")
    for ri in range(header + 1, ws.max_row + 1):
        for c in ws[ri]:
            c.alignment = Alignment(vertical="top", wrap_text=True)
            c.border = Border(bottom=Side(style="hair", color="E4E7EC"))
            if isinstance(c.value, (int, float, Decimal)) and not isinstance(c.value, bool):
                c.number_format = '#,##0.00;[Red](#,##0.00);-'
            if ri % 2:
                c.fill = PatternFill("solid", fgColor="F7F9FB")
    for idx, col in enumerate(columns, 1):
        vals = [str(col)] + [str(ws.cell(r, idx).value or "") for r in range(header + 1, min(ws.max_row, header + 100) + 1)]
        ws.column_dimensions[get_column_letter(idx)].width = min(38, max(13, max(map(len, vals), default=12) + 3))
    ws.freeze_panes = "A7"; ws.auto_filter.ref = f"A{header}:{get_column_letter(count)}{ws.max_row}"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0; ws.page_setup.orientation = "landscape"
    ws.print_title_rows = "1:6"; ws.oddFooter.right.text = "Page &P of &N"
    wb.properties.title = title; wb.properties.subject = period; wb.properties.creator = generated_by or business
    out = io.BytesIO(); wb.save(out); return out.getvalue()


def table_pdf(business: str, title: str, period: str, columns: list, rows: list, total=None, kpis=None, generated_by: str = "") -> bytes:
    """Any report table as a branded PDF (landscape when it is wide). Numbers align right; a row whose
    other cells are all empty is drawn as a section heading."""
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph
    wide = len(columns) > 6
    d = _Pdf(business, title, period, generated_by=generated_by)
    if kpis:
        d.kpis(kpis)
        d.spacer(6)
    width = 770 if wide else 523
    num = ParagraphStyle("num", parent=d.st["p"], alignment=TA_RIGHT)
    sec = ParagraphStyle("sec", parent=d.st["p"], fontName="Inter-Bold", textColor=d.c.HexColor(d.ACC))
    is_num = lambda v: isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)  # noqa: E731
    body, sections = [columns], []
    for r in rows:
        if len(r) > 1 and all(x in (None, "") for x in r[1:]):
            sections.append(len(body))
            body.append([Paragraph(nice(r[0]), sec)] + [""] * (len(r) - 1))
        else:
            body.append([Paragraph(nice(v), num if is_num(v) else d.st["p"]) for v in r])
    if total:
        body.append([Paragraph(f"<b>{nice(v)}</b>", num if is_num(v) else d.st["p"]) for v in total])
    if len(body) == 1:
        body.append(["-"] * len(columns))
    n = len(columns)
    widths = [width * .45] + [width * .55 / (n - 1)] * (n - 1) if n == 2 else [width / n] * n
    d.table(body, widths, numeric=1, total=bool(total), bold_rows=sections)
    return d.build(landscape(A4) if wide else None)
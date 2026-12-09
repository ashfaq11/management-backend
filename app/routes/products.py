"""products routes."""
import datetime as dt
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg import errors as pgerr

from ..schemas import ProductIn, ProductStockIn


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db
    admin = ctx.admin
    member = ctx.member

    @router.get("/api/products")
    def products(include_inactive: bool = False, u=Depends(member)):
        show_all = include_inactive and u["role"] in ("admin", "superadmin")
        return db.all("""SELECT id, name, sku, category, price, cost_price, stock_qty, low_stock_qty, is_active,
                                stock_qty <= low_stock_qty AS low_stock
                         FROM products WHERE management_id=%s AND (%s OR is_active)
                         ORDER BY NOT is_active, lower(name), id""", (u["management"], show_all))

    @router.post("/api/products", status_code=201)
    def add_product(b: ProductIn, u=Depends(admin)):
        sku = (b.sku or "").strip() or None
        name = b.name.strip()
        if not name:
            raise HTTPException(422, "Product name is required")
        try:
            with db.tx() as t:
                pid = t.insert("""INSERT INTO products(management_id,name,sku,category,price,cost_price,stock_qty,low_stock_qty,is_active)
                                  VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                               (u["management"], name, sku, (b.category or "").strip() or None, b.price, b.cost_price,
                                b.stock_qty, b.low_stock_qty, b.is_active))
                if b.stock_qty > 0:
                    t.insert("""INSERT INTO product_stock_movements(management_id,product_id,movement_type,quantity_delta,note,created_by)
                                VALUES(%s,%s,'opening',%s,'Opening stock',%s)""", (u["management"], pid, b.stock_qty, u["id"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A product with this SKU already exists")
        return {"id": pid}

    @router.put("/api/products/{pid}")
    def edit_product(pid: int, b: ProductIn, u=Depends(admin)):
        sku = (b.sku or "").strip() or None
        name = b.name.strip()
        if not name:
            raise HTTPException(422, "Product name is required")
        try:
            with db.tx() as t:
                p = t.one("SELECT * FROM products WHERE id=%s AND management_id=%s FOR UPDATE", (pid, u["management"]))
                if not p:
                    raise HTTPException(404, "Product not found")
                delta = b.stock_qty - Decimal(str(p["stock_qty"]))
                t.run("""UPDATE products SET name=%s,sku=%s,category=%s,price=%s,cost_price=%s,stock_qty=%s,
                                  low_stock_qty=%s,is_active=%s,updated_at=now()
                         WHERE id=%s AND management_id=%s""",
                      (name, sku, (b.category or "").strip() or None, b.price, b.cost_price, b.stock_qty,
                       b.low_stock_qty, b.is_active, pid, u["management"]))
                if delta:
                    t.insert("""INSERT INTO product_stock_movements(management_id,product_id,movement_type,quantity_delta,note,created_by)
                                VALUES(%s,%s,'adjustment',%s,'Stock changed while editing product',%s)""",
                             (u["management"], pid, delta, u["id"]))
        except pgerr.UniqueViolation:
            raise HTTPException(409, "A product with this SKU already exists")
        return {"id": pid}

    @router.post("/api/products/{pid}/stock")
    def adjust_product_stock(pid: int, b: ProductStockIn, u=Depends(admin)):
        if not b.quantity_delta:
            raise HTTPException(422, "Enter a non-zero stock adjustment")
        with db.tx() as t:
            p = t.one("SELECT stock_qty FROM products WHERE id=%s AND management_id=%s FOR UPDATE", (pid, u["management"]))
            if not p:
                raise HTTPException(404, "Product not found")
            next_qty = Decimal(str(p["stock_qty"])) + b.quantity_delta
            if next_qty < 0:
                raise HTTPException(409, "Stock cannot become negative")
            t.run("UPDATE products SET stock_qty=%s,updated_at=now() WHERE id=%s AND management_id=%s",
                  (next_qty, pid, u["management"]))
            t.insert("""INSERT INTO product_stock_movements(management_id,product_id,movement_type,quantity_delta,note,created_by)
                        VALUES(%s,%s,'adjustment',%s,%s,%s)""",
                     (u["management"], pid, b.quantity_delta, b.reason.strip(), u["id"]))
        return {"id": pid, "stock_qty": next_qty}

    @router.get("/api/products/{pid}/stock-movements")
    def product_stock_movements(pid: int, date_from: dt.date | None = Query(None, alias="from"),
                                date_to: dt.date | None = Query(None, alias="to"),
                                limit: int = Query(100, ge=1, le=500),
                                offset: int = Query(0, ge=0, le=100000), u=Depends(admin)):
        """Auditable product ledger. Running balances include earlier movements even when a date filter is applied."""
        if date_from and date_to and date_from > date_to:
            raise HTTPException(422, "From date must be on or before to date")
        if not db.one("SELECT 1 FROM products WHERE id=%s AND management_id=%s", (pid, u["management"])):
            raise HTTPException(404, "Product not found")
        return db.all("""WITH ledger AS (
                           SELECT m.id,m.movement_type,m.quantity_delta,m.reference,m.note,m.created_at,
                                  COALESCE(actor.username,'System') AS created_by,
                                  SUM(m.quantity_delta) OVER (ORDER BY m.created_at,m.id
                                      ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS balance_after
                           FROM product_stock_movements m
                           LEFT JOIN users actor ON actor.id=m.created_by
                           WHERE m.management_id=%s AND m.product_id=%s
                         )
                         SELECT *,COUNT(*) OVER() AS total_count FROM ledger
                         WHERE (%s IS NULL OR created_at::date >= %s)
                           AND (%s IS NULL OR created_at::date <= %s)
                         ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s""",
                      (u["management"], pid, date_from, date_from, date_to, date_to, limit, offset))

    return router

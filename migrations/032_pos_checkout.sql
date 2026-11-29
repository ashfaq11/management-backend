-- POS catalogue, invoices and a unified payment source for appointment and walk-in checkout.
CREATE TABLE products (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  spa_id BIGINT NOT NULL REFERENCES spas(id),
  name TEXT NOT NULL CHECK (length(btrim(name)) > 0),
  sku TEXT,
  category TEXT,
  price NUMERIC(12,2) NOT NULL CHECK (price >= 0),
  cost_price NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (cost_price >= 0),
  stock_qty NUMERIC(12,3) NOT NULL DEFAULT 0 CHECK (stock_qty >= 0),
  low_stock_qty NUMERIC(12,3) NOT NULL DEFAULT 0 CHECK (low_stock_qty >= 0),
  is_active BOOLEAN NOT NULL DEFAULT true,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX products_spa_sku_key ON products(spa_id, lower(sku))
  WHERE sku IS NOT NULL AND length(btrim(sku)) > 0;
CREATE INDEX products_spa_active_idx ON products(spa_id, is_active, lower(name));

CREATE TABLE pos_sales (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  spa_id BIGINT NOT NULL REFERENCES spas(id),
  invoice_number TEXT,
  customer_id BIGINT REFERENCES customers(id),
  appointment_id BIGINT REFERENCES appointments(id),
  subtotal NUMERIC(12,2) NOT NULL CHECK (subtotal >= 0),
  discount NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (discount >= 0 AND discount <= subtotal),
  tax_rate NUMERIC(5,2) NOT NULL DEFAULT 0 CHECK (tax_rate BETWEEN 0 AND 28),
  tax_amount NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
  tip_amount NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (tip_amount >= 0),
  total NUMERIC(12,2) NOT NULL CHECK (total >= 0),
  notes TEXT,
  created_by BIGINT REFERENCES users(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX pos_sales_invoice_key ON pos_sales(spa_id, invoice_number) WHERE invoice_number IS NOT NULL;
CREATE UNIQUE INDEX pos_sales_appointment_key ON pos_sales(spa_id, appointment_id) WHERE appointment_id IS NOT NULL;
CREATE INDEX pos_sales_spa_created_idx ON pos_sales(spa_id, created_at DESC);

CREATE TABLE pos_sale_items (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  sale_id BIGINT NOT NULL REFERENCES pos_sales(id),
  spa_id BIGINT NOT NULL REFERENCES spas(id),
  item_type TEXT NOT NULL CHECK (item_type IN ('appointment','product','membership')),
  description TEXT NOT NULL,
  appointment_id BIGINT REFERENCES appointments(id),
  product_id BIGINT REFERENCES products(id),
  package_id BIGINT REFERENCES plan_packages(id),
  customer_plan_id BIGINT REFERENCES customer_plans(id),
  quantity NUMERIC(12,3) NOT NULL CHECK (quantity > 0),
  unit_price NUMERIC(12,2) NOT NULL CHECK (unit_price >= 0),
  discount_amount NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (discount_amount >= 0),
  tax_amount NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
  line_total NUMERIC(12,2) NOT NULL CHECK (line_total >= 0)
);
CREATE INDEX pos_sale_items_sale_idx ON pos_sale_items(spa_id, sale_id, id);

CREATE TABLE product_stock_movements (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  spa_id BIGINT NOT NULL REFERENCES spas(id),
  product_id BIGINT NOT NULL REFERENCES products(id),
  movement_type TEXT NOT NULL CHECK (movement_type IN ('opening','sale','adjustment')),
  quantity_delta NUMERIC(12,3) NOT NULL CHECK (quantity_delta <> 0),
  reference TEXT,
  note TEXT,
  created_by BIGINT REFERENCES users(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX product_stock_movements_product_idx ON product_stock_movements(spa_id, product_id, created_at DESC);

-- POS tenders share the existing payment/refund ledger. Appointment allocations retain the appointment link;
-- the remainder of a tender is an invoice-level payment (appointment_id NULL).
ALTER TABLE payments ALTER COLUMN appointment_id DROP NOT NULL;
ALTER TABLE payments ADD COLUMN pos_sale_id BIGINT REFERENCES pos_sales(id);
ALTER TABLE payments ADD CONSTRAINT payments_source_check CHECK (appointment_id IS NOT NULL OR pos_sale_id IS NOT NULL);
CREATE INDEX payments_pos_sale_idx ON payments(spa_id, pos_sale_id, received_at);

COMMENT ON TABLE products IS 'Retail products sold through POS; stock is tracked in the spa-specific stock quantity.';
COMMENT ON COLUMN products.sku IS 'Optional stock keeping unit, unique within the spa when supplied.';
COMMENT ON COLUMN products.stock_qty IS 'Current stock on hand, reduced atomically when products are sold.';
COMMENT ON COLUMN products.low_stock_qty IS 'Stock threshold used to identify products needing replenishment.';
COMMENT ON TABLE pos_sales IS 'Immutable POS invoices combining appointment balances, retail products and membership sales.';
COMMENT ON COLUMN pos_sales.invoice_number IS 'Human-readable invoice number, assigned from the sale identity.';
COMMENT ON COLUMN pos_sales.subtotal IS 'Line-item value before invoice discount and tax.';
COMMENT ON COLUMN pos_sales.discount IS 'Invoice discount allocated across the invoice lines.';
COMMENT ON COLUMN pos_sales.tax_rate IS 'Tax percentage applied to the discounted subtotal; configured by the cashier.';
COMMENT ON COLUMN pos_sales.tax_amount IS 'Tax collected on the discounted subtotal.';
COMMENT ON COLUMN pos_sales.tip_amount IS 'Optional gratuity collected for the team.';
COMMENT ON COLUMN pos_sales.total IS 'Final invoice total including tax and tip.';
COMMENT ON TABLE pos_sale_items IS 'Immutable line snapshots for services, products and membership packages on a POS invoice.';
COMMENT ON COLUMN pos_sale_items.item_type IS 'Appointment service, retail product, or membership package.';
COMMENT ON COLUMN pos_sale_items.description IS 'Item name captured at checkout so the invoice does not change when catalogue names change.';
COMMENT ON COLUMN pos_sale_items.quantity IS 'Quantity sold; fractional quantities are supported for retail products.';
COMMENT ON COLUMN pos_sale_items.unit_price IS 'Unit price captured at checkout in INR.';
COMMENT ON COLUMN pos_sale_items.discount_amount IS 'Invoice discount allocated to this line.';
COMMENT ON COLUMN pos_sale_items.tax_amount IS 'Tax allocated to this line.';
COMMENT ON COLUMN pos_sale_items.line_total IS 'Line value after discount and including allocated tax.';
COMMENT ON TABLE product_stock_movements IS 'Append-only stock ledger for opening quantities, sales and manual adjustments.';
COMMENT ON COLUMN product_stock_movements.quantity_delta IS 'Positive quantity adds stock; negative quantity removes stock.';
COMMENT ON COLUMN product_stock_movements.reference IS 'Optional invoice or external reference for the movement.';
COMMENT ON COLUMN payments.pos_sale_id IS 'POS invoice whose tender this payment records; appointment_id is populated only for the service-balance allocation.';

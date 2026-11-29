-- Snapshot product cost on each invoice line so gross margin remains reproducible after catalogue edits.
ALTER TABLE pos_sale_items
  ADD COLUMN cost_price NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (cost_price >= 0);
COMMENT ON COLUMN pos_sale_items.cost_price IS 'Unit cost captured at checkout; used to calculate retail cost of goods sold and gross margin.';

-- Discount on a booking: a rupee amount or a percentage of the list price; price stays the final amount charged.
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS discount NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (discount >= 0);
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS discount_type TEXT CHECK (discount_type IN ('amount','percent'));
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS discount_value NUMERIC(12,2) CHECK (discount_value >= 0);
COMMENT ON COLUMN appointments.discount IS 'Rupees taken off the list price; price is already net of it.';
COMMENT ON COLUMN appointments.discount_type IS 'How the discount was given: amount (Rs) or percent; NULL = none.';
COMMENT ON COLUMN appointments.discount_value IS 'The rupees or the percentage entered.';

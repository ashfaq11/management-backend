-- Optional tax snapshot on direct appointments. Existing appointments remain tax-free.
ALTER TABLE appointments
    ADD COLUMN IF NOT EXISTS tax_applied BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(5,2) NOT NULL DEFAULT 0
        CHECK (tax_rate BETWEEN 0 AND 28),
    ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(12,2) NOT NULL DEFAULT 0
        CHECK (tax_amount >= 0);

ALTER TABLE appointments
    ADD CONSTRAINT appointments_tax_consistency
    CHECK (
        (tax_applied AND tax_amount = round(price::numeric * tax_rate / 100, 2))
        OR (NOT tax_applied AND tax_rate = 0 AND tax_amount = 0)
    );

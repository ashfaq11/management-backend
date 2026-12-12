-- Checkout at completion: how the customer said they would pay when booking, and any amount written off at checkout.
ALTER TABLE appointments
    ADD COLUMN IF NOT EXISTS pay_method TEXT
        CHECK (pay_method IN ('cash','upi','card','bank_transfer','other')),
    ADD COLUMN IF NOT EXISTS waived_amount NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (waived_amount >= 0),
    ADD COLUMN IF NOT EXISTS waived_reason TEXT CHECK (waived_reason IS NULL OR length(waived_reason) <= 200),
    ADD COLUMN IF NOT EXISTS waived_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS waived_at TIMESTAMPTZ;
COMMENT ON COLUMN appointments.pay_method IS 'Payment method the customer chose at booking (when not paying from a membership); the default at checkout.';
COMMENT ON COLUMN appointments.waived_amount IS 'Amount written off at checkout (after membership and payments); reduces the amount due and billed revenue.';
COMMENT ON COLUMN appointments.waived_reason IS 'Why the amount was written off at checkout.';
COMMENT ON COLUMN appointments.waived_by IS 'User who wrote the amount off.';
COMMENT ON COLUMN appointments.waived_at IS 'When the amount was written off.';

-- Regional settings each business admin controls. Defaults keep today's behaviour (India).
ALTER TABLE spas
    ADD COLUMN IF NOT EXISTS timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata' CHECK (length(timezone) BETWEEN 3 AND 64),
    ADD COLUMN IF NOT EXISTS phone_code TEXT NOT NULL DEFAULT '91' CHECK (phone_code ~ '^[0-9]{1,4}$'),
    ADD COLUMN IF NOT EXISTS tax_label TEXT NOT NULL DEFAULT 'Tax' CHECK (length(tax_label) BETWEEN 1 AND 20),
    ADD COLUMN IF NOT EXISTS default_tax_rate NUMERIC(5,2) NOT NULL DEFAULT 18 CHECK (default_tax_rate BETWEEN 0 AND 28),
    ADD COLUMN IF NOT EXISTS date_format TEXT NOT NULL DEFAULT 'd MMM yyyy'
        CHECK (date_format IN ('d MMM yyyy','dd/MM/yyyy','MM/dd/yyyy','yyyy-MM-dd'));
COMMENT ON COLUMN spas.timezone IS 'IANA time zone used for "generated at" stamps and assistant answers.';
COMMENT ON COLUMN spas.phone_code IS 'Country calling code (digits) added to 10-digit numbers for WhatsApp links.';
COMMENT ON COLUMN spas.tax_label IS 'What tax is called on receipts and screens, e.g. GST, VAT or Tax.';
COMMENT ON COLUMN spas.default_tax_rate IS 'Rate (%) pre-filled when tax is switched on for a visit or sale.';
COMMENT ON COLUMN spas.date_format IS 'How dates are shown on screens.';

-- Each business chooses the currency its screens, receipts and reports show. Existing businesses stay on INR.
ALTER TABLE spas ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'INR'
    CHECK (currency IN ('INR','USD','EUR','GBP','AED','SAR','SGD','AUD','CAD'));
COMMENT ON COLUMN spas.currency IS 'ISO code of the currency the business shows amounts in (display only; no conversion).';

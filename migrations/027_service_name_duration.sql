-- Same treatment name may come in several lengths (Swedish 60 / Swedish 90); only an exact repeat is refused.
DROP INDEX IF EXISTS services_name_key;
CREATE UNIQUE INDEX IF NOT EXISTS services_name_duration_key ON services (spa_id, lower(name), duration_min);
COMMENT ON COLUMN services.name IS 'Treatment name; the same name may repeat with a different duration (services_name_duration_key).';
